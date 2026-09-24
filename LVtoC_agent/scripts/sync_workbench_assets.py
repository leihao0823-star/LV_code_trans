"""把 web/dist-spa 的 Vite 预构建产物同步进发行包（设计 §10.3）。

web/.gitignore 忽略构建产物，所以 wheel/sdist 携带的是 lv_trans/workbench/
webassets/ 下的拷贝：每次前端构建后运行本脚本刷新。已删除的产物会被清掉，
避免陈旧文件继续被打包。

用法（应用根 LVtoC_agent/ 下）：
    py -3.10-32 scripts/sync_workbench_assets.py

退出码：0 成功；2 dist-spa 缺失（先 npm --prefix web run build）。
"""

from __future__ import annotations

import sys
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1]
DIST_SPA = APP_ROOT / "web" / "dist-spa"
PACKAGE_ASSETS = APP_ROOT / "lv_trans" / "workbench" / "webassets"

EXIT_OK = 0
EXIT_MISSING_BUILD = 2


def sync(source: Path = DIST_SPA, target: Path = PACKAGE_ASSETS) -> int:
    if not (source / "index.html").is_file():
        print(
            "缺少前端构建产物：{source} 下没有 index.html。\n"
            "请先执行：npm --prefix web run build".format(source=source),
            file=sys.stderr,
        )
        return EXIT_MISSING_BUILD

    target.mkdir(parents=True, exist_ok=True)
    wanted: set = set()
    copied = 0
    for item in sorted(source.rglob("*")):
        if item.is_dir():
            continue
        relative = item.relative_to(source)
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        # 构建产物内容寻址（assets/*.js 带 hash）：内容不同才落盘拷贝。
        if not destination.is_file() or destination.read_bytes() != item.read_bytes():
            destination.write_bytes(item.read_bytes())
        wanted.add(relative)
        copied += 1

    pruned: list = []
    for item in sorted(target.rglob("*")):
        if item.is_file() and item.relative_to(target) not in wanted:
            item.unlink()
            pruned.append(item.relative_to(target))
    for folder in sorted(
        (item for item in target.rglob("*") if item.is_dir()),
        reverse=True,
    ):
        try:
            folder.rmdir()
        except OSError:
            pass  # 非空目录（仍含想要的文件）留着

    print(
        "同步完成：{copied} 个文件 → {target}；清理 {pruned} 个陈旧文件。".format(
            copied=copied, target=target, pruned=len(pruned)
        )
    )
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(sync())
