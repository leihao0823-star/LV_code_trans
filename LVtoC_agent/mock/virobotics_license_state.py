"""VIRobotics 许可状态机的**隔离测试替身**。

用途：在不接触已安装产品、不伪造许可的前提下，为项目自身的许可状态消费者
（界面状态分支、错误文案、降级路径）提供可控输入。

边界（必须保持）：
- 只读写调用方指定的 JSON 状态文件（默认在已被忽略的 ``output/`` 下）。
- **不**读取或写入 ``HKCU\\Software\\vi_obo_a``。
- **不**生成永久许可令牌，**不**模拟激活服务器。
- 产物不能用于解锁 VI2Python / GenAI 等产品功能。

证据来源：``ailic_yiku.dll`` 的状态查询分支与 ``get_license_state.vi`` 的
状态文案（本仓库分析批次）。状态枚举只描述**可观察到的状态**，不声称
与 DLL 内部数值一一对应。
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

DEFAULT_STORE = Path("output") / "mock" / "virobotics_license_state.json"


class LicenseState(str, Enum):
    """与 ``get_license_state.vi`` 可观察文案对应的状态。"""

    NONE = "No license"
    INVALID = "Invalid License"
    PERMANENT_LOCAL = "Permanently local version"
    PERMANENT_NETWORK = "Permanently network version"
    EVALUATION = "evaluation"

    @classmethod
    def parse(cls, value: object) -> "LicenseState":
        raw = str(value or "").strip()
        for state in cls:
            if state.value == raw:
                return state
        raise ValueError("unknown license state: {!r}".format(raw))


@dataclass
class LicenseRecord:
    product: str
    state: LicenseState = LicenseState.NONE
    days_left: Optional[int] = None
    note: str = ""

    def status_text(self) -> str:
        """按 VI 中的文案形态返回一行状态。"""
        if self.state is LicenseState.EVALUATION and self.days_left is not None:
            return "{} days left.".format(int(self.days_left))
        return self.state.value


class LicenseStateStore:
    """JSON 文件状态存储；每次操作都显式绑定路径。"""

    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path is not None else DEFAULT_STORE

    def load(self) -> Dict[str, Any]:
        if not self.path.is_file():
            return {"schema": 1, "products": {}}
        with self.path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict) or not isinstance(data.get("products"), dict):
            raise ValueError("invalid license state store: {}".format(self.path))
        return data

    def save(self, data: Dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=1, sort_keys=True)
            handle.write("\n")

    def get(self, product: str) -> LicenseRecord:
        raw = self.load()["products"].get(product) or {}
        return LicenseRecord(
            product=product,
            state=LicenseState.parse(raw.get("state", LicenseState.NONE.value)),
            days_left=raw.get("days_left"),
            note=str(raw.get("note") or ""),
        )

    def set(self, record: LicenseRecord) -> None:
        data = self.load()
        data["products"][record.product] = {
            "state": record.state.value,
            "days_left": record.days_left,
            "note": record.note,
        }
        self.save(data)

    def clear(self, product: str) -> bool:
        data = self.load()
        existed = product in data["products"]
        data["products"].pop(product, None)
        self.save(data)
        return existed

    def describe(self, product: str) -> Dict[str, Any]:
        record = self.get(product)
        row = asdict(record)
        row["state"] = record.state.value
        row["status_text"] = record.status_text()
        row["store"] = str(self.path)
        row["affects_installed_product"] = False
        return row


def _main(argv: Sequence[str]) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Isolated license-state fixture store.")
    parser.add_argument("--store", type=Path, default=None, help="state JSON path")
    parser.add_argument("--show", metavar="PRODUCT", default=None)
    parser.add_argument("--set", dest="set_product", metavar="PRODUCT", default=None)
    parser.add_argument("--state", default=LicenseState.NONE.value)
    parser.add_argument("--days", type=int, default=None)
    parser.add_argument("--note", default="")
    parser.add_argument("--clear", metavar="PRODUCT", default=None)
    args = parser.parse_args(list(argv))

    store = LicenseStateStore(args.store)
    if args.show:
        print(json.dumps(store.describe(args.show), ensure_ascii=False, indent=1))
        return 0
    if args.set_product:
        record = LicenseRecord(
            product=args.set_product,
            state=LicenseState.parse(args.state),
            days_left=args.days,
            note=args.note,
        )
        store.set(record)
        print("{} -> {}".format(args.set_product, record.status_text()))
        return 0
    if args.clear:
        print("cleared={}".format(store.clear(args.clear)))
        return 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    import sys

    raise SystemExit(_main(sys.argv[1:]))


__all__ = [
    "DEFAULT_STORE",
    "LicenseRecord",
    "LicenseState",
    "LicenseStateStore",
]
