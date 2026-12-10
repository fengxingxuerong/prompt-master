"""PromptMaster 的 MCP server：把提示词优化闭环暴露为标准 MCP 工具。

任何 MCP 客户端（OpenClaw / Claude Code / Cursor / Loomy…）都能挂载：

    python -m pm.mcp_server          # stdio 传输（MCP 客户端标准接入方式）
    # 客户端配置示例：
    # {"command": "python", "args": ["-m", "pm.mcp_server"], "cwd": "<仓库根>"}

架构与边界（读我再用）：
- **计算类工具**（estimate/history/library/calibrate）：subprocess 调 `run.py --json`。
  run.py 是唯一事实来源——CLI 行为怎么变，MCP 工具就跟怎么变，不会出现两套口径。
- **长任务工具**（submit/status/wait/report）：转发 HTTP 到常驻 server。
  MCP over stdio 的进程随客户端会话生死，10~30 分钟的优化任务必须外置到
  常驻 server（`python run_server.py`）——这是架构约束，不是实现偷懒。
  server 未启动时工具会返回带启动指引的错误。
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from typing import Any

try:
    from mcp.server.mcpserver import MCPServer as _MCPServer
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _MCPServer

from pm.cliforward import cli_entry

mcp = _MCPServer("prompt-master")

SERVER_URL = os.getenv("PM_SERVER_URL", "http://127.0.0.1:8080").rstrip("/")
_TERMINAL = {"passed", "max_iterations", "failed", "early_stopped", "needs_clarification"}


def _run_cli_json(args: list[str], timeout: float = 60.0) -> Any:
    """subprocess 调 CLI 入口 `... --json`，返回 stdout 解析后的 JSON。

    stdin 必须显式接 DEVNULL：否则子进程继承 MCP server 的 stdio 管道，
    run.py 的 ensure_utf8_stdio 一触碰继承来的空管道就永久阻塞（实测 60s 超时，
    而同一命令直接在 shell 里跑只要 0.9s）。

    入口解析与面板/桌面共用 `pm.cliforward.cli_entry()`（2026-10-23）：
    检出态打仓库根的 run.py，装包态退到 `python -m pm.cli.console`——
    此前装包后这里会解析出 site-packages 下不存在的 run.py，MCP 计算类工具整条断。
    加固项（subprocess.run 的四条）仍由本文件自带，`tests/test_panel.py`
    的对齐用例钉着它与面板那份不许漂。
    """
    argv, cwd = cli_entry()
    proc = subprocess.run(
        [*argv, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    if proc.returncode not in (0, 1, 2, 3):
        raise RuntimeError(f"CLI 退出码异常 {proc.returncode}：{proc.stderr[-300:]}")
    return json.loads(proc.stdout)


def _http_json(
    method: str, url: str, payload: dict[str, Any] | None = None, timeout: float = 30.0
) -> Any:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    token = os.getenv("PM_API_TOKEN", "").strip()
    if token:
        # status/report 等 GET 2026-10-11 起也在 PM_API_TOKEN 保护范围内；
        # MCP 与本机 server 共享同一份 .env，转发时自动带上，别让自家工具被自家门禁挡死。
        # 每次现读（晚绑定）：启动引导晚于 import 是本项目反复踩过的坑。
        req.add_header("X-API-Key", token)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"HTTP {e.code} {url}: {body}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(
            f"无法连接 server（{url}）：{e.reason}。请先常驻启动：python run_server.py"
        ) from e


# --------------------------------------------------------------------------
# 计算类工具（subprocess → run.py --json，与 CLI 单一口径）
# --------------------------------------------------------------------------


@mcp.tool()
def prompt_check(prompt: str) -> str:
    """零调用静态体检一份已有提示词：返回命中的确定性规则与结构统计（不联网、不花 token）。

    Args:
        prompt: 要体检的提示词正文（你自己写好、或从别处抄来的那一版）

    判据来自 `pm/quality.py`（元话语泄漏 / 上下文泄漏 / 约束超载 / 抑制型条款 /
    全局「数据缺失」兜底 / 定界符不配平 / 过短），每条都对应一次真实事故。
    它回答"这版会不会出事"，不回答"这版能不能完成任务"——后者要走 optimize_submit。
    """
    result = _run_cli_json(["check", "--prompt", prompt, "--json"])
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
def prompt_diff(before: str, after: str) -> str:
    """零调用差分两份提示词：这次改动改了什么、修好几条规则问题、又新引入几条。

    Args:
        before: 改动前的提示词正文
        after: 改动后的提示词正文

    与 prompt_check 互补：check 回答"这一版哪儿不行"（单时点），
    diff 回答"相对上一版改了什么"（版本对比）。`regressed=true` 表示
    新引入了已知事故模式——这是 CI 回归门禁该拦的那一半，
    也是"我觉得这版读起来更好"唯一能被证伪的地方。
    """
    import tempfile
    from pathlib import Path as _P

    with tempfile.TemporaryDirectory() as d:
        a, b = _P(d) / "a.md", _P(d) / "b.md"
        a.write_text(before, encoding="utf-8")
        b.write_text(after, encoding="utf-8")
        result = _run_cli_json(["diff", str(a), str(b), "--json"])
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
def cases_check(cases_json: str, assertion_mode: str = "contains") -> str:
    """零调用体检一份**用例集**：数清它有几票真能挡住差输出（不联网、不花 token）。

    Args:
        cases_json: JSON 数组字符串，与 `optimize_submit` 的 `cases_json` 同一份格式：
            [{"input": "...", "expected": "...", "mode": "exact|contains|contains-any|not-contains|regex|rule|custom:<名>",
              "scenario": "main_path|boundary|injection"}]
        assertion_mode: 单条没写 mode 时的缺省（与 run.py 的 --assert-mode 同一个默认值）

    为什么值得单独一个工具：产品的"用例区分度不足"告警原本只在**烧完之后**才出现
    （`pm/report.py`：基线均分 ≥8.0 才印），一轮实测 34~57 次真实调用 / 34~67 分钟。
    这里把那笔账提前：四桶分区（能否决 / 会被降级成提醒 / 只交评委 / 空 expected 不执行）
    加上"expected 就在本条 input 里"的点名 —— 那种断言只测「别丢内容」，复读输入的输也能过。

    ⚠️ 它给的是否决票数，不是"优化有没有用"：后者只有基线对照一条路（`optimize_submit`
    带 `seed_prompt` 时 Δ 才读得出比你自己好多少）。
    """
    try:
        payload = json.loads(cases_json)
    except json.JSONDecodeError as e:
        return json.dumps(
            {"mode": "cases_check", "ok": False, "error": f"cases_json 不是合法 JSON：{e}"},
            ensure_ascii=False,
        )
    if not isinstance(payload, list) or not payload:
        return json.dumps(
            {"mode": "cases_check", "ok": False, "error": "cases_json 需为非空 JSON 数组"},
            ensure_ascii=False,
        )
    import tempfile
    from pathlib import Path as _P

    with tempfile.TemporaryDirectory() as d:
        f = _P(d) / "cases.json"
        f.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        result = _run_cli_json(
            ["check", "--cases-file", str(f), "--assert-mode", assertion_mode, "--json"]
        )
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
def estimate_cost(task: str, cases: int = 3, max_iter: int = 3, fast: bool = False) -> str:
    """预估一次优化任务的 LLM 调用次数区间。不联网、不需要 Key，提交前的预算闸门。

    Args:
        task: 原始需求描述（用于确定用例集形态，内容不参与估算）
        cases: 测试用例数量（1-8）
        max_iter: 最大修订轮次（0-10）
        fast: 快速档（关基线/盲评、单采样、1 轮修订）
    """
    args = ["--dry-run", "--task", task, "--cases", str(cases), "--max-iter", str(max_iter)]
    if fast:
        args.append("--fast")
    result = _run_cli_json(args)
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
def run_history(last: int = 20) -> str:
    """运行历史聚合 + 同任务跨 run 的 Δ 显著性判定（均值 ± 95% CI，不含 0 才算变好）。

    Args:
        last: 只看最近 N 条真实运行（演示/测试产物自动排除）
    """
    result = _run_cli_json(["history", "--last", str(last), "--json"])
    return json.dumps(result, ensure_ascii=False, default=str)


@mcp.tool()
def library_recommend(task_text: str) -> str:
    """记忆层：按新任务文本推荐历史相似的高分提示词资产（top-3）。

    高分相似资产可作 few-shot 参考塞进新任务的 context，或经 optimize_export 后
    作为修订起点——避免每个新需求都从零开始。
    """
    result = _run_cli_json(["library", "--recommend", "--task-text", task_text, "--json"])
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
def library_export(run_id: str) -> str:
    """导出指定运行的最佳提示词成品（返回导出路径与头信息）。"""
    result = _run_cli_json(["library", "--export", run_id])
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
def calibrate_judge(judge: str = "evaluator") -> str:
    """评委校准：锚点样本上对比评委分与人工专家分，并给出与上次的漂移告警。

    真实调用（每条锚点 1 次评估），端点不可用时返回失败详情。结果自动入漂移账本。
    """
    result = _run_cli_json(["calibrate", "--judge", judge, "--json"], timeout=300.0)
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
def calibrate_aggregate(
    judge: str = "evaluator", scoring_mode: str = "impression", model: str | None = None
) -> str:
    """跨轮聚合：把漂移账本里同口径的最近几轮合并成带置信区间的读数（零调用、不花钱）。

    与 calibrate_judge 互补：这个只重算账本、不调任何模型，回答"单轮读数能信多宽"
    （MAE 的锚点重抽 95% CI 与轮间极差分开报，口径见 docs/evaluation.md §十四）。
    账本里没有同口径带明细记录时返回 {"error": ...}。
    """
    args = ["calibrate", "--judge", judge, "--scoring-mode", scoring_mode, "--aggregate", "--json"]
    if model:
        args.extend(["--model", model])
    result = _run_cli_json(args)
    return json.dumps(result, ensure_ascii=False)


# --------------------------------------------------------------------------
# 长任务工具（转发常驻 server）
# --------------------------------------------------------------------------


@mcp.tool()
def optimize_submit(
    task: str,
    target_model: str = "未指定",
    n_test_cases: int = 3,
    max_iterations: int = 3,
    cases_json: str = "",
    assertion_mode: str = "contains",
    seed_prompt: str = "",
) -> str:
    """提交提示词优化任务（异步：秒回 run_id，用 optimize_wait 等终态）。

    Args:
        task: 原始需求描述（4-8000 字）
        target_model: 提示词最终运行的目标模型（影响优化策略）
        n_test_cases: 测试用例数量（1-8；提供 cases_json 时以用例数为准）
        max_iterations: 最大修订轮次（0-10）
        cases_json: 可选，JSON 数组字符串：
            [{"input": "...", "expected": "...", "mode": "exact|contains|contains-any|not-contains|regex|rule|custom:<名>",
              "scenario": "injection", "hijack_marker": "..."}]
            提供后跳过用例生成，expected 参与事实断言（一票否决）
        assertion_mode: 这批用例的默认断言模式（单条可用上面的 mode 覆盖）。
            exact/contains 比字面片段，contains-any 匹配 expected 数组中任一字符串，
            not-contains 禁止 expected 片段出现，regex 走正则，rule 把 expected 当需求规则交给
            评委逐条核验，custom:<已注册名> 调用方注册的断言函数。
            ⚠️ 人写的 expected 常常是"需求规则"而不是字面片段，那种写法 contains/exact
            永远命不中，会把基线和优化版一起打死 —— 请改用 rule。
        seed_prompt: 可选，你自己已经写好的那一版提示词（原稿，≤20000 字）。
            给定时不再从零生成，而是对原稿做最小改动改进（保留其术语与字段名），
            且基线臂自动换成这份原稿——此时报告里的 Δ 读作「比你自己的版本好多少」，
            而不再是「比把需求直接喂给模型好多少」。task 仍然必填：用例只按需求命题，
            原稿不参与出题，否则考卷会偏袒原稿自己。
    """
    payload: dict[str, Any] = {
        "task": task,
        "target_model": target_model,
        "n_test_cases": n_test_cases,
        "max_iterations": max_iterations,
        # 与 CLI / REST 同一口径：以前这里不传，MCP 侧只能用默认 contains，
        # 而注册过的 custom:<名> 断言从 REST 能跑、从 MCP 跑不了（半边入口等于没做）
        "assertion_mode": assertion_mode,
    }
    if cases_json.strip():
        cases = json.loads(cases_json)
        payload["test_cases"] = cases
        payload["n_test_cases"] = len(cases)
    if seed_prompt.strip():
        payload["seed_prompt"] = seed_prompt.strip()
    resp = _http_json("POST", f"{SERVER_URL}/api/optimize", payload)
    return json.dumps(resp, ensure_ascii=False)


@mcp.tool()
def optimize_status(run_id: str) -> str:
    """查询任务状态：status / iteration / aggregate（分数）/ llm_calls / 错误。"""
    resp = _http_json("GET", f"{SERVER_URL}/api/status/{run_id}", timeout=15.0)
    return json.dumps(resp, ensure_ascii=False, default=str)


@mcp.tool()
def optimize_report(run_id: str) -> str:
    """获取任务交付报告全文（Markdown：最终提示词 + 评分 + 基线对比 + 遗留问题）。"""
    resp = _http_json("GET", f"{SERVER_URL}/api/report/{run_id}", timeout=30.0)
    return json.dumps({"run_id": run_id, "report": resp.get("report", "")}, ensure_ascii=False)


@mcp.tool()
def optimize_wait(run_id: str, timeout_seconds: int = 2400, interval_seconds: int = 15) -> str:
    """阻塞等待任务到终态，返回终态结果（含报告全文）。10~30 分钟的任务请把
    timeout_seconds 设够（默认 2400）；客户端超时短于任务时长时，改用 status 轮询。

    终态：passed（达标）/ max_iterations / early_stopped（未达标但已交付）/
    failed（运行失败）/ needs_clarification（需求澄清被挂起）。
    """
    deadline = time.monotonic() + max(30, timeout_seconds)
    status_data: dict[str, Any] = {}
    while True:
        status_data = _http_json("GET", f"{SERVER_URL}/api/status/{run_id}", timeout=15.0)
        if status_data.get("status") in _TERMINAL:
            break
        if time.monotonic() > deadline:
            return json.dumps(
                {"run_id": run_id, "status": status_data.get("status"), "error": "等待超时"},
                ensure_ascii=False,
            )
        time.sleep(max(5, interval_seconds))
    final_status = str(status_data.get("status"))
    report = ""
    if final_status in ("passed", "max_iterations", "early_stopped"):
        report = str(
            _http_json("GET", f"{SERVER_URL}/api/report/{run_id}", timeout=30.0).get("report", "")
        )
    result = {
        "run_id": run_id,
        "status": final_status,
        "aggregate": status_data.get("aggregate"),
        "iterations": status_data.get("iteration"),
        "llm_calls": status_data.get("llm_calls"),
        "error": status_data.get("error"),
        "report": report,
    }
    return json.dumps(result, ensure_ascii=False, default=str)


def main() -> None:
    mcp.run()  # stdio 传输；MCP 客户端负责进程生命周期


if __name__ == "__main__":  # pragma: no cover - 由子进程探针执行（见 tests/test_mcp_server.py）
    # ⚠️ 不统计覆盖是**工具限制**，不是"没人测"：
    # `tests/test_mcp_server.py::test_module_entry_actually_starts_the_server`
    # 会在子进程里真启动 `python -m pm.mcp_server`、发一条真实的 MCP `initialize`
    # 请求并校验响应 —— 它确实走到了这一行。
    # 之所以必须放子进程：FastMCP 起 stdio 时会接管/关闭 stdout，
    # 进程内执行会把测试进程的 stdout 弄坏（实测 I/O operation on closed file）。
    # 与 `pm/cli/console.py` 的入口同一处理方式（那里由 [project.scripts] 使用）。
    main()
