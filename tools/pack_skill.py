#!/usr/bin/env python3
"""把 agent 上手包打成 zip。

    python tools/pack_skill.py                  # 出到仓库上一级
    python tools/pack_skill.py -o D:/tmp/x.zip

包源在 skill/ 下，产物不进仓库（.gitignore 已排除 *.zip）。
"""

from __future__ import annotations

import argparse
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "skill" / "comfyui-mcp-bridge-agent"
DEFAULT_OUT = ROOT.parent / "comfyui-mcp-bridge-agent-skill.zip"

SKIP_DIRS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".git"}
SKIP_FILES = {".DS_Store", "Thumbs.db"}


def iter_files(base: Path):
    for path in sorted(base.rglob("*")):
        if path.is_dir():
            continue
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if path.name in SKIP_FILES:
            continue
        yield path


def main() -> int:
    ap = argparse.ArgumentParser(description="打包 agent skill")
    ap.add_argument("-o", "--out", type=Path, default=DEFAULT_OUT, help="输出 zip 路径")
    args = ap.parse_args()

    if not SRC.is_dir():
        print(f"找不到 {SRC}", file=sys.stderr)
        return 1

    entries = list(iter_files(SRC))
    if not entries:
        print(f"{SRC} 里没有文件", file=sys.stderr)
        return 1

    # zip 根直接是 comfyui-mcp-bridge-agent/，解压出来就能拷进 skills 目录
    def arcname(path: Path) -> str:
        return (Path(SRC.name) / path.relative_to(SRC)).as_posix()

    args.out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(args.out, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in entries:
            zf.write(path, arcname(path))

    size = args.out.stat().st_size
    print(f"打包完成：{args.out}")
    print(f"{len(entries)} 个文件 / {size / 1024:.1f} KB")
    for path in entries:
        print(f"  {arcname(path)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
