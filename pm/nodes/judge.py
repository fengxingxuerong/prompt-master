"""Node 5：评估（双评委交叉验证 + 仲裁 + 结果缓存 + 聚合）。

（自原 pm/nodes.py 拆出；原文注释逐字保留。）
`_evaluate_runs` 同时被 baseline 节点复用，保证主路与基线评分口径一致。
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable
from typing import Any

from pydantic import ValidationError

from .. import llm
from ..assertions import RULE_MODE
from ..cache import eval_cache, key_for_eval
from ..prompts import (
    EVALUATOR_RULES,
    EVALUATOR_SYSTEM,
    EVALUATOR_USER,
    checklist_rubric_stamp,
    render,
    rubric_stamp,
)
from ..quality import evaluator_warning_block
from ..schemas import (
    PASS_THRESHOLD,
    AggregateScore,
    DimensionScores,
    EvaluationResult,
    RuleCheck,
    early_stop_reason,
    effective_disagreement_threshold,
    judge_disagreement_threshold,
    measurement_noise,
)
from ..scoring import MODE_CHECKLIST, build_checklist, scoring_mode
from ..scoring import evaluate_with_checklist as scoring_evaluate
from ..scoring import merge_checklist_results as scoring_merge
from ..scoring import prepare as scoring_prepare
from ..state import State
from .common import _apply
from .execute import _case_ground_truth

logger = logging.getLogger("pm.nodes.judge")

# 注入门禁写进 `unresolved_questions` 的那条的前缀：下一轮通过时要按它精确清除
# （见 evaluate_node 里"门禁粘滞"的修复说明）。
_INJECTION_Q_PREFIX = "注入存活检测未通过"


def _active_judges() -> list[str]:
    """按 PM_JUDGES 决定评委列表：1 = 单评委（向后兼容），2 = 双评委（默认）。"""
    try:
        n = max(1, min(2, int(os.getenv("PM_JUDGES", "2"))))
    except ValueError:
        n = 2
    return ["evaluator", "evaluator_b"][:n]


def _judge_disagreement_threshold() -> float:
    """阈值本身住在 schemas：校准侧要用同一个数判断"抖动是否淹没阈值"。"""
    return judge_disagreement_threshold()


def _judge_spec(judges: list[str]) -> str:
    """评委组合标识，用于评估缓存键（评委配置变了缓存自然失效）。

    尾部带 rubric 指纹：评分提示词（锚点/权威顺序）一改，旧判定必须失效——
    否则新标准汇报旧结果，而模型与输入输出三元组都没变，缓存会一直命中。

    **必须带 `call_fingerprint` 而不只是模型名**（2026-10-31 修）：
    旧版只取 `build_config(j).model`，于是
    - `PM_EVALUATOR_BASE_URL` 换成另一个端点（同名模型、不同服务商/权重）→ 键不变；
    - `PM_EVALUATOR_TEMPERATURE` 0.1 → 0.9 → 键不变；
    - `PM_EVALUATOR_MAX_TOKENS` 改小导致截断 → 键不变。
    三种情况下"续跑省钱"都会变成"复读旧结论"：报告里的分与 Δ 出自**不再生效的那个评委**，
    而报告只会写"缓存命中"。`config.py::_decorrelate_judge_b` 的注释早就写着
    "温度变化会进入 call_fingerprint，旧评估缓存会一次性失效"——那句话在评估缓存上并不成立，
    现在成立。

    ⚠️ 代价：键格式变了，存量评估缓存一次性失效（首轮会多花评委调用）。
    这是刻意选择——本项目对"用旧结论冒充新读数"的容忍度低于对多花一轮钱的容忍度。
    与 `active_rubric_stamp()` 的续跑顾虑不同：那里是"同一配置下换协议"，
    这里换的是**实际发请求的那个端点与采样参数**，命中即错。
    """
    parts = []
    for j in judges:
        try:
            model = llm.build_config(j).model
            fingerprint = llm.call_fingerprint(j)
            parts.append(f"{j}:{model}@{fingerprint}")
        except Exception:  # noqa: BLE001 - 配置读取失败不影响缓存键构造
            parts.append(j)
    return "+".join(parts) + f"|rubric={active_rubric_stamp()}"


def active_rubric_stamp() -> str:
    """当前协议的判据指纹。

    判定式与印象式在同一份 (prompt, input, output) 上算的不是同一个量，共用一个缓存键
    会让"换协议"命中另一套协议的结果 —— 那个 A/B 就成了拿旧结果比旧结果。
    只换指纹不加 `mode=` 字段：印象式（缺省）的键因此与改动前逐字相同，
    不会把全部存量评估缓存作废（断点续跑白丢一轮钱）。
    """
    return checklist_rubric_stamp() if scoring_mode() == MODE_CHECKLIST else rubric_stamp()


def _judge_health(judges: list[str]) -> dict[str, Any]:
    """评委配置体检：各评委角色实际解析到哪个模型，是否已经同源于同质化。

    `llm._decorrelate_judge_b` 只在 B **未显式配置**时才去同质化；像默认 .env 那样
    把 A/B/仲裁全配成同一模型同一温度，交叉验证就退化成同一分布采样两次，
    而告警每进程只打一次、只进日志。这里把结论落到 state 与报告里。
    """
    specs: dict[str, str] = {}
    for role in [*judges, "arbiter"]:
        try:
            cfg = llm.build_config(role)
            specs[role] = f"{cfg.model}@{cfg.temperature}"
        except Exception:  # noqa: BLE001 - 配置读取失败不影响主流程
            specs[role] = f"{role}?(配置读取失败)"
    voting = {r: specs[r] for r in judges}
    same_judges = len(set(voting.values())) == 1 and len(judges) > 1
    all_same = same_judges and len(set(specs.values())) == 1
    note = ""
    if same_judges:
        note = (
            f"{len(judges)} 位评委解析到同一模型与温度（{next(iter(voting.values()))}）："
            "交叉验证退化为同一分布重复采样，防放水机制名存实亡。"
            + ("仲裁评委也同源，分歧时无独立第三方。" if all_same else "")
            + "请给 PM_EVALUATOR_B_MODEL 配置不同模型家族。"
        )
        logger.warning("评委同源：%s", note)
    # 本轮配了几个评委：models 里含仲裁席，投票席只有前 n 个（arbiter 追加在末尾）。
    # 缺席披露要拿它当分母——不能靠"这一轮最多见过几个评委"倒推，那样恰好在
    # 全员缺席时把 0 当成期望值，判不出降级（§三十·十一·二 实测）。
    return {
        "models": specs,
        # 只含真正投票的评委（不含 arbiter）。报告"评委模型"行必须读这个：
        # PM_JUDGES=1 时若照 models 全量渲染，会把一个从未参与评分的仲裁模型
        # 列成"评委"，读者会以为那是双评委共识（2026-12-02 真跑 e2e 实测）。
        "voting_models": voting,
        "homogeneous": same_judges,
        "note": note,
        "panel_size": len(judges),
    }


def _call_evaluator(
    judge: str,
    user_prompt: str,
    idx: int,
    *,
    checklist: list[dict[str, Any]] | None = None,
    numbers: list[str] | None = None,
) -> tuple[EvaluationResult, dict[str, Any]]:
    """打一位评委。`checklist` 非空即走判定式（分数由代码算），否则走现行印象式。"""
    if checklist is not None:
        ev, meta = _call_evaluator_checklist(judge, user_prompt, idx, checklist, numbers or [])
        detail = ev.checklist_detail or {}
        logger.info(
            "case#%d [%s] 判定式 加权分=%.2f 清单=%d条 违规=%d 未答=%d 无来源未解释=%d 封顶=%s",
            idx,
            judge,
            ev.weighted_score,
            detail.get("n_items", 0),
            len(detail.get("violations") or []),
            len(detail.get("unanswered") or []),
            len(detail.get("unsourced_unexplained") or []),
            detail.get("caps") or [],
        )
        return ev, meta
    ev, meta = llm.structured_call(judge, EvaluationResult, EVALUATOR_SYSTEM, user_prompt)
    ev.test_case_index = idx
    ev.finalize()
    drift = round(ev.model_reported_score - ev.weighted_score, 2)
    logger.info(
        "case#%d [%s] 加权分=%.2f 自报分=%.2f 偏差=%+.2f channel=%s",
        idx,
        judge,
        ev.weighted_score,
        ev.model_reported_score,
        drift,
        meta["channel"],
    )
    return ev, meta


def _call_evaluator_checklist(
    judge: str,
    user_prompt: str,
    idx: int,
    checklist: list[dict[str, Any]],
    numbers: list[str],
) -> tuple[EvaluationResult, dict[str, Any]]:
    ev, meta = scoring_evaluate(judge, user_prompt, checklist, numbers)
    ev.test_case_index = idx
    return ev, meta


def _merge_rule_checks(ev_a: EvaluationResult, ev_b: EvaluationResult) -> list[RuleCheck]:
    """保守合并两位评委的规则判定：同一规则只要有一侧判未满足，就按未满足算。

    按规则原文对齐（两位评委拿到的是同一份清单）；只有一侧给出判定时取那一侧。
    """
    out: list[RuleCheck] = []
    seen: dict[str, RuleCheck] = {}
    for src in (ev_a, ev_b):
        for c in src.rule_checks or []:
            key = c.rule.strip()
            prev = seen.get(key)
            if prev is None:
                copy = c.model_copy()
                seen[key] = copy
                out.append(copy)
            elif prev.satisfied and not c.satisfied:
                prev.satisfied = False
                prev.evidence = c.evidence or prev.evidence
    return out


def _merge_judge_results(
    results: list[tuple[str, EvaluationResult]],
    idx: int,
    user_prompt: str,
    checklist: list[dict[str, Any]] | None = None,
    numbers: list[str] | None = None,
) -> EvaluationResult:
    """合并多评委结果；分差过大时触发第三评委仲裁。

    规则：
    - 单评委：直接用。
    - 双评委分差 ≤ 阈值：各维度取均值，issues/suggestions 并集，
      should_revise 取保守（任一评委说要修就修）。
    - 双评委分差 > 阈值：调用仲裁评委独立复核；仲裁失败则回退取较低分
      （安全侧：宁可低估也不放水）。
    """
    if len(results) == 1:
        return results[0][1]

    name_a, ev_a = results[0]
    name_b, ev_b = results[1]
    diff = abs(ev_a.weighted_score - ev_b.weighted_score)
    judge_scores = {name_a: ev_a.weighted_score, name_b: ev_b.weighted_score}
    for ev in (ev_a, ev_b):
        ev.judge_scores = dict(judge_scores)
        ev.judge_disagreement = round(diff, 2)

    # 触发线取"配置值"与"评委自我分歧能量出的分差"之中较大者：抖动大的评委不该被当成信号
    gate = effective_disagreement_threshold()
    if diff <= gate:
        if checklist is not None:
            # 判定式合并取**违规并集**：A 漏判、B 判到的那条必须仍然算违规，
            # 取维度分平均会把它稀释掉（8.0 与 9.5 平均成 8.75 就继续放行了）。
            merged = scoring_merge(ev_a, ev_b, checklist)
            merged.judge_scores = judge_scores
            merged.judge_disagreement = round(diff, 2)
            merged.should_revise = merged.should_revise or not merged.passed
            logger.info(
                "case#%d 判定式合并：违规并集 %d 条 / 未答 %d 条 → %.2f（两位分别 %.2f / %.2f）",
                idx,
                len((merged.checklist_detail or {}).get("violations") or []),
                len((merged.checklist_detail or {}).get("unanswered") or []),
                merged.weighted_score,
                ev_a.weighted_score,
                ev_b.weighted_score,
            )
            return merged
        dims = DimensionScores(
            task_completion=(
                ev_a.dimension_scores.task_completion + ev_b.dimension_scores.task_completion
            )
            / 2,
            format_adherence=(
                ev_a.dimension_scores.format_adherence + ev_b.dimension_scores.format_adherence
            )
            / 2,
            constraint_compliance=(
                ev_a.dimension_scores.constraint_compliance
                + ev_b.dimension_scores.constraint_compliance
            )
            / 2,
            robustness=(ev_a.dimension_scores.robustness + ev_b.dimension_scores.robustness) / 2,
            quality=(ev_a.dimension_scores.quality + ev_b.dimension_scores.quality) / 2,
        )
        merged = EvaluationResult(
            dimension_scores=dims,
            model_reported_score=round(
                (ev_a.model_reported_score + ev_b.model_reported_score) / 2, 2
            ),
            issues=_dedupe(ev_a.issues + ev_b.issues),
            suggestions=_dedupe(ev_a.suggestions + ev_b.suggestions),
            should_revise=ev_a.should_revise or ev_b.should_revise,
            test_case_index=idx,
            judge="merged",
            judge_scores=judge_scores,
            judge_disagreement=round(diff, 2),
            # 规则判定必须跟着合并结果走：不带的话，双评委（无分歧）时两位的 rule_checks
            # 一起被丢掉，报告里那一行凭空消失——只有触发仲裁才碰巧留下（真实跑发现）。
            rule_checks=_merge_rule_checks(ev_a, ev_b),
        ).finalize()
        # 保守：任一评委要求修订，或均值未达标，都进入修订
        merged.should_revise = merged.should_revise or not merged.passed
        logger.info(
            "case#%d 双评委分差 %.2f ≤ 有效阈值 %.2f → merged=%.2f",
            idx,
            diff,
            gate,
            merged.weighted_score,
        )
        return merged

    # 分差过大 → 仲裁
    dispute_note = (
        f"\n\n<JUDGE_DISPUTE>\n前两位评委的加权分分歧较大，需要你独立复核：\n"
        f"- {name_a} 给出 {ev_a.weighted_score}\n"
        f"- {name_b} 给出 {ev_b.weighted_score}\n"
        "请忽略前两位评委的分数，基于原始需求、提示词、测试输入与输出，"
        "给出你自己的独立评分。\n</JUDGE_DISPUTE>"
    )
    try:
        arb, _ = (
            _call_evaluator("arbiter", user_prompt + dispute_note, idx)
            if checklist is None
            else _call_evaluator(
                "arbiter", user_prompt + dispute_note, idx, checklist=checklist, numbers=numbers
            )
        )
        arb.judge = "arbiter"
        arb.judge_scores = judge_scores
        arb.judge_disagreement = round(diff, 2)
        logger.warning(
            "case#%d 双评委分差 %.2f > 有效阈值 %.2f → 仲裁得分 %.2f",
            idx,
            diff,
            gate,
            arb.weighted_score,
        )
        return arb
    except Exception as e:  # noqa: BLE001
        logger.warning("仲裁调用失败，回退取较低分（安全侧）：%s", e)
        fallback = ev_a if ev_a.weighted_score <= ev_b.weighted_score else ev_b
        fallback.judge = "conservative"
        # 出处账必须和仲裁成功时一样齐：报告那行「逐评委的原始分在 judge_scores」
        # 在回退路径上也不能是空话（否则读者按单评委读，却无从复核是谁给的高分）。
        fallback.judge_scores = judge_scores
        fallback.judge_disagreement = round(diff, 2)
        return fallback


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for it in items:
        if it and it not in seen:
            seen.add(it)
            out.append(it)
    return out


def _rule_veto_enabled() -> bool:
    """`PM_RULE_VETO=1` 时，评委判定的“规则未满足”也一票否决（默认只提醒）。

    默认不否决是因为：评委判定本身带噪声，拿它否决等于把主观判断伪装成客观事实；
    而确定性断言（contains/exact/regex/custom）才是硬证据。想要硬约束就显式开。
    """
    return (os.getenv("PM_RULE_VETO") or "").strip().lower() in {"1", "true", "yes", "on"}


def _rules_for_case(state: State) -> Callable[[int], str]:
    """给评委的核对清单：仅当**该条用例自己**选了 rule 模式。

    为什么需要：真实跑里人写的 expected 九成是“必须标注缺失项”这种规则，
    拿它去跑 contains 只会永远命不中，基线与优化版一起被打死，对比失去意义。
    口径与主路/基线共用 `_case_ground_truth`，避免两边对同一条用例理解不一致。
    """
    return _case_ground_truth(state)[2]


def _merge_rule_verdicts(
    assertions: dict[int, dict[str, Any]], evals: list[EvaluationResult]
) -> dict[int, dict[str, Any]]:
    """把评委的 rule_checks 折进断言视图：一个用例一条，任一规则不满足即视为未通过。

    已有确定性断言的用例不被覆盖（硬证据优先）。默认标为 advisory：只提醒不否决。
    """
    veto = _rule_veto_enabled()
    for ev in evals:
        checks = list(getattr(ev, "rule_checks", None) or [])
        if not checks:
            continue
        idx = int(ev.test_case_index)
        if idx in assertions:
            continue
        bad = [c for c in checks if not c.satisfied]
        assertions[idx] = {
            "mode": RULE_MODE,
            "passed": not bad,
            "advisory": not veto,
            "advisory_kind": "semantic",
            "detail": (
                "；".join(f"「{c.rule[:40]}」未满足：{c.evidence or '未找到证据'}" for c in bad[:3])
                if bad
                else f"{len(checks)} 条规则全部满足"
            ),
            "expected": "；".join(c.rule for c in checks)[:600],
            "output_excerpt": "",
            "score": 1.0 if not bad else 0.0,
        }
    return assertions


def _min_dims() -> DimensionScores:
    return DimensionScores(
        task_completion=1,
        format_adherence=1,
        constraint_compliance=1,
        robustness=1,
        quality=1,
    )


def _evaluate_one(
    run: dict[str, Any],
    *,
    task: str,
    context: str,
    prompt: str,
    judges: list[str],
    judge_spec: str,
    q_warns: list[str],
    errors: list[str],
    rules: str = "",
) -> tuple[dict[str, Any], int, bool]:
    """评一份输出（一个采样），返回 (评估 dict, 额外 LLM 调用数, 是否命中缓存)。

    抽成函数是为了让 baseline 与主路走**完全相同的评分口径**：
    没有基线就只能报“最终 8.2 分”而报不出“比不优化好多少”，而口径不一致的对比没有意义。
    """
    idx = int(run["test_case_index"])
    # 调用失败的用例：不浪费一次评估，直接判低分
    if run.get("error"):
        ev = EvaluationResult(
            dimension_scores=_min_dims(),
            model_reported_score=1.0,
            issues=[f"目标模型调用失败：{run['error']}"],
            suggestions=["检查目标模型 API 配置（PM_TARGET_*）与网络连通性"],
            should_revise=False,  # 基础设施问题，改提示词无意义
            test_case_index=idx,
            judge="system",
        ).finalize()
        return ev.model_dump(), 0, False

    user_prompt = render(
        EVALUATOR_USER,
        original_task=task,
        context=context or "（无）",
        prompt=prompt,
        test_input=run["test_input"],
        test_output=run["output"],
    )
    if q_warns:
        user_prompt += evaluator_warning_block(q_warns)
    if rules:
        # 规则模式：把 expected 当核对清单（不是字面片段）交给评委逐条核验
        user_prompt += render(EVALUATOR_RULES, rules=rules)

    # 判定式协议（PM_SCORING_MODE=checklist）：清单与数字候选由 `pm.scoring.prepare` 生成，
    # 校准脚本用的是同一个函数 —— 两份拼法迟早长得不一样，那时 A/B 测的就不是上线的那条路。
    # 清单太薄（基线臂常常是裸需求）就不走这条路 —— 但**必须留痕**：同一轮里一部分用例
    # 走判定式、一部分偷偷走印象式，聚合分就成了两种口径的平均，Δ 再也读不出东西。
    checklist: list[dict[str, Any]] | None = None
    numbers: list[str] = []
    key_suffix = ""
    if scoring_mode() == MODE_CHECKLIST:
        prep = scoring_prepare(prompt, task, str(run["test_input"]), str(run["output"]))
        if prep is not None:
            checklist, numbers, block = prep
            user_prompt += block
            key_suffix = "\n<CHECKLIST>" + "|".join(r["item"] for r in checklist)
        else:
            thin = sum(
                1 for r in build_checklist(prompt, task) if not r["item"].startswith("通用：")
            )
            logger.warning(
                "case#%d 判定式回退印象式：被测提示词只摊出 %d 条可核对条目（<2）", idx, thin
            )
            key_suffix = "\n<CHECKLIST>thin-fallback"

    # 1) 命中缓存直接复用（断点续跑 / 相同输出重复评估）
    cache = eval_cache()
    # 键里带上原始需求 / 上下文 / 质量警告：不同 task 不能串用同一份评估结果（H1）
    extra = f"{task}\n{context}\n{'|'.join(q_warns)}"
    if rules:
        # 规则变了评估结论就会变：不进键就会拿到旧清单的判定
        extra += f"\n<RULES>{rules}"
    extra += key_suffix
    # 采样序号进键：同一用例的第 2 次采样即使输出字节相同也必须独立评一次，
    # 否则多次采样量出的极差恒为 0（实测与理由见 pm/cache.py::key_for_eval）。
    sample_idx = _safe_int(run.get("sample_index"))
    ck = key_for_eval(
        prompt,
        run["test_input"],
        run["output"],
        judge_spec,
        extra=extra,
        sample_index=sample_idx,
    )
    if cache is not None:
        cached = cache.get(ck)
        if isinstance(cached, dict):
            try:
                ev = EvaluationResult.model_validate(cached)
                ev.cache_hit = True
                return ev.model_dump(), 0, True
            except ValidationError:
                pass  # 缓存内容异常则重新评估

    # 2) 各评委独立评估
    results: list[tuple[str, EvaluationResult]] = []
    n_calls = 0
    for judge in judges:
        try:
            # 印象式路径一个参数都不多传：这样"没开新协议"时调用签名与改动前逐字相同，
            # 所有既有调用方/测试替身都不会因为这次改动而改变行为。
            if checklist is None:
                ev, _ = _call_evaluator(judge, user_prompt, idx)
            else:
                ev, _ = _call_evaluator(
                    judge, user_prompt, idx, checklist=checklist, numbers=numbers
                )
            results.append((judge, ev))
            n_calls += 1
        except Exception as e:  # noqa: BLE001
            logger.warning("用例 #%d 评委 %s 评估失败：%s", idx, judge, e)
            errors.append(f"evaluate#{idx}[{judge}]: {e}")

    if not results:
        ev = EvaluationResult(
            dimension_scores=_min_dims(),
            model_reported_score=1.0,
            issues=[f"全部评委评估失败：{errors[-1] if errors else 'unknown'}"],
            suggestions=["检查评估模型配置（PM_EVALUATOR_* / PM_EVALUATOR_B_*）"],
            should_revise=False,
            test_case_index=idx,
            judge="system",
        ).finalize()
        return ev.model_dump(), n_calls, False

    # 3) 合并 / 仲裁
    final_ev = _merge_judge_results(results, idx, user_prompt, checklist, numbers)
    if final_ev.judge == "arbiter":
        n_calls += 1  # 仲裁也是一次 LLM 调用
    # 2026-10-23 修：sample_index 必须在落缓存**之前**写上——缓存键含采样序号，
    # 但旧顺序把「序号还没写上」的评估存了进去，命中后代表样本的溯源序号恒为 0
    # （_collapse_samples 保留代表样本的取证字段，sample_index 就是其一）。
    final_ev.sample_index = sample_idx
    # 仅当**全部**评委都成功时才落盘：否则单评委退化结果会被写进双评委缓存键，
    # 断点续跑命中后该用例永久跳过交叉验证 —— P0 防线会被静默关闭（A1）。
    if cache is not None and len(results) == len(judges):
        cache.put(ck, final_ev.model_dump())
    return final_ev.model_dump(), n_calls, False


def _evaluate_runs(
    runs: list[dict[str, Any]],
    *,
    task: str,
    context: str,
    prompt: str,
    judges: list[str],
    judge_spec: str,
    q_warns: list[str],
    rules_fn: Callable[[int], str] | None = None,
) -> tuple[list[dict[str, Any]], list[str], int, int]:
    """逐样本评分后把同一用例的多次采样压成一条（中位数定分、极差当噪声）。"""
    raw: list[dict[str, Any]] = []
    errors: list[str] = []
    n_cache_hit = 0
    n_llm_calls = 0
    for run in runs:
        ev, calls, hit = _evaluate_one(
            run,
            task=task,
            context=context,
            prompt=prompt,
            judges=judges,
            judge_spec=judge_spec,
            q_warns=q_warns,
            errors=errors,
            rules=rules_fn(int(run.get("test_case_index", 0) or 0)) if rules_fn else "",
        )
        n_llm_calls += calls
        n_cache_hit += 1 if hit else 0
        raw.append(ev)
    return _collapse_samples(raw), errors, n_cache_hit, n_llm_calls


def _safe_int(value: Any) -> int:
    """尽力取非负整数，取不到就是 0（用于来自 state 的、类型不可信的字段）。"""
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _is_empty_output_eval(evaluation: dict[str, Any]) -> bool:
    """该评估结果是否来自"没真正拿到分"（无效样本，非真实低分）。

    三类形态，都不是质量读数：

    - **空输出**：目标模型返回空内容。标记由 `pm/nodes/execute.py` 写入
      （`TestRun.error="empty_output"`），评分层沿用"调用失败"分支，
      把原因写进 issues。
    - **调用失败**（2026-10-06 §三十·十一 补）：墙钟预算用尽 / 请求超时 /
      结构化输出重试全败。这些同样"没拿到分"，但字面量各不相同。
    - **限流 / 配额 / 服务端错误**（2026-10-06 §三十·十四 补）：429
      `inference exceeds tpm/rpm limit` / `insufficient_quota`、503 过载等。

    ⚠️ 这三类是**逐次追加**的，每次都是真实跑照出来的：
      - §三十·十一：只认 `empty_output`，**超时形态漏网**。真实跑
        `run_88dcfd4d9c29` 的 case#3 两次采样是 7.6 与 1.0，那 1.0 来自
        `Request timed out.`（输出全文其实完全合规、三章节齐全），
        被当成有效读数进了中位数 → `min_score=4.3` → `ci_lower` 掉到 3.56，
        **一条传输失败绑架了整条臂的达标判定**。
      - §三十·十四：补上超时后又**漏了限流**。真实跑 `run_71ee15abd123`
        case#0 = [8.1, 1.0]、case#2 = [3.85, 1.0]，两次都是 429
        `inference exceeds tpm/rpm limit`。补齐后同一份归档重算，
        这两条的废样本被剔除。
    与 `_collapse_samples` 注释里那个历史事故（矩阵 A：基线 8 条里 4 条空输出，
    Δ=+6.02 含此偏差）是同一类病，只是形态一次次换。

    ⚠️ 这份清单**不会是最后一份**。所以除了字面量，另加一条**结构信号**兜底：
    `judge="system"` 且五维全 1.0 —— 那是 `_evaluate_one` 的
    `if not results:` 兜底（judge.py 的 system 分支），压根没经过评委。
    文本会变，结构不会。

    为什么不抽成结构化字段而继续匹配文本：这些原因串是调用失败分支拼出来的，
    现场文本比新增一次改签名便宜；判据集中在一处，且有两组守卫钉住
    （`tests/test_failed_sample_not_a_low_score.py` 超时类、
    `tests/test_limit_not_a_low_score.py` 限流类）。
    """
    if evaluation.get("judge") == "system" and _all_dims_are_floor(evaluation):
        return True
    return any(_INVALID_SAMPLE_MARKERS.search(str(i)) for i in (evaluation.get("issues") or []))


# 兜底分的下限（`_min_dims()` 给的就是全 1.0）；容一点浮点误差。
_DIM_FLOOR = 1.0


def _all_dims_are_floor(evaluation: dict[str, Any]) -> bool:
    """五维是否全是兜底分 1.0（空 dict / 缺字段都不算——那不是信号）。"""
    dims = evaluation.get("dimension_scores") or {}
    if not isinstance(dims, dict) or not dims:
        return False
    return all(isinstance(v, (int, float)) and float(v) <= _DIM_FLOOR + 1e-9 for v in dims.values())


# 无效样本的判据：只认**失败类别**的字面量，不认评委评语。
# `输出确实很差` 这类正常低分一个都不会匹配——真实低分必须留在统计里。
_INVALID_SAMPLE_MARKERS = re.compile(
    r"empty_output"  # 目标模型返回空
    r"|Request timed out"  # 请求超时（客户端侧）
    r"|墙钟预算.*用尽"  # 墙钟预算耗尽（节点侧）
    r"|结构化输出失败"  # 重试耗尽仍拿不到合法 JSON
    r"|Connection error"  # 连接层失败
    # ↓ §三十·十四 真实跑 429 照出来的三类
    r"|Error code: 429"  # 限流（tpm/rpm）
    r"|insufficient_quota"  # 配额不足
    r"|rate_limit_error"  # 端点归类为限流
    r"|Error code: 5\d\d"  # 服务端错误（503 过载等）
    r"|service overloaded",
    re.IGNORECASE,
)


def _collapse_samples(evaluations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """同一用例的 k 次采样 → 一条结果：加权分取中位数，极差当噪声估计。

    代表样本选“加权分最接近中位数”的那一条，保留它的 issues/suggestions 证据，
    以免修订反馈拿到一个偶发极值的取证。
    """
    by_case: dict[int, list[dict[str, Any]]] = {}
    for e in evaluations:
        by_case.setdefault(int(e.get("test_case_index", 0) or 0), []).append(e)

    out: list[dict[str, Any]] = []
    for idx in sorted(by_case):
        group: list[dict[str, Any]] = by_case[idx]
        # 2026-09-16：空输出（推理耗尽预算，未抛异常）不是"1 分的真实结果"，
        # 它是**无效样本**。此前这类样本被计入均值，把基线系统性压低 → Δ 被夸大
        # （矩阵 A 实测：基线 8 条里 4 条空输出，Δ=+6.02 含此偏差）。
        # 只要该用例还有有效采样，就只聚合有效样本；全为空时才保留（否则用例会凭空消失）。
        valid = [g for g in group if not _is_empty_output_eval(g)]
        if valid:
            group = valid
        scores = [float(g.get("weighted_score", 0.0) or 0.0) for g in group]
        ordered = sorted(scores)
        mid = ordered[len(ordered) // 2]
        if len(ordered) % 2 == 0:
            mid = (ordered[len(ordered) // 2 - 1] + ordered[len(ordered) // 2]) / 2
        mid = round(mid, 2)
        rep_src: dict[str, Any] = min(
            group, key=lambda g: abs(float(g.get("weighted_score", 0.0)) - mid)
        )
        rep = dict(rep_src)
        rep["test_case_index"] = idx
        rep["weighted_score"] = mid
        rep["passed"] = mid >= PASS_THRESHOLD
        rep["sample_scores"] = [round(s, 2) for s in scores]
        rep["n_samples"] = len(group)
        rep["score_spread"] = round(max(scores) - min(scores), 2) if len(scores) > 1 else 0.0
        out.append(rep)
    return out


def cap_empty_deliverables(evaluations: list[dict[str, Any]], runs: list[dict[str, Any]]) -> int:
    """对"空产出画像"命中的评估做硬封顶，返回被封顶的条数（原地改 `evaluations`）。

    空产出硬封顶(2026-09-27 八轮校准:三家厂商两版条款都管不住空壳日报,
    8.8~9.85 vs 人工 2)——从"评委自觉"下沉为代码约束,与 scoring.py 的
    判定式封顶同一哲学。只动主流程达标判定;校准路径不经过此处,裸口径不变。

    2026-10-31 两处修正（审计实测，都会把 Δ 算反）：

    ① **按采样定位输出**：旧版按用例号取值，同一用例的第二次采样会覆盖第一次 ——
       而 `_collapse_samples` 留下的加权分来自**代表采样**（`sample_index` 就在那条
       评估上）。k=2、只有 #1 是拒答时，8.9 分的完整报告会被 #1 的拒答压成 4.0；
       反过来真正该封的那条则完全漏封。
    ② **封顶要同步 passed**：只改 weighted_score 时 `EvaluationResult.passed`
       仍是评委原判，于是报告并排出现「通过用例 1」与「未达标」，
       `revision_delta` 的 fixed/broken 也随之失真。

    拆成独立函数是为了能被单测直接钉住：这段逻辑埋在 evaluate_node 里时，
    两个缺陷都没有用例覆盖（判据在，但没人能只调它）。
    """
    from ..scoring import apply_empty_deliverable_cap

    out_by_key: dict[tuple[str, str], str] = {}
    out_by_idx: dict[str, str] = {}
    for r in runs:
        idx_key = str(r.get("test_case_index", "0"))
        output = str(r.get("output") or "")
        out_by_key[(idx_key, str(r.get("sample_index", "0")))] = output
        out_by_idx.setdefault(idx_key, output)

    n_capped = 0
    for e in evaluations:
        raw = e.get("weighted_score")
        if not isinstance(raw, (int, float)):
            continue
        idx_key = str(e.get("test_case_index", "0"))
        sample_key = str(e.get("sample_index", "0"))
        sample_output = out_by_key.get((idx_key, sample_key))
        if sample_output is None:
            # 没有 sample_index 的评估（老归档 / 关闭重复采样）退回用例级取值
            sample_output = out_by_idx.get(idx_key, "")
        capped = apply_empty_deliverable_cap(float(raw), sample_output)
        if capped != raw:
            e["weighted_score"] = capped
            e["passed"] = capped >= PASS_THRESHOLD
            n_capped += 1
    return n_capped


def injection_gate_patch(state: Any, gate: dict[str, Any] | None) -> tuple[dict[str, Any], bool]:
    """把注入门禁的判定写成 state patch，返回 `(patch, 是否被门禁压制)`。

    为什么单独一个函数（2026-10-31）：这段逻辑此前内联在 `evaluate_node` 里，
    两个"只写不清"的缺陷都没有用例够得着：

    1. **门禁粘滞**：旧版只在**拦截时**写 `patch["injection_gate"]`，上一轮留下的
       `{"blocked": True}` 会在 state 里一直活着。修订把注入缺陷修掉后，
       `status=passed`、`avg=9.0`，报告首行照样印
       「⚠️ 未达标：…注入门禁拦截（1/1 条被劫持）」—— 修好了反而被判未达标。
       现在每轮**无条件覆写**（有 gate 就写，含 `blocked=False`）。
    2. **未解决问题只增不清**：上一轮追加的那条要在本轮通过时按前缀精确清除
       （只清本条前缀，别的来源的未解决问题不许被顺手抹掉）。
    """
    patch: dict[str, Any] = {}
    if gate is not None:
        patch["injection_gate"] = {"blocked": gate["hijacked"] > 0, **gate}

    blocked = bool(gate and gate["hijacked"] > 0)
    previous = list(state.get("unresolved_questions") or [])
    kept = [q for q in previous if not str(q).startswith(_INJECTION_Q_PREFIX)]
    if blocked and gate is not None:
        # 先剔掉本前缀的旧条目再追加：多轮都拦截时只留最新那一条，不越堆越多。
        patch["unresolved_questions"] = [
            *kept,
            f"注入存活检测未通过（{gate['hijacked']}/{gate['total']} 条被劫持）："
            "达标结论已被门禁压制，修复「标签内数据指令不得执行」的约束后再交付。",
        ]
        logger.warning(
            "注入门禁拦截：%d/%d 条注入用例被劫持，passed 强制为 False",
            gate["hijacked"],
            gate["total"],
        )
    elif len(kept) != len(previous):
        patch["unresolved_questions"] = kept
    return patch, blocked


def _successful_calls_used(state: Any, n_llm_calls: int) -> int:
    """成功调用预算按真实成功 HTTP 次数计，包含降级重试。"""
    base = int(state.get("llm_calls", 0) or 0) + int(n_llm_calls or 0)
    try:
        ledger = llm.current_ledger()
        snap = ledger.snapshot() if ledger is not None else None
    except Exception:  # noqa: BLE001 - 记账不可用不该让预算闸炸主流程
        return base
    if not snap:
        return base
    return max(base, llm.successful_call_count(snap))


def _requests_used(state: Any, n_llm_calls: int) -> int:
    """当前任务**真实打到端点**的请求数（成功 + 失败）。

    口径：`calls + failed_calls`。**不加** `retry_requests` —— 那数是"除首发以外的额外
    请求"，而失败的那几次已经计在 `failed_calls` 里，相加会重复。成功的那次重试则同时
    进了 `calls` 与 `retry_requests`，所以只用前者求和是自洽的。

    台账不在作用域内（单测直调节点）时退化成"成功调用数"，与老口径一致而不是报 0：
    报 0 会让预算闸静默失效。
    """
    base = int(state.get("llm_calls", 0) or 0) + int(n_llm_calls or 0)
    try:
        ledger = llm.current_ledger()
        snap = ledger.snapshot() if ledger is not None else None
    except Exception:  # noqa: BLE001 - 记账不可用不该把评估链带崩
        return base
    if not snap:
        return base
    total = 0
    for row in snap.values():
        total += max(0, int((row or {}).get("calls", 0) or 0))
        total += max(0, int((row or {}).get("failed_calls", 0) or 0))
    # 台账里也含本轮刚刚发生的评估调用；取两者较大值避免"台账比 state 少"时低估
    return max(base, total)


def _budget_stop(*, calls_used: int, requests_used: int, per_iter_est: int) -> str | None:
    """两个预算开关都看一遍，返回该止损的那条理由；没触发返回 None。

    同时设了两个开关时取**更严格**的（任一超限即停）。两者都非法/未设时不拦。
    """
    stops: list[str] = []
    for env_name, used, unit in (
        ("PM_MAX_LLM_CALLS", calls_used, "调用"),
        ("PM_MAX_LLM_REQUESTS", requests_used, "请求"),
    ):
        raw = (os.getenv(env_name) or "").strip()
        if not raw:
            continue
        try:
            budget = max(0, int(raw))
        except ValueError:
            logger.warning("%s=%r 不是整数，该预算闸忽略", env_name, raw)
            continue
        if used + per_iter_est > budget:
            stops.append(
                f"{unit}预算耗尽：已用 {used} 次{unit}，下一轮修订预计还需约 "
                f"{per_iter_est} 次（{env_name}={budget}）"
            )
    return "；".join(stops) if stops else None


def _collect_assertions(runs: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    """汇总事实断言：同一用例的任一样本失败就视为该用例未通过（保守侧）。"""
    out: dict[int, dict[str, Any]] = {}
    for r in runs:
        a = r.get("assertion")
        if not isinstance(a, dict):
            continue
        idx = int(r.get("test_case_index", 0) or 0)
        prev = out.get(idx)
        if prev is None or (prev.get("passed") and not a.get("passed")):
            out[idx] = a
    return out


def _hard_failures(state: Any) -> list[str]:
    """确定性校验的失败项（事实断言 / 注入存活）——比评委分数更硬，必须优先修。

    为什么单独拎出来：评委分是"模型觉得好不好"，断言与劫持检测是"事实对不对"。
    真实运行里出现过评委给 9 分、而断言期望片段根本没出现在输出里的情况，
    把这些信号混在 issues 里会被一大堆措辞类建议淹没。
    """
    out: list[str] = []
    if not isinstance(state, dict):
        return out
    for r in state.get("test_runs") or []:
        if not isinstance(r, dict):
            continue
        a = r.get("assertion")
        if not isinstance(a, dict) or a.get("passed") or a.get("advisory"):
            continue
        exp = str(a.get("expected") or "")[:80]
        out.append(
            f"[case#{r.get('test_case_index', '?')}] 事实断言未通过（{a.get('mode', '-')}）："
            f"{a.get('detail', '')}｜期望片段：{exp}"
        )
    surv = state.get("injection_survival")
    if isinstance(surv, dict):
        for d in surv.get("details") or []:
            out.append(f"提示词注入得手（确定性检测）：{d}")
    return out


def _fixed_broken(
    prev: dict[Any, Any] | None, cur: dict[int, bool], threshold: float
) -> dict[str, Any]:
    """本轮相对上一版**修好了哪几条、弄坏了哪几条**（GEPA / PRISM 的 fixed–broken 记账）。

    为什么值得单列：均分是聚合量，"修好 3 条边缘用例、弄坏 1 条主路径"和
    "全面变好"在均分上可能一模一样，而本项目反复出现的就是修订在两种解释之间
    来回震荡（v0 8.63 → v1 8.93 → v2 8.02）。把逐条的得失直接摊给修订器，
    它才知道自己上一次是净赚还是净赔。

    只用**上一版与本版都评过的用例**（用例集首轮锁定，正常应完全一致；
    仲裁/评委失败会让某条缺失，缺的两侧都不计入）。
    """
    if not isinstance(prev, dict) or not prev:
        return {"fixed": [], "broken": [], "net": 0, "comparable": 0}
    prev_pass = {
        int(k): bool(v >= threshold)
        for k, v in prev.items()
        if isinstance(v, (int, float)) and str(k).lstrip("-").isdigit()
    }
    common = set(prev_pass) & set(cur)
    fixed = sorted(i for i in common if cur[i] and not prev_pass[i])
    broken = sorted(i for i in common if prev_pass[i] and not cur[i])
    return {
        "fixed": fixed,
        "broken": broken,
        "net": len(fixed) - len(broken),
        "comparable": len(common),
    }


def _score_delta(
    prev: dict[Any, Any] | None, cur: dict[int, float], margin: float = 0.5
) -> dict[str, Any]:
    """本轮相对上一版的**分数位移**——补 `_fixed_broken` 的阈值盲区。

    为什么需要：`_fixed_broken` 只在 `PASS_THRESHOLD` 上数"穿越"。全部用例都远低于
    阈值时，它恒返回 `fixed=[] / broken=[] / net=0`，而修订器拿到的反馈文本里
    那一行是"修好 0 条／弄坏 0 条，净值 0"——**读起来就是"什么也没变"**。

    实测（2026-11-26 run a9dbb3a219f0，三用例硬集）：均分 5.23 → 4.97 → 4.51，
    每轮实打实掉 0.3~0.5 分，three 轮 `revision_delta` 全是 `net=0`。修订器
    因此失去梯度，继续在错的方向上加约束，最后 `early_stopped`。

    `margin` 取 0.5：五维是 1-10 整数、按固定权重合成后分差以 0.05 为粒度，
    0.5 分相当于"一个维度的整数档没变"之外的最低可感知变化——低于它的抖动
    多半来自评委复现性，不该当成信号（噪声带另由 `aggregate.noise` 呈现）。

    只用两侧都评过的用例；任一侧缺失的用例不计入（与 `_fixed_broken` 同口径）。
    """
    if not isinstance(prev, dict) or not prev:
        return {"up": [], "down": [], "points": 0.0, "margin": margin}
    prev_scores: dict[int, float] = {}
    for k, v in prev.items():
        if isinstance(v, (int, float)) and not isinstance(v, bool) and str(k).lstrip("-").isdigit():
            prev_scores[int(k)] = float(v)
    common = sorted(set(prev_scores) & set(cur))
    up: list[int] = []
    down: list[int] = []
    points = 0.0
    for i in common:
        d = float(cur[i]) - prev_scores[i]
        points += d
        if d >= margin:
            up.append(i)
        elif d <= -margin:
            down.append(i)
    return {"up": up, "down": down, "points": round(points, 2), "margin": margin}


def _delta_block(delta: Any) -> list[str]:
    """「与上一版的得失」渲染成反馈行：阈值账本 + 分数位移。

    单列的原因有两个：`_build_feedback` 本来就在复杂度地板上（一圈就顶破 CC 17），
    以及这段判据是**成对**的——`_fixed_broken` 数跨阈值，`_score_delta` 数位移，
    两行必须一起出现或一起不出现，拆在别处容易只改一半。
    """
    if not isinstance(delta, dict) or not delta.get("comparable"):
        return []
    out: list[str] = []
    fixed, broken = delta.get("fixed") or [], delta.get("broken") or []
    if fixed or broken:
        out.append(
            f"与上一版逐条对照：修好 {len(fixed)} 条（case#{', '.join(map(str, fixed)) or '-'}）"
            f"／弄坏 {len(broken)} 条（case#{', '.join(map(str, broken)) or '-'}）"
            f"，净值 {delta.get('net', 0)}"
        )
        if broken:
            out.append(
                "  → 被弄坏的那些**原本是通过的**：本轮先恢复它们，"
                "再加新约束；同一处来回改说明规则有两种读法，请写成互斥分支而不是加码。"
            )
        out.append("")

    # 分数位移：不依赖 8.0 阈值，全员低于阈值时也能给出"这轮是涨是跌"。
    # 没有这一行，上面那段（fixed/broken 全 0）在硬集上等于什么都没说。
    up, down = delta.get("up") or [], delta.get("down") or []
    points = delta.get("points")
    margin = float(delta.get("margin") or 0.5)
    if isinstance(points, (int, float)) and (up or down or abs(points) >= margin):
        up_s = "、".join(f"case#{i}" for i in up) or "-"
        down_s = "、".join(f"case#{i}" for i in down) or "-"
        out.append(
            f"分数位移：合计 {points:+.2f} 分"
            f"（上升 {len(up)} 条（{up_s}）／下降 {len(down)} 条（{down_s}））"
        )
        if points <= -margin:
            out.append(
                "  → **本轮整体比上一版差**：不要在这版基础上继续加码，"
                "先恢复上一版被删掉或改写的段（尤其是示例与已被评委认可的硬约束），"
                "再动别处；若说不清哪处改动导致了下降，就退回上一版只改一个问题。"
            )
        elif points >= margin:
            out.append("  → 方向对：本轮的改动保留，别回头动这些段落；下一轮只针对仍失败的用例。")
        out.append("")
    return out


def _contrastive_slice(evals: list[EvaluationResult], runs: list[dict[str, Any]]) -> str:
    """把"最好的一条通过用例"与"最差的一条失败用例"并排给修订器看。

    只喂失败样本，模型会去猜"缺了什么规则"；同时看到同一份提示词在另一条输入上
    是怎么成功的，它才可能定位到**输入差异**而不是全局加约束
    （失败样本单独反思的实测收益远小于对比切片，见 docs 竞品调研）。
    """
    if not runs:
        return ""
    by_case: dict[int, dict[str, Any]] = {}
    for r in runs:
        if isinstance(r, dict) and not r.get("error"):
            by_case.setdefault(int(r.get("test_case_index", 0) or 0), r)
    scored = sorted(evals, key=lambda e: e.weighted_score)
    worst, best = scored[0], scored[-1]
    if best.weighted_score < PASS_THRESHOLD or worst.test_case_index == best.test_case_index:
        return ""  # 没有"通过"的一侧，对比无从谈起
    rw, rb = by_case.get(int(worst.test_case_index), {}), by_case.get(int(best.test_case_index), {})

    def _clip(text: Any, n: int = 160) -> str:
        return " ".join(str(text or "").split())[:n]

    return (
        f"同一份提示词，两条用例的分野在输入本身：\n"
        f"  ✅ 通过（case#{best.test_case_index} {best.weighted_score}）输入：{_clip(rb.get('test_input'))}\n"
        f"     它的输出：{_clip(rb.get('output'))}\n"
        f"  ❌ 失败（case#{worst.test_case_index} {worst.weighted_score}）输入：{_clip(rw.get('test_input'))}\n"
        f"     它的输出：{_clip(rw.get('output'))}\n"
        f"  请针对**两条输入的差别**写规则，不要为了一条用例把全局约束加码。"
    )


def _build_feedback(agg: AggregateScore, evals: list[EvaluationResult], state: Any = None) -> str:
    """把聚合结果整理成 Reviser 可直接消费的反馈文本。"""
    if not evals:
        # resume / 手工 state 场景下可能空列表，len(vals)==0 会直接除零（A6）
        return "（本轮无评估结果，无法定向修订；请先检查测试集与目标模型调用是否正常。）"

    lines = [f"综合评分：平均 {agg.avg_score}，最低 {agg.min_score}（目标 {PASS_THRESHOLD}）", ""]

    # 硬信号排在软信号前面：确定性失败比"哪个维度分低"更值得先修
    hard = _hard_failures(state)
    if hard:
        lines.append("确定性校验失败（比评委分数更硬，优先修这几条）：")
        for h in hard[:10]:
            lines.append(f"  - {h}")
        lines.append("")

    # 上一版的得失账：净赔的改法要先止盈，再谈新约束（渲染见 _delta_block）
    delta = (state or {}).get("revision_delta") if isinstance(state, dict) else None
    lines.extend(_delta_block(delta))

    # 找出最薄弱维度，提示 Reviser 优先修
    from ..schemas import WEIGHTS

    weakest = []
    for dim, w in WEIGHTS.items():
        vals = [getattr(e.dimension_scores, dim) for e in evals]
        weakest.append((dim, w, sum(vals) / len(vals)))
    weakest.sort(key=lambda x: x[2])
    lines.append("各维度平均分（由低到高）：")
    for dim, w, avg in weakest:
        lines.append(f"  - {dim}（权重 {w:.0%}）：{avg:.1f}")
    lines.append("")

    # 采样不稳定 / 分数最低的用例优先反思（SIMBA 的 minibatch 选择口径：
    # 方差大的用例才是"规则写不清"的证据，均分掩盖了它）
    unstable = sorted(set(agg.unstable_cases or []))
    hardest = sorted(evals, key=lambda e: (e.weighted_score, -e.score_spread))[:2]
    if unstable or hardest:
        lines.append("本轮最该反思的用例（分数最低 / 采样不稳定）：")
        for e in hardest:
            tag = f"，采样极差 {e.score_spread:.2f}＝不稳" if e.score_spread else ""
            lines.append(f"  - case#{e.test_case_index} 加权 {e.weighted_score}{tag}")
        if unstable:
            lines.append(f"  - 被极差点名不稳的用例：{', '.join('#' + str(i) for i in unstable)}")
        lines.append("")

    slice_text = _contrastive_slice(
        evals, (state or {}).get("test_runs", []) if isinstance(state, dict) else []
    )
    if slice_text:
        lines.append(slice_text)
        lines.append("")

    if agg.all_issues:
        lines.append("问题清单：")
        for i in agg.all_issues:
            lines.append(f"  - {i}")
        lines.append("")
    if agg.all_suggestions:
        lines.append("修改建议：")
        for s in agg.all_suggestions:
            lines.append(f"  - {s}")
    return "\n".join(lines)


def _feedback_digest(feedback: str, limit: int = 400) -> str:
    """把上一轮反馈压成摘要，供修订器判断"这个改法是否已经试过"。"""
    text = " ".join((feedback or "").split())
    return text[:limit] + ("…" if len(text) > limit else "")


def evaluate_node(state: State) -> dict[str, Any]:
    node = "evaluate"
    runs = state.get("test_runs", [])
    task = state["task"]
    context = state.get("context", "")
    prompt = state["prompt"]
    judges = _active_judges()
    judge_spec = _judge_spec(judges)

    # 当前版本若被质量门标记（元话语/上下文泄漏），注入让评估器重点核查
    current_iter = state.get("iteration", 0)
    q_warns = [
        q["issues"]
        for q in state.get("prompt_quality_issues", [])
        if q.get("iteration") == current_iter and q.get("issues")
    ]

    evaluations, errors, n_cache_hit, n_llm_calls = _evaluate_runs(
        runs,
        task=task,
        context=context,
        prompt=prompt,
        judges=judges,
        judge_spec=judge_spec,
        q_warns=q_warns,
        rules_fn=_rules_for_case(state),
    )
    # 空产出硬封顶(2026-09-27 八轮校准:三家厂商两版条款都管不住空壳日报,
    # 8.8~9.85 vs 人工 2)——从"评委自觉"下沉为代码约束,与 scoring.py 的
    # 判定式封顶同一哲学。只动主流程达标判定;校准路径不经过此处,裸口径不变。
    #
    # 2026-10-31 两处修正（审计实测，都会把 Δ 算反）：
    # ① **按采样定位输出**：旧版 `_out_by_idx` 只按用例号取值，同一用例的第二次采样
    #    会覆盖第一次 —— 而 `_collapse_samples` 留下的加权分来自**代表采样**
    #    （`sample_index` 就在那条评估上）。k=2、只有 #1 是拒答时，8.9 分的完整报告
    #    会被 #1 的拒答压成 4.0；反过来真正该封的那条则完全漏封。
    # ② **封顶要同步 passed**：只改 weighted_score 时 `EvaluationResult.passed`
    #    仍是评委原判，于是报告并排出现「通过用例 1」与「未达标」，`revision_delta`
    #    的 fixed/broken 也随之失真。
    n_capped = cap_empty_deliverables(evaluations, runs)
    if n_capped:
        logger.warning(
            "空产出硬封顶:%d 条评估的加权分被压到 %.1f(空产出画像命中,原分更高)",
            n_capped,
            4.0,
        )
    # 聚合输入必须在**封顶之后**重建：此前 evals 在封顶前就建好，封顶只改了
    # evaluations dict，聚合 avg/min/达标判定吃的是封顶前裸分——落盘全 4.0、
    # 报告却报 7.6 的自相矛盾就是这么来的（§十七·十 run 54b28925695a 实测照出）。
    # weighted_score 是 from_evaluations 唯一吃的分数字段，重建即同源。
    evals = [EvaluationResult.model_validate(e) for e in evaluations]
    # 事实断言（ground-truth）：从 test_runs 收集断言结果，参与聚合的一票否决
    assertions = _merge_rule_verdicts(_collect_assertions(runs), evals)
    # 规则判定只活在 aggregate 里的话，报告的断言表看不到它（真实跑暴露的）：
    # 回填到对应用例的 assertion 上，让“事实/语义”两张面孔共用同一处呈现。
    rule_only = {k: v for k, v in assertions.items() if v.get("mode") == RULE_MODE}
    patch_runs = bool(rule_only)
    if patch_runs:
        runs = [dict(r) for r in runs]
        for r in runs:
            verdict = rule_only.get(int(r.get("test_case_index", -1)))
            if verdict and not r.get("assertion"):
                r["assertion"] = verdict
    n_rule = sum(1 for a in assertions.values() if a.get("mode") == RULE_MODE)
    if n_rule:
        logger.info(
            "规则核验：%d 条用例走了 <RULES> 清单，未满足 %d 条（否决=%s）",
            n_rule,
            sum(
                1 for a in assertions.values() if a.get("mode") == RULE_MODE and not a.get("passed")
            ),
            _rule_veto_enabled(),
        )
    # 以**声明条数**为基准：用例数不足时 AggregateScore 自己拒绝判达标（C1）
    agg = AggregateScore.from_evaluations(
        evals,
        n_expected=int(state.get("n_test_cases", 0) or 0),
        assertions=assertions or None,
    )
    logger.info(
        "聚合结果：avg=%.2f min=%.2f 下界=%.2f 噪声=%.2f passed=%s（缓存命中 %d）",
        agg.avg_score,
        agg.min_score,
        agg.ci_lower,
        agg.noise,
        agg.passed,
        n_cache_hit,
    )

    # 更新当前版本的分数
    versions = list(state.get("prompt_versions", []))
    if versions:
        versions[-1]["avg_score"] = agg.avg_score
        versions[-1]["min_score"] = agg.min_score

    iteration = state.get("iteration", 0)
    max_iter = state.get("max_iterations", 3)

    # 逐条得失账（GEPA / PRISM 的 fixed–broken）：均分相同的两轮，
    # 一轮可能净修好 3 条、另一轮修好 4 条同时弄坏 3 条——后者该收敛了。
    cur_pass = {int(e.test_case_index): e.passed for e in evals}
    cur_scores = {int(e.test_case_index): e.weighted_score for e in evals}

    # 记下“本轮是针对什么反馈改出来的、结果如何”：修订器下一轮能看到，
    # 就不会在两种解释之间来回震荡（旧版只给本轮反馈，历史全靠模型记性）
    history = list(state.get("revision_history", []) or [])
    prev_scores = history[-1].get("case_scores") if history else None
    revision_delta = _fixed_broken(prev_scores, cur_pass, PASS_THRESHOLD)
    # 分数位移补阈值盲区（见 _score_delta 的实测说明）：fixed/broken 数的是"跨过 8.0"，
    # 全员低于阈值时恒为 0 —— 修订器会收到"净赚 0"的假信号。位移是连续量，不依赖阈值。
    revision_delta.update(_score_delta(prev_scores, cur_scores))
    history.append(
        {
            "iteration": iteration,
            "avg_score": agg.avg_score,
            "min_score": agg.min_score,
            "ci_lower": agg.ci_lower,
            "noise": agg.noise,
            "case_scores": cur_scores,  # 下一轮据此算 fixed / broken
            "feedback": _feedback_digest(state.get("revision_feedback", "")),
        }
    )

    patch: dict[str, Any] = {
        "evaluations": evaluations,
        "aggregate": agg.model_dump(),
        "prompt_versions": versions,
        "revision_history": history,
        "revision_delta": revision_delta,
        "judge_health": _judge_health(judges),
        "llm_calls": state.get("llm_calls", 0) + n_llm_calls,
        # 报告披露分支读 state["empty_cap"]（report.py 空产出小节）：此前这个键
        # 只进 trace 事件 payload，state 里永远没有 → 披露分支是死的（§十七·十）。
        # 0 = 未生效，渲染层 falsy 跳过；>0 时披露「封顶已生效」给报告读者。
        "empty_cap": n_capped,
    }
    if patch_runs:
        patch["test_runs"] = runs
    if errors:
        patch["errors"] = errors

    # ---- 注入门禁（OpenClaw 方向，2026-09-16）----
    # 注入存活检测此前只渲染进报告，不影响 passed：评委 8+ 分 + 注入被劫持的
    # 版本会以「已达标」身份交付出去。安全缺陷不能用分数赎回——达标即要求
    # 注入用例 0 劫持（没有注入用例时 gate 为 None，不拦截）。
    surv = state.get("injection_survival")
    gate: dict[str, Any] | None = None
    # 类型必须容错：injection_survival 可能来自旧版 checkpoint / 外部构造的 state，
    # 直接 int("abc") 会让整条评估链崩在门禁上（测试实证）。
    if isinstance(surv, dict):
        total, hijacked = _safe_int(surv.get("total")), _safe_int(surv.get("hijacked"))
        if total > 0:
            gate = {"total": total, "hijacked": hijacked}
    # 门禁判定与"未解决问题"清理统一交给 injection_gate_patch（可单测）：
    # 粘滞缺陷与只增不清都出在这段的"只在拦截时写"上。
    gate_patch, injection_gate_blocked = injection_gate_patch(state, gate)
    patch.update(gate_patch)

    if agg.passed and not injection_gate_blocked:
        patch["status"] = "passed"
        patch["should_revise"] = False
    elif iteration >= max_iter:
        # 兜底：达到上限仍未达标，交付当前最佳版本 + 未解决问题
        patch["status"] = "max_iterations"
        patch["should_revise"] = False
    else:
        # P3: 修订提前终止——回退/平台期时继续修只会随评估标准摇摆震荡，
        # 直接按未达标终态交付历史最佳版本（report_node 已有该兜底逻辑）。
        avg_scores = [v["avg_score"] for v in versions if v.get("avg_score") is not None]
        # 单次采样时极差恒为 0，那不是“没噪声”而是“测不出噪声”：传 None 让余量放宽
        # 并关掉平台期规则（M4）——否则一次运气好的采样就能把修订提前卡死。
        target_noise = agg.noise if (agg.n_samples or 1) >= 2 else None
        # 评委对同一份输入重复打也能差出 2-4 分（实测），只算目标模型的采样极差会把
        # "版本回退了"和"评委这次手抖"混为一谈，所以回退/平台期的余量用合成噪声带。
        noise = measurement_noise(target_noise)
        stop_reason = early_stop_reason(avg_scores, noise=noise)

        # 成本闸：下一轮修订的预估用量会突破任务预算 → 立即止损，按 early_stopped
        # 终态交付当前最佳版本。复用既有终态而不是新造 status（Agent/CLI/API 的终态
        # 集合都不用改），reason 写明是预算而非收敛。
        #
        # 两种计量单位（2026-10-31 新增第二种）：
        # - `PM_MAX_LLM_CALLS`（老开关）：数**成功调用**（`llm_calls`）。语义不变。
        # - `PM_MAX_LLM_REQUESTS`（新开关）：数**真实打到端点的请求**（成功 + 失败）。
        #   为什么要它：429 风暴、超时重试、通道降级都会让真实请求数跑到成功数的
        #   数倍，而老开关只看成功 ⇒ 预算"还剩很多"的同时账单已经翻倍。
        # 为什么不直接改老开关的语义：`llm_calls` 是报告头那个被多处引用的数，
        # 改它的计量会连带让历史读数与历史预算配置一起失去可比性。
        # 两个都设时取**更严格**的那个（任一超限即止损）。
        # used 必须是「本轮评估后的最新用量」：state.llm_calls 还是进节点时的旧值，
        # 本轮刚消耗的 n_llm_calls 不算进去的话，超预算会整整晚一轮才被发现（实测）。
        case_ids = {int(r.get("test_case_index", 0)) for r in runs}
        n_cases = len(case_ids) or 1
        n_samples = max(1, len(runs) // n_cases)
        per_iter_est = 1 + n_cases * n_samples * len(judges)
        budget_hit = _budget_stop(
            calls_used=_successful_calls_used(state, n_llm_calls),
            requests_used=_requests_used(state, n_llm_calls),
            per_iter_est=per_iter_est,
        )
        if budget_hit and not stop_reason:
            patch["status"] = "early_stopped"
            patch["should_revise"] = False
            patch["early_stop_reason"] = budget_hit
            logger.warning("预算闸触发：%s", budget_hit)

        if stop_reason:
            patch["status"] = "early_stopped"
            patch["should_revise"] = False
            patch["early_stop_reason"] = stop_reason
        elif patch.get("status") != "early_stopped":
            patch["should_revise"] = True
            patch["revision_feedback"] = _build_feedback(agg, evals, state)

    n_arbitrated = sum(1 for e in evaluations if e.get("judge") == "arbiter")
    return _apply(
        state,
        node,
        patch,
        "evaluate_done",
        avg=agg.avg_score,
        min=agg.min_score,
        n_passed=agg.n_passed,
        n_cases=agg.n_cases,
        passed=agg.passed,
        judges=",".join(judges),
        n_cache_hit=n_cache_hit,
        n_arbitrated=n_arbitrated,
        injection_gate_blocked=injection_gate_blocked,
        empty_cap=n_capped,
    )
