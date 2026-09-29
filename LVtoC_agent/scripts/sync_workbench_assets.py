"""把 web/dist-spa 的 Vite 预构建产物同步进发行包（设计 §10.3）。

web/.gitignore 忽略构建产物，所以 wheel/sdist 携带的是 lv_trans/workbench/
webassets/ 下的拷贝：每次前端构建后运行本脚本刷新。已删除的产物会被清掉，
避免陈旧文件继续被打包。

用法（应用根 LVtoC_agent/ 下）：
    py -3.10-32 scripts/sync_workbench_assets.py
    py -3.10-32 scripts/sync_workbench_assets.py --check

--check 只读比较相对文件集合与字节，不创建目标或清理空目录。
退出码：0 同步成功或校验一致；1 校验有差异；2 缺少构建 index.html。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1]
DIST_SPA = APP_ROOT / "web" / "dist-spa"
PACKAGE_ASSETS = APP_ROOT / "lv_trans" / "workbench" / "webassets"

EXIT_OK = 0
EXIT_DIFFERENT = 1
EXIT_MISSING_BUILD = 2
DIAGNOSTIC_LIMIT = 10
DIAGNOSTIC_PATH_LIMIT = 200


def _relative_files(root: Path) -> set:
    return {item.relative_to(root) for item in root.rglob("*") if item.is_file()}


def _compare(source: Path, target: Path) -> tuple:
    wanted = _relative_files(source)
    existing = _relative_files(target)
    changed = {
        relative for relative in wanted & existing
        if (source / relative).read_bytes() != (target / relative).read_bytes()
    }
    return wanted, wanted - existing, existing - wanted, changed


def _report_differences(label: str, paths: set) -> None:
    if not paths:
        return
    print("{label}：{count} 个文件".format(label=label, count=len(paths)), file=sys.stderr)
    for relative in sorted(paths)[:DIAGNOSTIC_LIMIT]:
        text = relative.as_posix()
        if len(text) > DIAGNOSTIC_PATH_LIMIT:
            text = text[:DIAGNOSTIC_PATH_LIMIT] + "..."
        print("  " + text, file=sys.stderr)
    if len(paths) > DIAGNOSTIC_LIMIT:
        print("  ... 另有 {} 项未列出".format(len(paths) - DIAGNOSTIC_LIMIT), file=sys.stderr)


def sync(
    source: Path = DIST_SPA,
    target: Path = PACKAGE_ASSETS,
    *,
    check: bool = False,
) -> int:
    if not (source / "index.html").is_file():
        print(
            "缺少前端构建产物：{source} 下没有 index.html。\n"
            "请先执行：npm --prefix web run build".format(source=source),
            file=sys.stderr,
        )
        return EXIT_MISSING_BUILD

    wanted, missing, extra, changed = _compare(source, target)
    if check:
        if missing or extra or changed:
            _report_differences("目标缺失", missing)
            _report_differences("目标额外", extra)
            _report_differences("内容不同", changed)
            return EXIT_DIFFERENT
        print("校验一致：{} 个文件。".format(len(wanted)))
        return EXIT_OK

    target.mkdir(parents=True, exist_ok=True)
    # 构建产物内容寻址（assets/*.js 带 hash）：内容不同才落盘拷贝。
    for relative in sorted(missing | changed):
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes((source / relative).read_bytes())

    for relative in sorted(extra):
        (target / relative).unlink()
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
            copied=len(wanted), target=target, pruned=len(extra)
        )
    )
    return EXIT_OK


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="只读校验入包资产是否与构建一致")
    args = parser.parse_args()
    return sync(check=args.check)


if __name__ == "__main__":
    sys.exit(main())
