#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""虚拟摄像头读端探针：从 loopback 节点抓若干帧，统计帧率、亮度分布与平坦区噪声。

只用于验证链路（喂流进程写入 → /dev/videoN 读出），不参与最终数据通路。
读端刻意复用守护进程那套 V4L2 mmap ioctl：`v4l2-ctl --stream-mmap` 在 loopback 上
缓冲区计数不对，`gst-launch v4l2src` 会挑 memory:DMABuf 而 loopback 不支持，
两者都会给出假故障。

用法：lb-probe.py [设备] [宽] [高] [帧数] [输出png]
"""

import mmap
import os
import sys
import time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import v4l2mm as hw  # noqa: E402

dev = sys.argv[1] if len(sys.argv) > 1 else "/dev/video0"
width = int(sys.argv[2]) if len(sys.argv) > 2 else 1280
height = int(sys.argv[3]) if len(sys.argv) > 3 else 720
count = int(sys.argv[4]) if len(sys.argv) > 4 else 60
png = sys.argv[5] if len(sys.argv) > 5 else "/tmp/lb-probe.png"

fd = hw.Fd(dev)
hw.set_fmt(fd.fileno(), hw.V4L2_BUF_TYPE_VIDEO_CAPTURE, width, height,
           hw.V4L2_PIX_FMT_YUYV)
nbuf = hw.reqbufs(fd.fileno(), hw.V4L2_BUF_TYPE_VIDEO_CAPTURE, 4)
maps = []
for i in range(nbuf):
    off, length = hw.querybuf(fd.fileno(), hw.V4L2_BUF_TYPE_VIDEO_CAPTURE, i)
    maps.append(mmap.mmap(fd.fileno(), length, mmap.MAP_SHARED,
                          mmap.PROT_READ | mmap.PROT_WRITE, offset=off))
    hw.qbuf(fd.fileno(), hw.V4L2_BUF_TYPE_VIDEO_CAPTURE, i)
hw.stream(fd.fileno(), hw.V4L2_BUF_TYPE_VIDEO_CAPTURE)


def yuyv_to_rgb(buf):
    """YUYV（BT.601 limited range）-> RGB。"""
    q = np.frombuffer(buf, np.uint8).reshape(height, width // 2, 4).astype(np.float32)
    y = np.empty((height, width), np.float32)
    y[:, 0::2] = q[:, :, 0]
    y[:, 1::2] = q[:, :, 2]
    u = np.repeat(q[:, :, 1], 2, axis=1) - 128.0
    v = np.repeat(q[:, :, 3], 2, axis=1) - 128.0
    c = y - 16.0
    rgb = np.stack([c + 1.402 * v,
                    c - 0.344136 * u - 0.714136 * v,
                    c + 1.772 * u], axis=-1) * (255.0 / 219.0)
    return np.clip(rgb, 0, 255).astype(np.uint8)


def report(rgb, tag=""):
    means = rgb.reshape(-1, 3).mean(axis=0)
    lum = rgb.reshape(-1, 3).mean(axis=1)
    qs = (0.5, 1, 2, 5, 10, 25, 50, 75, 95, 99)
    vals = np.percentile(lum, qs)
    print("%sR %.1f G %.1f B %.1f，亮度均值 %.1f，标准差 %.1f，最暗 %.0f 最亮 %.0f"
          % (tag, means[0], means[1], means[2], rgb.mean(), rgb.std(),
             rgb.min(), rgb.max()))
    print("  分位 " + "  ".join("p%s=%.0f" % (q, v) for q, v in zip(qs, vals)))
    print("  暗部占比 <16: %.1f%%  <32: %.1f%%   高光 >240: %.1f%%  =255: %.1f%%"
          % ((lum < 16).mean() * 100, (lum < 32).mean() * 100,
             (lum > 240).mean() * 100, (lum >= 254.5).mean() * 100))


try:
    import cv2
except ImportError:
    cv2 = None

last = None
t0 = time.monotonic()
try:
    for k in range(count):
        idx = hw.dqbuf(fd.fileno(), hw.V4L2_BUF_TYPE_VIDEO_CAPTURE)
        last = maps[idx][:width * height * 2]
        hw.qbuf(fd.fileno(), hw.V4L2_BUF_TYPE_VIDEO_CAPTURE, idx)
        if count > 200 and (k + 1) % (count // 4) == 0:
            span = time.monotonic() - t0
            report(yuyv_to_rgb(last), "第 %d 帧（%.1f fps）\n" % (k + 1, (k + 1) / span))
    span = time.monotonic() - t0
    print("读到 %d 帧，%.1f fps（%.0f ms/帧）" % (count, count / span, 1000.0 * span / count))
    rgb = yuyv_to_rgb(last)
    report(rgb)
    if cv2 is not None:
        gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY).astype(np.float32)
        patch = gray[20:220, 20:220]                      # 左上角平坦区（墙/天花板）
        hp = (patch - cv2.blur(patch, (5, 5)))[
            np.abs(cv2.Sobel(patch, cv2.CV_32F, 1, 0, ksize=3)) < 6]
        print("  平坦区噪声 sigma %.2f（高通 %.2f，样本 %d）"
              % (hp.std(), np.abs(hp).mean(), hp.size))
        cv2.imwrite(png, rgb[:, :, ::-1])
        print("已保存一帧：%s" % png)
finally:
    hw.stream(fd.fileno(), hw.V4L2_BUF_TYPE_VIDEO_CAPTURE, on=False)
    for m in maps:
        m.close()
    fd.close()
