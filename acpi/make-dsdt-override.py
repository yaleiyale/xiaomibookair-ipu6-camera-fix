#!/usr/bin/env python3
"""从原始 BIOS DSDT 生成摄像头使能覆盖表。

原理（drivers/acpi/tables.c: acpi_table_initrd_override()）：内核只会用 initrd
里的表**替换**同 signature + 同 oem_id(6B@10) + 同 oem_table_id(8B@16) 且
oem_revision 严格更大的表。匹配失败时不会报错，只是退化为 acpi_install_physical_
table() 多装一张——ACPICA 不会把第二张 DSDT 载入命名空间，_STA 仍旧来自 BIOS 表。
日志区别：走替换路径打印 "Table Upgrade: override [...]"，退化路径打印
"Table Upgrade: install [...]"。

ACPI 头布局（所有 revision 相同）：
   0-3   Signature     4-7   Length      8   Revision   9   Checksum
  10-15  OEMID (6)    16-23  OEM Table ID(8) 24-27      OEM Revision
  28-31  Creator ID   32-35  Creator Revision

改动内容：三处 `_STA` 里的 `If ((SCSS == One))` 换成等长恒真谓词
`Equal(0x0001, 0x01)`（93 53 43 53 53 01 -> 93 0b 01 00 0a 01），使 CAM0
(INT3471) / CAM1 (INT3474) / PMIC (INT3472) 无条件返回 0x0F。
长度保持不变，其余字段按规则修正：校验和写入偏移 9，OEM Revision +1。
"""

import os
import sys

BIOS_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dsdt.dat")
OUT = "/etc/acpi/dsdt-override/dsdt.aml"

# If ((SCSS == One))  ->  If ((0x0001 == 0x01))，两者都是 6 字节
OLD = b"\x93SCSS\x01"
NEW = bytes.fromhex("930b01000a01")

OFF_CHECKSUM = 9
OFF_OEMID = 10
OFF_OEM_TABLE_ID = 16
OFF_OEM_REVISION = 24


def main() -> int:
    d = bytearray(open(BIOS_SRC, "rb").read())

    assert d[:4] == b"DSDT", d[:4]
    assert int.from_bytes(d[4:8], "little") == len(d), "长度字段与实际大小不符"
    assert sum(d) % 256 == 0, "原始表校验和本身就不合法"

    # 定位三处 SCSS 门控，且必须紧跟在 IfOp(a0) + PkgLength(0a) 之后
    sites = []
    i = 0
    while True:
        j = d.find(OLD, i)
        if j < 0:
            break
        sites.append(j)
        i = j + 1
    if len(sites) != 3:
        raise SystemExit("FATAL: 期望 3 处 SCSS 门控，实际 %d 处 %s"
                         % (len(sites), [hex(x) for x in sites]))
    for j in sites:
        if d[j - 2:j] != b"\xa0\x0a":
            raise SystemExit("FATAL: 0x%X 处前面不是 IfOp(SCSS==One)" % j)

    for j in sites:
        d[j:j + len(OLD)] = NEW

    # OEM Revision 必须严格大于 BIOS 值，否则 override 条件不成立
    rev = int.from_bytes(d[OFF_OEM_REVISION:OFF_OEM_REVISION + 4], "little")
    d[OFF_OEM_REVISION:OFF_OEM_REVISION + 4] = (rev + 1).to_bytes(4, "little")

    # 校验和：整表字节和模 256 必须为 0
    d[OFF_CHECKSUM] = 0
    d[OFF_CHECKSUM] = (256 - (sum(d) % 256)) % 256
    if sum(d) % 256:
        raise SystemExit("FATAL: 校验和无法归零")

    # 逐项确认 override 的匹配条件
    bios = open(BIOS_SRC, "rb").read()
    assert d[:4] == bios[:4]
    assert bytes(d[OFF_OEMID:OFF_OEMID + 6]) == bios[OFF_OEMID:OFF_OEMID + 6], "OEMID 被改动了"
    assert bytes(d[OFF_OEM_TABLE_ID:OFF_OEM_TABLE_ID + 8]) == \
        bios[OFF_OEM_TABLE_ID:OFF_OEM_TABLE_ID + 8], "OEM Table ID 被改动了"
    assert len(d) == len(bios), "长度变了"
    assert int.from_bytes(d[OFF_OEM_REVISION:OFF_OEM_REVISION + 4], "little") > \
        int.from_bytes(bios[OFF_OEM_REVISION:OFF_OEM_REVISION + 4], "little")

    diff = [k for k in range(len(bios)) if bios[k] != d[k]]
    out = bytes(d)
    with open(OUT, "wb") as f:
        f.write(out)

    print("写入 %s" % OUT)
    print("  OEMID=%r  OEM Table ID=%r  OEM Rev %d -> %d"
          % (bytes(d[OFF_OEMID:OFF_OEMID + 6]),
             bytes(d[OFF_OEM_TABLE_ID:OFF_OEM_TABLE_ID + 8]),
             rev, rev + 1))
    print("  Checksum@9=%02X  全表和%%256=%d  恒真谓词 %d 处  残留原始判据 %d 处"
          % (d[OFF_CHECKSUM], sum(out) % 256, out.count(NEW), out.count(OLD)))
    print("  与 BIOS 表差异字节 %d 个: %s" % (len(diff), [hex(x) for x in diff]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
