"""构建 ReentrancyAudit 只读审计工具的 onedir exe（默认 64 位）。

要求：
  - Python 与 LV_TRANS_LABVIEW_BITNESS 目标匹配（默认 64，可显式设 32）；
  - 需已安装 PyInstaller 与 openpyxl；本脚本不会自动安装依赖；
  - 产物在 output/reentrancy_audit_build/dist/ReentrancyAudit/（git 忽略）。

用法：
    .venv\\Scripts\\python.exe -B scripts/build_reentrancy_audit_exe.py
"""

from __future__ import annotations

import shutil
import sys
import time
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE_ROOT))

from lv_trans.bridge.labview_bitness import (  # noqa: E402
    current_python_bitness,
    requested_labview_bitness,
)

ENTRY_SCRIPT = PACKAGE_ROOT / "scripts" / "run_reentrancy_audit.py"
BUILD_ROOT = PACKAGE_ROOT / "output" / "reentrancy_audit_build"
APP_NAME = "ReentrancyAudit"

README_TEMPLATE = """LabVIEW VI 可重入审计工具（只读）{name}
================================================

版本生成时间 : {timestamp}
Python       : {python_version} ({bits} 位)
PyInstaller  : {pyinstaller_version}
openpyxl     : {openpyxl_version}

使用前提
--------
- 目标机需安装与 exe 位数一致的 LabVIEW 开发环境（本包 {bits} 位 LabVIEW 2020）；
- 自动化默认目标为 64 位；32 位包运行前须显式设置 LV_TRANS_LABVIEW_BITNESS=32；
- 不需要 Excel；不需要 VIRobotics/VIPM 工具包；不需要任何激活。

运行方式
--------
双击 ReentrancyAudit.exe 打开主窗口：
  - "选择文件夹…" 或 "选择 VI 文件…" 指定目标；
  - 可改报告输出目录（默认为 exe 所在目录，报告生成在其下的 audit_时间戳 子文件夹）；
  - 点"开始扫描"，完成后可一键"打开 Excel"/"打开报告目录"。

也可命令行（无控制台回显，结果看报告目录与退出码）：

    ReentrancyAudit.exe <目录或单个 .vi> [-o 输出目录] [--max-vis N] [--no-probe-external]

退出码：0=完成；1=PARTIAL/失败；2=参数错误。
依赖 VI 默认扫描（只读探测安装目录下的可达依赖）：
  - 自装工具包（vi.lib\addons、user.lib——如 StarSim）参与正常判定，可进候选表；
  - NI 核心库（vi.lib 本体、instr.lib 等 NI 自带库）同样探测——其可重入模式
    作为上下游判定触发源（如可重入的 A x Vector.vi 会触发其调用者进入候选），
    但自身永不进候选表（NI 库不可自行修改）；未设预分配且上游有可重入 VI 的
    核心库 VI 在 manual_review 表标注 EXTERNAL_LIB_REENTRANT_CONTEXT 供参考。
加 --no-probe-external 或取消勾选“探测安装目录依赖”可加速——此时安装目录
依赖不探测，被可重入 VI 调用者在 manual_review 表中标注
EXTERNAL_LIB_REENTRANT_CONTEXT，不会静默消失。
目标本身位于安装目录内（如 vi.lib\addons 下的工具包目录）可直接审计：
其中的 VI 就是审计入口，照常探测；该开关只影响目标范围外的依赖。

只读承诺
--------
本工具不运行/中止/保存目标 VI，不写 VI 属性，不写注册表，
不结束或重启 LabVIEW 进程。

报告
----
输出为 Excel(reentrancy_audit.xlsx) + JSON(reentrancy_audit.json)，
默认为 exe 所在目录（自动生成 audit_时间戳_短标识 子文件夹，无需指定名称；
若 exe 所在目录不可写，请在界面或 -o 指定其他输出目录）。
needs_preallocated 表是“未设为预分配副本、且上下游（传递调用链）存在可重入 VI”
的候选——“必须修改为可重入”列给出上下文判定（是 / 待评估：链上有未确认模式节点）；
上下游均无可重入 VI 的项已自动筛除（清单见 JSON filtered_no_reentrant_context），
判定基于静态调用图，不保证修改后无功能影响。
IsReentrant / ReentrancyType 等原始值见 all_vis 表与 JSON。
"""


def _fail(message: str) -> None:
    print(f"[build] 失败: {message}", file=sys.stderr)
    raise SystemExit(1)


def _preserve_dist_reports(app_dir: Path) -> None:
    """重建会整体替换 dist 应用目录（--noconfirm），先把里面的历史报告搬走。

    exe 默认把报告生成在自己旁边；不搬走的话每次重建都会连带删除用户报告
    （2026-09-21 已实际发生：重建吞掉了 audit_20260921_172217_*）。
    """

    if not app_dir.is_dir():
        return
    report_dirs = [p for p in app_dir.glob("audit_*") if p.is_dir()]
    if not report_dirs:
        return
    backup_root = BUILD_ROOT / "preserved_reports" / time.strftime("%Y%m%d_%H%M%S")
    backup_root.mkdir(parents=True, exist_ok=True)
    for report_dir in report_dirs:
        shutil.move(str(report_dir), str(backup_root / report_dir.name))
    print(f"[build] 已保留 {len(report_dirs)} 个历史报告目录: {backup_root}")


def main() -> None:
    try:
        target_bits = requested_labview_bitness()
    except ValueError as exc:
        _fail(str(exc))
    bits = current_python_bitness()
    if bits != target_bits:
        _fail(
            f"必须用 {target_bits} 位 Python 构建（当前 {bits} 位）。自动化目标由 "
            "LV_TRANS_LABVIEW_BITNESS 指定（默认 64）；exe 与 LabVIEW 位数必须一致。"
        )
    if not ENTRY_SCRIPT.is_file():
        _fail(f"入口脚本不存在: {ENTRY_SCRIPT}")

    try:
        import PyInstaller
    except ImportError:
        _fail(f'缺少 PyInstaller："{sys.executable}" -B -m pip install pyinstaller')
    try:
        import openpyxl
    except ImportError:
        _fail(f'缺少 openpyxl："{sys.executable}" -B -m pip install "openpyxl>=3.1,<4"')

    import PyInstaller.__main__

    build_dir = BUILD_ROOT / "build"
    dist_dir = BUILD_ROOT / "dist"
    spec_dir = BUILD_ROOT / "spec"
    for directory in (build_dir, dist_dir, spec_dir):
        directory.mkdir(parents=True, exist_ok=True)

    _preserve_dist_reports(dist_dir / APP_NAME)

    argv = [
        str(ENTRY_SCRIPT),
        "--name", APP_NAME,
        "--noconfirm",
        "--clean",
        # 纯窗口应用：双击不闪控制台，误关控制台也不会杀掉扫描。
        "--noconsole",
        # 入口脚本在 scripts/ 下，lv_trans 包在其上级；静态分析不执行
        # 脚本里的 sys.path.insert，必须显式给出搜索路径。
        "--paths", str(PACKAGE_ROOT),
        "--workpath", str(build_dir),
        "--specpath", str(spec_dir),
        "--distpath", str(dist_dir),
        "--hidden-import", "pythoncom",
        "--hidden-import", "pywintypes",
        "--hidden-import", "win32com.client.dynamic",
    ]
    print(f"[build] PyInstaller {PyInstaller.__version__} -> {dist_dir / APP_NAME}")
    PyInstaller.__main__.run(argv)

    readme = dist_dir / APP_NAME / "README.txt"
    readme.write_text(
        README_TEMPLATE.format(
            name="",
            timestamp=time.strftime("%Y-%m-%d %H:%M:%S"),
            python_version=sys.version.split()[0],
            bits=bits,
            pyinstaller_version=PyInstaller.__version__,
            openpyxl_version=openpyxl.__version__,
        ),
        encoding="utf-8",
    )
    print(f"[build] 完成: {dist_dir / APP_NAME}")
    print(f"[build] README: {readme}")


if __name__ == "__main__":
    main()
