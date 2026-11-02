"""``get_serial_number`` 机器码拼接逻辑的离线替身（仅解析，不采集）。

真实 DLL 依次调用 ``wmic`` 与注册表读取硬件标识，过滤占位值，把
``-``、``/``、``\\``、``.`` 归一为 ``_`` 后用 ``_`` 连接。本模块只复现
**过滤与拼接**这一段，输入由调用方提供；不执行 ``wmic``、不读注册表，
也不内置任何真实标识。

证据来源：``ailic_yiku.dll`` 的 ``get_serial_number`` 反汇编（本仓库分析批次）。
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Dict, Iterable, List, Mapping, Sequence, Tuple

# 采集顺序与 DLL 中的调用顺序一致。
SOURCE_ORDER: Tuple[str, ...] = (
    "baseboard_serial",
    "bios_serial",
    "diskdrive_serial",
    "csproduct_uuid",
    "windows_product_id",
    "sqm_machine_id",
)

PLACEHOLDERS: Tuple[str, ...] = (
    "defaultstring",
    "default string",
    "standard",
    "ffffffff-ffff-ffff-ffff-ffffffffffff",
    "notapplicable",
)

_SEPARATORS = ("-", "/", "\\", ".")


@dataclass(frozen=True)
class SourceValue:
    source: str
    raw: str
    accepted: bool
    reason: str = ""


def normalize(raw: str) -> str:
    text = raw.strip()
    for separator in _SEPARATORS:
        text = text.replace(separator, "_")
    return text


def is_placeholder(raw: str) -> bool:
    return raw.strip().lower() in PLACEHOLDERS


def parse_output(source: str, output: str) -> SourceValue:
    """取最后一行非空、非表头、非占位值作为该来源的标识。"""
    for line in reversed([row.strip() for row in output.splitlines() if row.strip()]):
        lowered = line.lower()
        if lowered.startswith(("serialnumber", "uuid", "productid", "machineid")):
            continue
        if is_placeholder(line):
            return SourceValue(source, line, False, "placeholder")
        return SourceValue(source, line, True)
    return SourceValue(source, "", False, "empty")


def assemble(values: Iterable[SourceValue]) -> str:
    """按给定顺序拼接已接受的值。"""
    parts = [normalize(value.raw) for value in values if value.accepted]
    return "_".join(part for part in parts if part)


def assemble_from_outputs(outputs: Mapping[str, str]) -> Tuple[str, List[SourceValue]]:
    """按 ``SOURCE_ORDER`` 解析；缺失来源按空处理。"""
    rows: List[SourceValue] = []
    for source in SOURCE_ORDER:
        if source in outputs:
            rows.append(parse_output(source, outputs[source]))
        else:
            rows.append(SourceValue(source, "", False, "not_collected"))
    return assemble(rows), rows


# 合成样本：只用于说明过滤规则，不是任何机器的真实标识。
DEMO_OUTPUTS: Dict[str, str] = {
    "baseboard_serial": "SerialNumber\nDefault string\n",
    "bios_serial": "SerialNumber\nStandard\n",
    "diskdrive_serial": "SerialNumber\nDEMO_DISK_0001\n",
    "csproduct_uuid": "UUID\n00000000-0000-0000-0000-000000000000\n",
    "windows_product_id": "ProductId\n00000-00000-00000-DEMO1\n",
    "sqm_machine_id": "MachineId\nFFFFFFFF-FFFF-FFFF-FFFF-FFFFFFFFFFFF\n",
}


def _main(argv: Sequence[str]) -> int:
    if "--demo" not in argv:
        print("usage: python mock_computer_id.py --demo", file=sys.stderr)
        return 2
    serial, rows = assemble_from_outputs(DEMO_OUTPUTS)
    for row in rows:
        print(
            "{}: accepted={} reason={} raw={!r}".format(
                row.source, row.accepted, row.reason or "-", row.raw
            )
        )
    print("synthetic serial: {}".format(serial))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
