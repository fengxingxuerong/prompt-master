"""pre-commit 适配器：把多个提示词文件逐个交给 `check`，返回最严重的那档退出码。

为什么需要这一层：pre-commit 一次会把**所有命中的文件名**追加到 entry 后面，
而 `check --prompt-file` 只收一个文件；直接在 hook 里写 `check --prompt-file`
会在第二个文件上退 2。这里不复制判据，只做"多文件 → 单文件命令"的循环，
判据、文案、退出码仍全部来自 `pm.cli.check`。
"""

from __future__ import annotations

import sys
from collections.abc import Sequence

from pm.cli.check import check_command


def main(argv: Sequence[str] | None = None) -> int:
    files = list(sys.argv[1:] if argv is None else argv)
    if not files:
        return 0
    worst = 0
    for file in files:
        try:
            rc = check_command(["--prompt-file", file])
        except SystemExit as exc:  # argparse / 读文件失败：rc 2，不把 pre-commit 带崩
            rc = int(exc.code or 2)
        worst = max(worst, rc)
    return worst


if __name__ == "__main__":  # pragma: no cover - 入口自测
    raise SystemExit(main())
