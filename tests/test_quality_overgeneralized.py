"""全量复述过载：示例保真不能升级成「每条结论复述所有实体」。"""

from __future__ import annotations

from pm.quality import check_prompt_quality, overgeneralized_restatement

BAD = """[角色] 资深销售数据分析师
[任务] 分析销售数据
[约束]
1. 所有结论必须复述输入中出现的具体数值、日期、字段名等实体，禁止凭空推断。
2. 缺失字段标注「数据缺失」。
"""

BAD_ALL = """[角色] 资深销售数据分析师
[任务] 分析销售数据
[约束]
1. 每条结论都要复述所有实体，不得遗漏。
"""

GOOD_ONE = """[角色] 资深销售数据分析师
[任务] 分析销售数据
[约束]
1. 每个结论至少引用一个关键数值或字段作为依据。
2. 示例输出复述至少一个关键实体/数值。
"""


def test_overgeneralized_restatement_is_detected():
    assert overgeneralized_restatement(BAD)
    report = check_prompt_quality(BAD)
    assert any(i.code == "overgeneralized_restatement" for i in report.issues)


def test_all_entities_form_is_detected():
    assert overgeneralized_restatement(BAD_ALL)


def test_single_key_fact_is_not_flagged():
    assert overgeneralized_restatement(GOOD_ONE) is None
    report = check_prompt_quality(GOOD_ONE)
    assert not any(i.code == "overgeneralized_restatement" for i in report.issues)


def test_quoted_negative_example_is_not_flagged():
    """系统提示里写「不要这样写：『每条结论必须复述所有实体』」不算违规。"""
    prompt = "不要写成「每条结论必须复述所有实体」；示例输出复述一个关键实体即可。"
    assert overgeneralized_restatement(prompt) is None
