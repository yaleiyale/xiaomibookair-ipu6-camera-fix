#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""启动期明暗探针：一边从 loopback 读端逐帧取亮度，一边读传感器子设备的
exposure / analogue_gain / vblank，用来判断刚接管相机时的明暗跳变是
AE 在爬（曝光/增益连续变化）还是 ISP 侧的台阶（CCM/gamma 一次性生效）。

用法：lum-ctrl-probe.py [loopback 设备] [传感器 subdev] [帧数] [标签]
"""
import fcntl
import hashlib
import mmap
import os
import struct
import sys
import time

import numpy as np

sys.path.insert(0, "/home/carl/projects/xiaomibookair-ipu6-camera-fix/tools")
import v4l2mm as hw  # noqa: E402

VIDIOC_G_CTRL = 0xC008561B
CID_EXPOSURE = 0x00980911
CID_VBLANK = 0x009E0901
CID_ANALOGUE_GAIN = 0x009E0903

dev = sys.argv[1] if len(sys.argv) > 1 else "/dev/video0"
subdev = sys.argv[2] if len(sys.argv) > 2 else "/dev/v4l-subdev4"
count = int(sys.argv[3]) if len(sys.argv) > 3 else 150
tag = sys.argv[4] if len(sys.argv) > 4 else ""
W, H = 1280, 720


def g_ctrl(fd, cid):
    b = bytearray(8)
    struct.pack_into("<I", b, 0, cid)
    try:
        fcntl.ioctl(fd, VIDIOC_G_CTRL, b, True)
    except OSError:
        return None
    return struct.unpack_from("<i", b, 4)[0]


sfd = os.open(subdev, os.O_RDWR)
fd = hw.Fd(dev)
hw.set_fmt(fd.fileno(), hw.V4L2_BUF_TYPE_VIDEO_CAPTURE, W, H, hw.V4L2_PIX_FMT_YUYV)
nbuf = hw.reqbufs(fd.fileno(), hw.V4L2_BUF_TYPE_VIDEO_CAPTURE, 4)
maps = []
for i in range(nbuf):
    off, length = hw.querybuf(fd.fileno(), hw.V4L2_BUF_TYPE_VIDEO_CAPTURE, i)
    maps.append(mmap.mmap(fd.fileno(), length, mmap.PROT_READ | mmap.PROT_WRITE,
                          offset=off))
    hw.qbuf(fd.fileno(), hw.V4L2_BUF_TYPE_VIDEO_CAPTURE, i)

t0 = time.monotonic()
hw.stream(fd.fileno(), hw.V4L2_BUF_TYPE_VIDEO_CAPTURE)
rows = []
try:
    for k in range(count):
        idx = hw.dqbuf(fd.fileno(), hw.V4L2_BUF_TYPE_VIDEO_CAPTURE)
        t = time.monotonic() - t0
        raw = bytes(maps[idx][:W * H * 2])
        y = np.frombuffer(raw, np.uint8).reshape(H, W // 2, 4)[:, :, 0].astype(np.float32)
        rows.append((k, t, y.mean(),
                     g_ctrl(sfd, CID_EXPOSURE), g_ctrl(sfd, CID_ANALOGUE_GAIN),
                     g_ctrl(sfd, CID_VBLANK), hashlib.md5(raw).hexdigest()[:8]))
        hw.qbuf(fd.fileno(), hw.V4L2_BUF_TYPE_VIDEO_CAPTURE, idx)
finally:
    hw.stream(fd.fileno(), hw.V4L2_BUF_TYPE_VIDEO_CAPTURE, on=False)
    for m in maps:
        m.close()
    fd.close()
    os.close(sfd)

means = np.array([r[2] for r in rows])
stale = 0
for i in range(1, len(rows)):
    if rows[i][6] == rows[i - 1][6]:
        stale += 1
    else:
        break

print("%s：共 %d 帧 / %.2fs，首帧 %.2fs 到达，开头连续重复 %d 帧（陈旧缓冲）"
      % (tag, len(rows), rows[-1][1], rows[0][1], stale))
print("  亮度 首帧 %.1f -> 末段 %.1f；曝光 %s；增益 %s"
      % (means[0], means[-max(1, len(means) // 3):].mean(),
         " ".join(str(r[3]) for r in rows[::max(1, len(rows) // 12)]),
         " ".join(str(r[4]) for r in rows[::max(1, len(rows) // 12)])))
print("  帧   t(s)   间隔   亮度    曝光   增益  vblank   hash     Δ亮度")
prev_t = 0.0
prev = None
for k, t, m, exp, gain, vb, h in rows:
    d = "" if prev is None else "%+.1f" % (m - prev)
    flag = "  <<<" if prev is not None and abs(m - prev) >= 6 else ""
    print("%4d %5.2f %6.2f %6.1f %6s %6s %6s  %s %6s%s"
          % (k, t, t - prev_t, m, exp, gain, vb, h, d, flag))
    prev_t, prev = t, m
