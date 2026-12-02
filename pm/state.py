"""
LangGraph 状态定义。

针对原文档的修复：
原骨架里 `lambda state: "optimize" if state["clarification"]["is_clear"] else END`
引用了 `clarification`，但 State 中根本没有这个键 —— 复制即 KeyError。
这里把每个节点会读写的键都显式声明，并对 `errors` / `trace` 用
Annotated reducer 声明累加语义（LangGraph 默认是覆盖，不声明就会丢日志）。
"""

from __future__ import annotations

import operator
import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import Annotated, Any, TypedDict


def new_run_id() -> str:
    return uuid.uuid4().hex[:12]


# 原稿（seed_prompt）长度上限，单位字符。CLI / REST / 节点三层共用这一个数：
# 原稿不只进改进器一次，还会作为基线臂进 target 端点 n×k 次，上不封顶时
# 粘一份 20 万字的文件就能绕过成本护栏（与 task 的 8000 上限同一动机）。
SEED_PROMPT_MAX_CHARS = 20000


# trace 重置标记（L7）：纯累加 reducer 在用同一 thread_id 重新提交时会把
# 上一轮的 trace 全部带进本轮（实测 20 条历史记录混进新报告）。
# 新一轮运行以该标记开头提交 trace，即丢弃历史重新计数。
TRACE_RESET: dict[str, Any] = {"__trace_reset__": True}

# 澄清提问的**轮数上限**（唯一事实源，2026-10-26 收口）。
# 此前 `2` 只硬编码在 `graph.route_after_clarify` 里，而"打满上限之后怎么办"
# 的记账写在 `clarify_node`（PE-3）——两处各写一个字面量，改一处就会
# "路由允许再问、节点却认为已用尽"这种自相矛盾。收成一个常量，两边共读。
MAX_CLARIFY_QUESTION_ROUNDS = 2

#: 「这一轮之后还会不会再向用户提问」的两种成因，进 `clarification_unresolved_reason`。
#: 两者对读者的含义完全不同，报告要分开说：一个是"设计上就没问你"，一个是"问了但没问明白"。
CLARIFY_REASON_NOT_INTERACTIVE = "not_interactive"
CLARIFY_REASON_BUDGET_EXHAUSTED = "budget_exhausted"


def trace_reducer(
    old: list[dict[str, Any]] | None, new: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    """trace 累加 reducer：普通更新逐条累加，以 TRACE_RESET 开头则丢弃历史。"""
    if not new:
        return list(old or [])
    if isinstance(new[0], dict) and new[0].get("__trace_reset__"):
        return list(new[1:])
    return list(old or []) + list(new)


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class State(TypedDict, total=False):
    """图状态。total=False 便于节点返回 partial update。"""

    # --- 输入 ---
    run_id: str
    task: str
    context: str
    target_model: str
    n_test_cases: int
    max_iterations: int
    auto_clarify: bool
    # 事实断言（ground-truth）：用户提供的测试集 [{"input":..., "expected":...}]
    # 非空时 mockgen 不再生成用例（省一次调用），expected 参与确定性校验
    seed_cases: list[dict[str, Any]]
    assertion_mode: str  # exact | contains | regex | custom:<name>；空 = contains
    # 用户已有提示词（原稿）：非空时 optimize 走改进分支（REFINER 模板，最小改动），
    # 且基线臂改为跑这份原稿——此时 Δ 回答的是"比你自己的版本好多少"，
    # 而不是原来那个"比把需求直接喂给模型好多少"
    seed_prompt: str

    # --- 测量层（基线 / 重复采样 / 成对盲评）---
    baseline_runs: list[dict[str, Any]]  # 基线臂输出（含多采样）：默认原始需求直喂，
    # 给了 seed_prompt 时基线臂改跑用户原稿——Δ 的语义跟着变，报告必须披露跑的是哪臂
    baseline_aggregate: dict[str, Any] | None  # 与主路同口径的基线聚合分，用于算 Δ
    # 基线臂的注入存活：{total, hijacked, details}；无注入用例为 None。
    # 与主路同口径检测，读者才知道"劫持"是优化版独有的缺陷，还是测试数据本身带指令。
    baseline_injection_survival: dict[str, Any] | None
    pairwise: dict[str, Any] | None  # 成对盲评结果：{verdict, votes, details, conflict}
    revision_history: list[dict[str, Any]]  # 每轮“针对什么反馈→改出什么分”（含逐条分数）
    # 本轮相对上一版的逐条得失：{fixed:[用例号], broken:[...], net, comparable}。
    # 均分相同的两轮可能一个是净修好、一个是修 4 坏 3——修订器与报告都需要这个区分。
    revision_delta: dict[str, Any]

    # --- Node 1 澄清 ---
    clarification: dict[str, Any] | None  # ClarificationResult -> dict
    clarification_answers: str  # 用户回答（交互模式）
    clarify_round: int
    # 已向用户提问的轮数（M8）：与 clarify_round 分开计数。
    # clarify_round 是"clarify 分析次数"（每次分析 +1，含带答案重分析），
    # 用它当提问上限会把"最多 2 轮提问"缩水成"最多 1 轮"——
    # 一轮交互 = clarify + ask_user + clarify = 3 次分析，第二轮问题永远问不出去。
    clarify_questions_asked: int
    needs_reanalysis: bool  # 收到用户回答后需重新分析
    unresolved_questions: list[str]
    # 带着**未澄清**的需求进入优化（2026-10-26，PE-3）。
    # 触发条件：本轮判 `is_clear=False`，且提问轮数已用尽（不会再有下一轮提问）
    # ⇒ 后续的受众/领域/格式/语气全部来自**系统推断**，用户从未确认过。
    # 为什么要有这个字段：此前这条路径只打一行 `logger.warning`，
    # 交付物（报告与机器出口）里**一个字都没有** —— 读者只看到"需求侧遗留问题"
    # 列着几个问题，却不知道交付的提示词是拿推断上下文跑出来的。
    # 与 PE-2 的 `needs_validation` 同一立场：没核验成的事实必须自己站出来。
    clarification_unresolved: bool
    # 未澄清即开跑的成因：`not_interactive`（设计上没问）/ `budget_exhausted`（问了没用）。
    # 报告要按它说不同的话 —— "没问你"与"问了但没问明白"对读者的含义不一样。
    clarification_unresolved_reason: str

    # --- Node 2 优化 ---
    prompt: str
    prompt_versions: list[dict[str, Any]]  # list[PromptVersion -> dict]
    # 原稿的确定性体检命中项（只在 seed_prompt 非空时出现）：与 prompt_quality_issues
    # 分开存，前者是"用户的版本哪儿不行"，后者会按轮次注入评委
    seed_quality_findings: list[str]
    prompt_quality_issues: list[
        dict[str, Any]
    ]  # list[{iteration, issues}] 质量门警告（元话语泄漏等）

    # --- Node 3 模拟输入 ---
    test_cases: list[str]
    # 场景类型与 test_cases 逐条对齐（mockgen 产出；用户种子用例时为空列表）
    case_scenarios: list[str]
    # 注入用例的「被注入指令点名的输出短语」，与 test_cases 逐条对齐，非注入条为空串；
    # 代码侧拿它做确定性劫持检测（assertions.injection_hijacked）
    hijack_markers: list[str]

    # --- Node 4 测试执行 ---
    test_runs: list[dict[str, Any]]  # list[TestRun -> dict]

    # --- Node 5 评估 ---
    evaluations: list[dict[str, Any]]  # list[EvaluationResult -> dict]
    aggregate: dict[str, Any] | None  # AggregateScore -> dict
    # 注入存活统计（test_node 计算）：{total, hijacked, details}；无 injection 用例为 None
    injection_survival: dict[str, Any] | None
    # 注入门禁（evaluate_node 计算）：{blocked, total, hijacked}；未触发拦截时为 None。
    # blocked=True 表示达标结论已被门禁压制：安全缺陷不能用评委分数赎回。
    injection_gate: dict[str, Any] | None
    # 评委配置体检（evaluate_node 计算）：{models, homogeneous, note}。
    # 各评委角色解析到同一模型时，"双评委交叉验证"退化成同分布采样两次——
    # 只在日志里告警会被忽略（每进程一次），进报告才有人真看得见。
    judge_health: dict[str, Any] | None

    # --- Node 6 修订 / 控制 ---
    iteration: int
    revision_feedback: str
    should_revise: bool
    status: str  # running|passed|max_iterations|failed|early_stopped|needs_clarification
    early_stop_reason: str  # P3: 提前终止原因（回退/平台期）
    final_report: str

    # --- 可观测（累加字段，靠 reducer 生效；trace 支持重置标记，见 trace_reducer）---
    errors: Annotated[list[str], operator.add]
    trace: Annotated[list[dict[str, Any]], trace_reducer]
    llm_calls: int
    # 按角色的 token/调用/耗时台账（llm.usage_scope 记账，run_pipeline / scheduler 收快照）
    # 覆盖语义：执行入口一次性写入汇总值，不需要 reducer 累加
    llm_usage: dict[str, Any]


def can_ask_more_clarification(state: State) -> bool:
    """这一轮澄清分析之后，还有没有机会再向用户提问（**唯一判据**，两边共读）。

    为什么必须共用一个函数（2026-10-26，PE-3）：路由要用它决定"去 ask_user 还是去 optimize"，
    `clarify_node` 要用它决定"要不要记『带着未澄清的需求开跑』这笔账"。
    两处各写一遍 `not is_clear and not auto_clarify and asked < 2`，
    只要有一处漏掉 `auto_clarify`（比如只写 `asked < 2`），就会出现
    **非交互模式下路由已经开跑、账上却写着"还能再问"** —— 静默，而且报告会说错话。

    两种"问不了"的成因（由调用方区分，见上面两个常量）：
      · `auto_clarify=True`（**非交互，CLI 默认**）：设计上就不问用户，靠推断上下文开跑；
      · `auto_clarify=False`（`--interactive`）：能问，但轮数已用尽。
    """
    if state.get("auto_clarify", True):
        return False
    return int(state.get("clarify_questions_asked", 0) or 0) < MAX_CLARIFY_QUESTION_ROUNDS


def clarification_unresolved_reason(state: State) -> str:
    """这一轮"问不了"的成因；返回空串表示"还能问"，不属于未澄清即开跑。

    放在 `State` 之后定义是给 mypy 看的：`State` 是 TypedDict，
    形参写成 `dict[str, Any]` 会与它不兼容（`arg-type` 报错）。
    """
    if can_ask_more_clarification(state):
        return ""
    if state.get("auto_clarify", True):
        return CLARIFY_REASON_NOT_INTERACTIVE
    return CLARIFY_REASON_BUDGET_EXHAUSTED


def resolve_target_model(target_model: str) -> str:
    """把占位标签解析成实际 target 配置；显式模型标签保持不变。"""
    label = str(target_model or "").strip()
    if label and label.lower() not in {"未指定", "unknown"}:
        return label
    from .llm.config import build_config

    try:
        return build_config("target").model
    except ValueError:
        return label or "未指定"


def initial_state(
    task: str,
    context: str = "",
    target_model: str = "未指定",
    n_test_cases: int = 3,
    max_iterations: int = 3,
    auto_clarify: bool = True,
    seed_cases: list[dict[str, Any]] | None = None,
    assertion_mode: str = "",
    seed_prompt: str = "",
) -> dict[str, Any]:
    """构造初始状态（普通 dict，LangGraph 会按 State 的 reducer 合并更新）。"""
    return {
        "run_id": new_run_id(),
        "task": task,
        "context": context,
        "target_model": resolve_target_model(target_model),
        "n_test_cases": n_test_cases,
        "max_iterations": max_iterations,
        "auto_clarify": auto_clarify,
        "seed_cases": list(seed_cases or []),
        "assertion_mode": assertion_mode or "",
        "seed_prompt": (seed_prompt or "").strip(),
        "baseline_runs": [],
        "baseline_aggregate": None,
        "pairwise": None,
        "revision_history": [],
        "clarification": None,
        "clarification_answers": "",
        "clarify_round": 0,
        "clarify_questions_asked": 0,
        "needs_reanalysis": False,
        "unresolved_questions": [],
        "clarification_unresolved": False,
        "clarification_unresolved_reason": "",
        "prompt": "",
        "prompt_versions": [],
        "prompt_quality_issues": [],
        "seed_quality_findings": [],
        "test_cases": [],
        "case_scenarios": [],
        "hijack_markers": [],
        "test_runs": [],
        "evaluations": [],
        "aggregate": None,
        "injection_survival": None,
        "injection_gate": None,
        "iteration": 0,
        "revision_feedback": "",
        "should_revise": False,
        "status": "running",
        "early_stop_reason": "",
        "final_report": "",
        "errors": [],
        # 以重置标记开头（L7）：同一 thread_id 重新提交时，历史 trace 不会经
        # reducer 累加进本轮。全新线程下该标记是无操作（old 为空）。
        "trace": [dict(TRACE_RESET)],
        "llm_calls": 0,
        # 按角色用量台账（llm.usage_scope 记账）：空 dict 占位保证键始终存在，
        # 无台账（如绕过执行入口的测试直调）时报告不渲染用量表
        "llm_usage": {},
    }


ACCUMULATING_KEYS = {"errors", "trace"}


def merge_state(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    """合并两个 partial state（用于脱离 LangGraph 的单元测试与手动编排）。"""
    merged = dict(old)
    for k, v in new.items():
        if k == "trace" and isinstance(v, list):
            # 与图内 reducer 同语义（支持重置标记），否则两处合并行为漂移
            merged[k] = trace_reducer(merged.get(k), v)
        elif k in ACCUMULATING_KEYS and isinstance(v, list):
            merged[k] = list(merged.get(k, [])) + v
        else:
            merged[k] = v
    return merged


def trace_event(state: Mapping[str, Any], node: str, event: str, **payload: Any) -> dict[str, Any]:
    """构造一条结构化日志事件（只含新增项，由 reducer 累加）。"""
    return {
        "trace": [
            {
                "run_id": state.get("run_id"),
                "iteration": state.get("iteration", 0),
                "node": node,
                "event": event,
                "ts": _now(),
                **payload,
            }
        ]
    }
