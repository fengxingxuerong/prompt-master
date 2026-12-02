"""pre-commit 适配器：多文件入口不能复制判据，也不能在第二个文件上退 2。"""

from __future__ import annotations

import tomllib
from pathlib import Path

from pm.cli.precommit import main

ROOT = Path(__file__).resolve().parents[1]

CLEAN = (
    "[角色] 你是资深销售数据分析师。\n"
    "[任务] 依据用户提供的销售数据，输出趋势结论、异常点与下一步建议。\n"
    "[输出格式] Markdown 表格：区域｜销售额｜同比，随后给出 3 条结论。\n"
    "[边界处理] 输入完全为空时标注「数据缺失」；仅部分字段缺失时已有数据照常输出。"
)
DEFECT = (
    "你是销售数据助手。\n[约束]\n"
    + "\n".join(f"{i}. 第 {i} 条约束。" for i in range(1, 10))
    + "\n输入异常时停止处理，不输出任何结论。"
)


def test_precommit_entry_point_is_declared() -> None:
    """装包后 hook 要能找到 `prompt-master-precommit`，不能只活在仓内脚本里。"""
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert "prompt-master-precommit" in pyproject["project"]["scripts"]
    hooks = (ROOT / ".pre-commit-hooks.yaml").read_text(encoding="utf-8")
    assert "id: prompt-master-check" in hooks
    assert "entry: prompt-master-precommit" in hooks
    assert "language: python" in hooks


def test_precommit_returns_worst_exit_code(tmp_path, capsys) -> None:
    clean = tmp_path / "clean.md"
    clean.write_text(CLEAN, encoding="utf-8")
    defect = tmp_path / "defect.md"
    defect.write_text(DEFECT, encoding="utf-8")

    assert main([str(clean)]) == 0
    assert main([str(defect)]) == 1
    # 多个文件按最严重的那档返回：干净 + 命中 = 1，命中 + 读不到 = 2。
    assert main([str(clean), str(defect)]) == 1
    assert main([str(defect), str(tmp_path / "missing.md")]) == 2
    assert "命中" in capsys.readouterr().out


def test_precommit_without_files_is_a_noop() -> None:
    assert main([]) == 0
