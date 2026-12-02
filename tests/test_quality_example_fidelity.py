"""边界示例保真：示例输入有具体事实，示例输出不能只用「无法判断」盖掉。

真实事故：2026-12-02 run 658ed84f4749 的最终提示词在 [边界示例] 里写
「华东=120万、西南=12万」，示例输出却只有「无法判断时间趋势 / 数据缺失」，
目标模型照抄后 case#0 丢掉了「华东」，事实断言失败。
"""

from __future__ import annotations

from pm.quality import check_prompt_quality, example_fact_drop

BAD = """[角色] 资深销售数据分析师
[任务] 分析销售数据，输出趋势、异常点和缺失字段
[边界示例]
输入仅含单季度区域销售额（如华东=120万、西南=12万），输出：
【趋势结论】无法判断时间趋势（依据字段：销售额，时间范围：数据缺失）
【异常点】无
【数据缺失】历史销售额/时间序列
"""

GOOD = """[角色] 资深销售数据分析师
[任务] 分析销售数据，输出趋势、异常点和缺失字段
[边界示例]
输入仅含单季度区域销售额（如华东=120万、西南=12万），输出：
【趋势结论】华东 120 万、西南 12 万；仅单季度截面，无法判断时间趋势
【异常点】无
【数据缺失】历史销售额/时间序列
"""

EMPTY = """[角色] 资深销售数据分析师
[任务] 分析销售数据，输出趋势、异常点和缺失字段
[边界示例]
输入完全为空（零字符）时，输出：
【趋势结论】无数据
【异常点】无数据
【数据缺失】无数据
"""


def test_example_that_drops_known_facts_is_detected():
    dropped = example_fact_drop(BAD)
    assert dropped
    assert "华东" in dropped[0]

    report = check_prompt_quality(BAD)
    assert any(i.code == "example_fact_drop" for i in report.issues)


def test_example_that_restates_facts_passes():
    assert example_fact_drop(GOOD) == []
    report = check_prompt_quality(GOOD)
    assert not any(i.code == "example_fact_drop" for i in report.issues)


def test_empty_input_example_is_not_flagged():
    assert example_fact_drop(EMPTY) == []


def test_example_with_no_concrete_facts_is_not_flagged():
    prompt = "输入数据不足时，输出：\n【趋势结论】无法判断\n【数据缺失】历史销售额"
    assert example_fact_drop(prompt) == []


def test_time_span_is_not_treated_as_a_dropped_fact():
    """「过去 8 年」是背景，不是必须在输出里复述的实体/数值。"""
    prompt = "输入为过去 8 年销售数据，输出：\n【趋势结论】无法判断时间趋势\n【数据缺失】历史销售额"
    assert example_fact_drop(prompt) == []


def test_rules_that_mention_input_and_output_are_not_an_example():
    """R39 事故：约束里写「至少1条内容」「输入完全为空…输出」不是示例段。"""
    prompt = """[任务] 生成信息简报
[约束]
1. 每个信息源至少1条内容。
2. 输入完全为空（零字符）时，仅输出“今日无数据”。
3. 输入非空但数据不足时，保留骨架，仅对缺失字段标注「数据缺失」。
[输出格式]
## 要闻
"""
    assert example_fact_drop(prompt) == []


def test_example_section_is_required_for_the_check():
    """没有 [示例] 段时，即使正文有输入/输出字样也不参判。"""
    prompt = "输入：华东=120万。输出：无法判断趋势，数据缺失。"
    assert example_fact_drop(prompt) == []
