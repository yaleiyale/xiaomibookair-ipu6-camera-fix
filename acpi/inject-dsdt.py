#!/usr/bin/env python3
"""把补丁后的 DSDT 注入 initrd 的第一段（未压缩微码 cpio）。

内核的 ACPI initrd 覆盖扫描（CONFIG_ACPI_TABLE_UPGRADE）只解析 initrd 中
**第一个** cpio 归档，遇到 TRAILER!!! 就停止。Debian 的 update-initramfs 用
prepend_earlyinitramfs() 把 CPU 微码作为独立的未压缩 cpio 放在最前面，主
initramfs（zstd 压缩）在其后。因此放在主 initramfs 里的
kernel/firmware/acpi/dsdt.aml 内核永远看不到——这就是第一次尝试失败的原因。

本脚本把 dsdt.aml 追加进第一段、插在 TRAILER!!! 之前。第一段原有字节完全不变，
所以微码数据的页对齐要求仍然满足。

每次重新生成 initrd（内核升级、update-initramfs、DKMS 驱动变更）后都必须重跑：
    sudo python3 acpi/inject-dsdt.py /boot/initrd.img-$(uname -r)
"""

import sys
import os

DSDT_SRC = "/etc/acpi/dsdt-override/dsdt.aml"
ACPI_DIR = "kernel/firmware/acpi"
PAD = lambda n: (-n) % 4


def newc(name: bytes, mode: int, size: int, ino: int, mtime: int) -> bytes:
    """一条 newc cpio 头（110 字节）+ 名字 + NUL + 填充到 4 字节边界。

    字段顺序：ino mode uid gid nlink mtime filesize
              devmajor devminor rdevmajor rdevminor namesize check
    取值沿用 iucode_tool 写出的早期归档风格（nlink=0, devmaj=3, devmin=1）。
    """
    fields = [ino, mode, 0, 0, 0, mtime, size, 3, 1, 0, 0, len(name) + 1, 0]
    hdr = b"070701" + b"".join(b"%08X" % f for f in fields)
    assert len(hdr) == 110, len(hdr)
    out = hdr + name + b"\x00"
    return out + b"\x00" * PAD(len(out))


def walk(data: bytes):
    """逐个产出第一段的 (offset, name, size)。"""
    off = 0
    while True:
        if data[off:off + 6] != b"070701":
            raise SystemExit("FATAL: 0x%X 处不是 cpio 记录，initrd 结构异常" % off)
        h = data[off:off + 110]
        size = int(h[6 + 6 * 8:6 + 7 * 8], 16)
        namesize = int(h[6 + 11 * 8:6 + 12 * 8], 16)
        name = data[off + 110:off + 110 + namesize - 1].decode()
        yield off, name, size
        if name == "TRAILER!!!":
            return
        p = off + 110 + namesize
        p += PAD(p)
        off = p + size
        off += PAD(off)


def main() -> int:
    if len(sys.argv) != 2:
        raise SystemExit("用法: %s <initrd 路径>" % sys.argv[0])
    path = sys.argv[1]

    dsdt = open(DSDT_SRC, "rb").read()
    if dsdt[:4] != b"DSDT":
        raise SystemExit("FATAL: %s 签名不是 DSDT" % DSDT_SRC)
    if sum(dsdt) % 256:
        raise SystemExit("FATAL: DSDT 校验和不为 0，拒绝注入")

    data = open(path, "rb").read()

    entries = list(walk(data))
    if any(n.startswith("kernel/firmware") for _, n, _ in entries):
        raise SystemExit("FATAL: 第一段已含 kernel/firmware 条目，"
                         "请先 update-initramfs -u 生成干净的 initrd 再注入")
    trailer_at = entries[-1][0]
    mc = [e for e in entries if e[1].endswith("GenuineIntel.bin")]
    if not mc:
        raise SystemExit("FATAL: 第一段没有微码条目，结构与预期不符")
    mc_off, mc_name, mc_size = mc[0]

    first_ino = int(data[entries[0][0] + 6:entries[0][0] + 14], 16)
    section = (
        newc(b"kernel/firmware", 0o040755, 0, first_ino + 5, 2)
        + newc(b"%s" % ACPI_DIR.encode(), 0o040755, 0, first_ino + 6, 2)
        + newc(("%s/dsdt.aml" % ACPI_DIR).encode(), 0o100644, len(dsdt),
               first_ino + 7, 1)
        + dsdt + b"\x00" * PAD(len(dsdt))
    )
    out = data[:trailer_at] + section + data[trailer_at:]

    if not out.startswith(data[:trailer_at]):
        raise SystemExit("FATAL: 原有数据被改动")
    # 微码必须仍然落在同一个偏移上（iucode_tool 用 .enuineIntel.align 把它对齐到页边界）
    mc_off_after = next(o for o, n, _ in walk(out) if n == mc_name)
    if mc_off_after != mc_off:
        raise SystemExit("FATAL: 微码偏移从 0x%X 变成 0x%X" % (mc_off, mc_off_after))

    # Debian 会把后续主 initramfs 归档补齐到页边界。插入长度不是 4096 的倍数，
    # 这里补零把它推回页边界，让整体布局与原版一致（内核本来会跳过零填充，
    # 但对齐了就不必依赖这个行为）。
    fe = None
    for o, n, s in walk(out):
        if n == "TRAILER!!!":
            p = o + 110 + len(n) + 1
            p += PAD(p)
            fe = p + s
            fe += PAD(fe)
    k = fe
    while k < len(out) and out[k] == 0:
        k += 1
    if k < len(out) and k % 4096:
        fill = 4096 - (k % 4096)
        out = out[:k] + b"\x00" * fill + out[k:]
        print("    补 %d 字节零填充，使后续归档回到页边界" % fill)

    tmp = path + ".new"
    with open(tmp, "wb") as f:
        f.write(out)
    os.replace(tmp, path)
    print("OK  %s" % path)
    print("    第一段条目: %s" % ", ".join(n for _, n, _ in walk(out)))
    print("    微码偏移 0x%X 未变; dsdt.aml %d 字节; 文件 %d -> %d 字节"
          % (mc_off, len(dsdt), len(data), len(out)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
