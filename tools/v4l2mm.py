#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""最小 V4L2 用户态辅助：ioctl 编号与结构体偏移取自 <linux/videodev2.h> 实测。
与自研 ISP 用的是同一套代码，供 tools/lb-probe.py 读 loopback 设备。
"""

import fcntl
import mmap
import os
import struct

# ---------------------------------------------------------------------------
# V4L2 —— 编号与偏移取自 <linux/videodev2.h> 实测：
#   sizeof(v4l2_format)=208 且 pix 分支起始偏移 8；sizeof(v4l2_buffer)=88；
#   sizeof(v4l2_requestbuffers)=20。
# ---------------------------------------------------------------------------
V4L2_BUF_TYPE_VIDEO_CAPTURE = 1
V4L2_BUF_TYPE_VIDEO_OUTPUT = 2
V4L2_MEMORY_MMAP = 1
V4L2_PIX_FMT_BA10 = struct.unpack("<I", b"BA10")[0]   # SGRBG10：10bit 装在 16bit 小端
V4L2_PIX_FMT_YUYV = struct.unpack("<I", b"YUYV")[0]

VIDIOC_S_FMT = 0xC0D05605
VIDIOC_REQBUFS = 0xC0145608
VIDIOC_QUERYBUF = 0xC0585609
VIDIOC_QBUF = 0xC058560F
VIDIOC_DQBUF = 0xC0585611
VIDIOC_STREAMON = 0x40045612
VIDIOC_STREAMOFF = 0x40045613
VIDIOC_S_CTRL = 0xC008561C

FMT_SIZE = 208
BUF_SIZE = 88
PIX_W, PIX_H, PIX_CC, PIX_FIELD = 8, 12, 16, 20
PIX_BPL = 24
BUF_INDEX, BUF_BYTESUSED, BUF_MEMORY, BUF_M, BUF_LENGTH = 0, 8, 60, 64, 72

V4L2_CID_EXPOSURE = 0x00980911
V4L2_CID_VBLANK = 0x009E0901
V4L2_CID_ANALOGUE_GAIN = 0x009E0903


def set_fmt(fd, buftype, w, h, fourcc):
    b = bytearray(FMT_SIZE)
    struct.pack_into("<I", b, 0, buftype)
    struct.pack_into("<III", b, PIX_W, w, h, fourcc)
    struct.pack_into("<I", b, PIX_FIELD, 1)            # V4L2_FIELD_ANY
    fcntl.ioctl(fd, VIDIOC_S_FMT, b, True)
    got = struct.unpack_from("<III", b, PIX_W)
    if got != (w, h, fourcc):
        raise RuntimeError("S_FMT 未生效：请求 %dx%d/%s，实际 %dx%d/%s"
                           % (w, h, hex(fourcc), got[0], got[1], hex(got[2])))
    return struct.unpack_from("<II", b, PIX_BPL)


def reqbufs(fd, buftype, count):
    b = bytearray(20)
    struct.pack_into("<III", b, 0, count, buftype, V4L2_MEMORY_MMAP)
    fcntl.ioctl(fd, VIDIOC_REQBUFS, b, True)
    return struct.unpack_from("<I", b, 0)[0]


def querybuf(fd, buftype, index):
    b = bytearray(BUF_SIZE)
    struct.pack_into("<IIII", b, BUF_INDEX, index, buftype, 0, 0)
    struct.pack_into("<I", b, BUF_MEMORY, V4L2_MEMORY_MMAP)
    fcntl.ioctl(fd, VIDIOC_QUERYBUF, b, True)
    return struct.unpack_from("<I", b, BUF_M)[0], struct.unpack_from("<I", b, BUF_LENGTH)[0]


def qbuf(fd, buftype, index, bytesused=0):
    b = bytearray(BUF_SIZE)
    struct.pack_into("<IIII", b, BUF_INDEX, index, buftype, bytesused, 0)
    struct.pack_into("<I", b, BUF_MEMORY, V4L2_MEMORY_MMAP)
    fcntl.ioctl(fd, VIDIOC_QBUF, b, True)


def dqbuf(fd, buftype):
    b = bytearray(BUF_SIZE)
    struct.pack_into("<IIII", b, BUF_INDEX, 0, buftype, 0, 0)
    struct.pack_into("<I", b, BUF_MEMORY, V4L2_MEMORY_MMAP)
    fcntl.ioctl(fd, VIDIOC_DQBUF, b, True)
    return struct.unpack_from("<I", b, BUF_INDEX)[0]


def stream(fd, buftype, on=True):
    fcntl.ioctl(fd, VIDIOC_STREAMON if on else VIDIOC_STREAMOFF,
                struct.pack("<I", buftype), True)


class Fd:
    """V4L2 要求 O_RDWR 才能 mmap。"""

    def __init__(self, path):
        self._fd = os.open(path, os.O_RDWR)

    def fileno(self):
        return self._fd

    def close(self):
        os.close(self._fd)
