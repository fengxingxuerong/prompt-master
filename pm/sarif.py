"""把零调用体检结果翻译成 SARIF 2.1.0，供 GitHub Code Scanning / 其他 SARIF 消费者读取。

为什么值得单独做一层：`check` 的判据是确定性的，但此前只有文本与 JSON 两个出口。
GitHub 上真正能把"提示词事故模式"变成 PR 注释 / Security 面板条目的通用格式是 SARIF；
promptfoo 等竞品在 CI 侧的渗透率说明，**门禁结果要被看见，先得说平台的语言**。
本模块只做格式翻译，不新增判据、不改退出码——规则命中仍由 `pm.quality` 决定。

SARIF 的 `startLine` 尽量从命中文本里反查；查不到就退 1（合法值）。
宁可指到文件头，也不编一个看似精确的行号。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

_RULE_TITLES: dict[str, str] = {
    "meta_leak": "元话语泄漏",
    "context_leak": "任务上下文泄漏",
    "too_short": "提示词过短",
    "constraint_overload": "约束超载",
    "delimiter_unbalanced": "定界符不配平",
    "suppressive_rule": "抑制型规则",
    "blanket_missing_branch": "数据缺失写成全局兜底",
}

_RULE_HELP: dict[str, str] = {
    "meta_leak": "交付物里混入了优化流程的元话语；目标模型会把它当成任务的一部分。",
    "context_leak": "交付物里混入了本系统的包装标签或占位符，运行时会被 sanitize 或误导模型。",
    "too_short": "提示词短于最低长度，疑似空泛、截断或只写了标题。",
    "constraint_overload": "约束条目超过预算；实测条目越多，模型漏执行越严重。",
    "delimiter_unbalanced": "数据区定界符重复开标签或孤儿闭标签，会放大注入面。",
    "suppressive_rule": "让模型少说/不说的规则会压低任务完成度，并与边界处理冲突。",
    "blanket_missing_branch": "把「数据缺失」写成全局兜底，会把部分字段缺失泛化成整体无数据。",
}

_QUOTED_RE = re.compile(r"[「“]([^」”]{1,80})[」”]")
_CONSTRAINT_HEADER_RE = re.compile(
    r"^\s*(?:#{1,6}\s*)?[\[【]?(?:约束|规则|限制|边界处理)[\]】]?\s*[:：]?\s*$"
)

# SARIF 规范版本（外部协议常量，不是产品版本；产品版本仍只从 pm.__version__ 取）。
SARIF_VERSION = "2.1.0"


def _artifact_uri(source: str) -> str:
    """SARIF 的 artifactLocation.uri：仓库内文件给相对路径，其余尽量给可读路径。"""
    if source.startswith("<") and source.endswith(">"):
        return "prompt.txt"
    path = Path(source)
    try:
        return path.resolve().relative_to(Path.cwd().resolve()).as_posix()
    except (OSError, ValueError):
        return path.as_posix()


def _line_of(text: str, finding: dict[str, Any]) -> int:
    """从 detail 的引文或规则形态反查行号；查不到返回 1。"""
    lines = text.splitlines()
    detail = str(finding.get("detail") or "")
    match = _QUOTED_RE.search(detail)
    needles: list[str] = []
    if match:
        needles.append(match.group(1))
    if finding.get("code") == "delimiter_unbalanced":
        tag = re.search(r"</?[A-Za-z_][\w.-]*>", detail)
        if tag:
            needles.append(tag.group(0))
    if finding.get("code") == "constraint_overload":
        for i, line in enumerate(lines, 1):
            if _CONSTRAINT_HEADER_RE.match(line):
                return i
    for needle in needles:
        for i, line in enumerate(lines, 1):
            if needle and needle in line:
                return i
    return 1


def _rule(code: str) -> dict[str, Any]:
    title = _RULE_TITLES.get(code, code)
    help_text = _RULE_HELP.get(code, f"确定性规则 {code} 命中。")
    return {
        "id": code,
        "name": code,
        "shortDescription": {"text": title},
        "fullDescription": {"text": help_text},
        "help": {"text": help_text},
        "properties": {"tags": ["prompt", "static-analysis"]},
    }


def prompt_check_sarif(
    source: str,
    findings: list[dict[str, Any]],
    *,
    version: str,
    text: str = "",
) -> dict[str, Any]:
    """把 `check --prompt*` 的 findings 翻成一份单 run 的 SARIF 日志。

    `findings` 的形态与 `pm.cli.check.collect_findings` 一致：`[{code, detail}]`。
    """
    codes: list[str] = []
    for finding in findings:
        code = str(finding.get("code") or "unknown")
        if code not in codes:
            codes.append(code)

    uri = _artifact_uri(source)
    results: list[dict[str, Any]] = []
    for finding in findings:
        code = str(finding.get("code") or "unknown")
        detail = str(finding.get("detail") or code)
        line = _line_of(text, finding)
        results.append(
            {
                "ruleId": code,
                "level": "warning",
                "message": {"text": detail},
                "locations": [
                    {
                        "physicalLocation": {
                            "artifactLocation": {"uri": uri},
                            "region": {"startLine": line, "endLine": line},
                        }
                    }
                ],
            }
        )

    return {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": SARIF_VERSION,
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "PromptMaster",
                        "informationUri": "https://github.com/fengxingxuerong/prompt-master",
                        "version": version,
                        "rules": [_rule(code) for code in codes],
                    }
                },
                "results": results,
            }
        ],
    }
