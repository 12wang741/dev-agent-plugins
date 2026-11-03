"""把仓库根目录 skills/ 复制到包内 src/dev_agent_plugins/skills/（打包后 install-skills 用）。

用法：python scripts/sync_skills.py [--check]
--check 只比较，不一致时退出码 1（CI 用）。
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "skills"
TARGET = ROOT / "src" / "dev_agent_plugins" / "skills"


def files(base: Path) -> dict[str, bytes]:
    return {str(path.relative_to(base)): path.read_bytes() for path in sorted(base.rglob("*.md"))} if base.is_dir() else {}


def main() -> int:
    if "--check" in sys.argv:
        if files(SOURCE) != files(TARGET):
            print("包内 skills 与根目录 skills 不一致，请运行 python scripts/sync_skills.py", file=sys.stderr)
            return 1
        return 0
    if TARGET.exists():
        shutil.rmtree(TARGET)
    shutil.copytree(SOURCE, TARGET)
    print(f"已同步 {len(files(TARGET))} 个文件到 {TARGET}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
