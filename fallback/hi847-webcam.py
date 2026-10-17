#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hi847 软件 ISP 摄像头守护进程。

本机 SK hynix Hi847（ACPI HYV0847）经 IPU6 ISYS 只能拿到未经处理的 raw Bayer
（Intel 闭源 PSYS 固件对 pg 命令零响应，见诊断报告第九节），所以这里自己做
黑电平、自动曝光、自动白平衡、去马赛克、色调曲线、锐化、时域降噪和缩放，
再写入 v4l2loopback 虚拟摄像头，供浏览器/会议软件使用。

用法（需要 root）：
    python3 hi847-webcam.py --capture /dev/video9 --output /dev/video32 \
        --size 1632x1224 --out-size 1280x720 --demosaic ea

采集节点号会在模块重载后漂移（实测冷启动 video8、重载后 video9），
必须用 tools/cap-node.sh 按实体名反查，不要写死。
"""

import argparse
import fcntl
import mmap
import os
import select
import struct
import sys
import time

import cv2
import numpy as np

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


# ---------------------------------------------------------------------------
# 软件 ISP
# ---------------------------------------------------------------------------
class SoftwareIsp:
    """暗底扣除 -> 模拟/软件增益 + 白平衡 -> 去马赛克 -> 色调曲线 -> 缩放
       -> 时域降噪 -> 未锐化掩模 -> YUYV（色度增益）。"""

    # 目标亮度按“色调曲线之后”的 8bit 均值定义（统计取自 bgr[::8,::8]）。
    # 0.58 大约对应肉眼觉得“室内正常曝光”的电平；改小画面会发暗。
    TARGET_LUMA = 0.58
    AGAIN_MAX_VALUE = 240              # 实测 增益 = 1 + value/60，即最高 5x
    MAX_TOTAL_GAIN = 400.0
    CONTRAST = 1.06
    SATURATION = 1.22                  # raw 直出不加饱和会很“灰”
    SHARP = 0.5                        # 未锐化掩模强度
    TEMPORAL = 0.5                     # 时域平滑系数：静止画面降噪主力，代价是运动拖影
    DEMOSAIC = {"bilinear": cv2.COLOR_BayerGB2BGR,        # 最快，细节一般
                "ea": cv2.COLOR_BayerGB2BGR_EA,           # 边缘感知，质量/速度均衡
                "vng": cv2.COLOR_BayerGB2BGR_VNG}         # 最细，但明显更耗时

    def __init__(self, out_w, out_h, rotate=0, demosaic="ea", subdev_fd=None,
                 temporal=None, sharp=None, saturation=None, target_luma=None,
                 center_crop=True):
        self.center_crop = center_crop
        if temporal is not None:
            self.TEMPORAL = temporal
        if sharp is not None:
            self.SHARP = sharp
        if saturation is not None:
            self.SATURATION = saturation
        if target_luma is not None:
            self.TARGET_LUMA = target_luma
        self.out_w, self.out_h = out_w, out_h
        self.rotate = rotate
        self.demosaic = self.DEMOSAIC[demosaic]
        self.subdev_fd = subdev_fd
        self.total_gain = 4.0
        self.again_value = 0.0
        self.soft_gain = 4.0
        self.r_gain = 1.0
        self.b_gain = 1.0
        self.floor = np.array([59.0, 59.0, 59.0], dtype=np.float32)
        self._lut = None
        self._prev = None

    # ---- 按输出比例居中裁切（传感器 4:3，输出 16:9 时必须裁而不是拉）------
    def _crop_to_aspect(self, img):
        if not self.center_crop:
            return img
        h, w = img.shape[:2]
        target = self.out_w / self.out_h
        if abs(w / h - target) < 1e-3:
            return img
        if w / h > target:                       # 太宽：裁左右
            nw = int(round(h * target)) & ~1
            x0 = (w - nw) // 2
            return img[:, x0:x0 + nw]
        nh = int(round(w / target)) & ~1         # 太高：裁上下
        y0 = (h - nh) // 2
        return img[y0:y0 + nh, :]

    # ---- 色调曲线表：12bit 线性 -> 8bit -----------------------------------
    def _tone_lut(self):
        if self._lut is not None:
            return self._lut
        idx = np.arange(4096, dtype=np.float32)
        x = np.clip(idx / 1023.0, 0.0, 1.0)
        aces = (x * (2.51 * x + 0.03)) / (x * (2.43 * x + 0.59) + 0.14)   # ACES 拟合
        y = np.clip(aces, 0.0, 1.0) ** (1.0 / 2.2) * 255.0
        y = np.clip((y - 128.0) * self.CONTRAST + 128.0, 0.0, 255.0)
        lut = np.zeros(4096, dtype=np.uint8)
        lut[:] = y.astype(np.uint8)
        self._lut = lut
        return lut

    # ---- 主处理 -----------------------------------------------------------
    def process(self, raw16):
        v = (raw16 & 0x3FF).astype(np.float32)

        # GRBG（OpenCV 的命名是 BayerGB，已用 pick-bayer.py 实测确认）：
        # 偶行 G R G R，奇行 B G B G
        gp = v[0::2, 0::2]
        rp = v[0::2, 1::2]
        bp = v[1::2, 0::2]
        gp2 = v[1::2, 1::2]

        # 暗底跟踪：用 1% 分位数当本底，扣掉后阴影不再蒙灰，也吸收黑电平漂移。
        # 注意必须先在子采样上算——np.percentile 会排序，整幅 1.5M 点要十几毫秒。
        self.floor *= 0.8
        self.floor += 0.2 * np.array((float(np.percentile(rp[::17, ::19], 1)),
                                      float(np.percentile(gp[::17, ::19], 1)),
                                      float(np.percentile(bp[::17, ::19], 1))),
                                     dtype=np.float32)

        # 软件增益 = 总增益 / 当前模拟增益
        self.soft_gain = min(max(self.total_gain / (1.0 + self.again_value / 60.0),
                                 1.0), 80.0)
        g = self.soft_gain

        # 白平衡必须在**线性域**统计：色调曲线之后通道比值被伽马压扁，
        # 灰世界只会欠校正（实测会出现明显偏绿）。
        step = (slice(None, None, 17), slice(None, None, 19))
        lr = max(float(rp[step].mean()) - self.floor[0], 1.0)
        lg = max(float(gp[step].mean()) + float(gp2[step].mean()) - self.floor[1] * 2.0, 2.0) * 0.5
        lb = max(float(bp[step].mean()) - self.floor[2], 1.0)
        self.r_gain = 0.85 * self.r_gain + 0.15 * min(max(lg / lr, 0.6), 3.2)
        self.b_gain = 0.85 * self.b_gain + 0.15 * min(max(lg / lb, 0.6), 3.2)

        # 白平衡与增益作用在 mosaic 上（按相位），保留 12bit 余量给去马赛克
        out = np.empty_like(v)
        for dst, src, sub, gain in ((out[0::2, 1::2], rp, 0, self.r_gain),
                                    (out[0::2, 0::2], gp, 1, 1.0),
                                    (out[1::2, 0::2], bp, 2, self.b_gain),
                                    (out[1::2, 1::2], gp2, 1, 1.0)):
            np.multiply(src - self.floor[sub], g * gain, out=dst, casting="unsafe")
        np.clip(out, 0.0, 4095.0, out=out)

        # 色调曲线作用在 mosaic 上（单通道、去马赛克之前），既省时间也更接近
        # 真实 ISP 的顺序：线性域 -> 曲线 -> 8bit -> 去马赛克。
        mosaic8 = self._tone_lut()[out.astype(np.uint16)]
        bgr = cv2.cvtColor(mosaic8, self.demosaic)

        # 自动曝光统计用色调曲线之后的画面（更接近人眼感受）；
        # 白平衡已经在上面的线性域算过了。
        small = cv2.resize(bgr[::8, ::8], (96, 72), interpolation=cv2.INTER_AREA).astype(np.float32)
        mb, mg, mr = (float(c.mean()) for c in cv2.split(small))
        luma = (mr + mg + mb) / 765.0
        want = min(max(self.TARGET_LUMA / max(luma, 1e-4), 0.3), 3.5)
        self.total_gain = min(max(self.total_gain * (want ** 0.4), 1.0), self.MAX_TOTAL_GAIN)
        need_again = min(max((self.total_gain - 1.0) * 60.0, 0.0), float(self.AGAIN_MAX_VALUE))
        if abs(need_again - self.again_value) > 3.0:
            self.set_sensor_gain(need_again)

        bgr = (cv2.rotate(bgr, cv2.ROTATE_180) if self.rotate == 180 else cv2.flip(bgr, 1))
        img = cv2.resize(self._crop_to_aspect(bgr), (self.out_w, self.out_h),
                         interpolation=cv2.INTER_AREA)

        # 时域平滑：输出 = (1-T)*当前 + T*上一帧输出，噪声按 sqrt(1-T) 收敛
        if self.TEMPORAL > 0:
            if self._prev is not None and self._prev.shape == img.shape:
                cv2.addWeighted(img, 1.0 - self.TEMPORAL, self._prev, self.TEMPORAL, 0, dst=img)
            self._prev = img.copy()

        # 未锐化掩模：去马赛克 + 缩放之后画面偏软，补回细节
        if self.SHARP > 0:
            blur = cv2.GaussianBlur(img, (0, 0), 1.2)
            cv2.addWeighted(img, 1.0 + self.SHARP, blur, -self.SHARP, 0, dst=img)

        yuv = cv2.cvtColor(img, cv2.COLOR_BGR2YUV_YUYV)
        if self.SATURATION != 1.0:
            c = yuv[..., 1::2].astype(np.float32)
            yuv[..., 1::2] = np.clip((c - 128.0) * self.SATURATION + 128.0,
                                     0, 255).astype(np.uint8)
        return yuv.tobytes(), dict(total=round(self.total_gain, 1),
                                   again=round(self.again_value, 0),
                                   soft=round(self.soft_gain, 1),
                                   rg=round(self.r_gain, 2), bg=round(self.b_gain, 2),
                                   luma=round(luma, 3),
                                   floor=[round(float(x), 1) for x in self.floor])

    def set_sensor_gain(self, value):
        if self.subdev_fd is None:
            return False
        try:
            fcntl.ioctl(self.subdev_fd, VIDIOC_S_CTRL,
                        struct.pack("<ii", V4L2_CID_ANALOGUE_GAIN, int(value)), True)
            self.again_value = float(value)
            return True
        except OSError:
            self.subdev_fd = None            # 控制不了就退回纯软件增益
            return False


# ---------------------------------------------------------------------------
# 设备与主循环
# ---------------------------------------------------------------------------
def open_capture(path, w, h, nbuf=4):
    fd = Fd(path)
    set_fmt(fd.fileno(), V4L2_BUF_TYPE_VIDEO_CAPTURE, w, h, V4L2_PIX_FMT_BA10)
    n = reqbufs(fd.fileno(), V4L2_BUF_TYPE_VIDEO_CAPTURE, nbuf)
    maps = []
    for i in range(n):
        off, length = querybuf(fd.fileno(), V4L2_BUF_TYPE_VIDEO_CAPTURE, i)
        maps.append(mmap.mmap(fd.fileno(), length, mmap.MAP_SHARED,
                              mmap.PROT_READ | mmap.PROT_WRITE, offset=off))
        qbuf(fd.fileno(), V4L2_BUF_TYPE_VIDEO_CAPTURE, i)
    stream(fd.fileno(), V4L2_BUF_TYPE_VIDEO_CAPTURE)
    return fd, maps


def open_output(path, w, h, nbuf=4):
    fd = Fd(path)
    set_fmt(fd.fileno(), V4L2_BUF_TYPE_VIDEO_OUTPUT, w, h, V4L2_PIX_FMT_YUYV)
    n = reqbufs(fd.fileno(), V4L2_BUF_TYPE_VIDEO_OUTPUT, nbuf)
    maps = []
    for i in range(n):
        off, length = querybuf(fd.fileno(), V4L2_BUF_TYPE_VIDEO_OUTPUT, i)
        maps.append(mmap.mmap(fd.fileno(), length, mmap.MAP_SHARED,
                              mmap.PROT_READ | mmap.PROT_WRITE, offset=off))
    stream(fd.fileno(), V4L2_BUF_TYPE_VIDEO_OUTPUT)
    return fd, maps


def consumer_present(path, self_pid):
    """有没有别的进程打开了这个视频节点（用来决定要不要让传感器保持上电）。

    隐私 LED 是内核 int3472 驱动跟着传感器电源状态走的：传感器一上电就点亮。
    所以守护进程不能无间断出流，否则灯会常亮。
    """
    try:
        st = os.stat(path)
    except OSError:
        return False
    key = (st.st_dev, st.st_ino)
    me = os.getpid()
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or int(pid) == self_pid or int(pid) == me:
            continue
        fd_dir = "/proc/%s/fd" % pid
        try:
            entries = os.listdir(fd_dir)
        except OSError:
            continue
        for e in entries:
            try:
                st2 = os.stat(os.path.join(fd_dir, e))
            except OSError:
                continue
            if (st2.st_dev, st2.st_ino) == key:
                return True
    return False


def setup_sensor(subdev, exposure_lines, vblank):
    """曝光取 10ms 整数倍避开 50Hz 频闪；放慢到 30fps 换取 3 倍进光量。"""
    try:
        fd = os.open(subdev, os.O_RDWR)
    except OSError as exc:
        print("打不开 %s（%s），只用软件增益" % (subdev, exc), flush=True)
        return None
    for cid, val in ((V4L2_CID_VBLANK, vblank), (V4L2_CID_EXPOSURE, exposure_lines),
                     (V4L2_CID_ANALOGUE_GAIN, 0)):
        try:
            fcntl.ioctl(fd, VIDIOC_S_CTRL, struct.pack("<ii", cid, int(val)), True)
        except OSError as exc:
            print("设置控制 %08x=%d 失败：%s" % (cid, val, exc), flush=True)
    return fd


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--capture", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--size", default="1632x1224", help="raw 采集尺寸 WxH")
    ap.add_argument("--out-size", default="1280x720", help="虚拟摄像头输出尺寸")
    ap.add_argument("--fps", type=float, default=30.0)
    ap.add_argument("--rotate", type=int, default=0, choices=[0, 180],
                    help="0=只做自拍镜像；180=整帧再转 180 度")
    ap.add_argument("--demosaic", default="ea", choices=list(SoftwareIsp.DEMOSAIC))
    ap.add_argument("--subdev", default="/dev/v4l-subdev4")
    ap.add_argument("--exposure-lines", type=int, default=2610,
                    help="曝光行数，1 行约 11.5us；2610 行 = 30ms（10ms 整数倍）")
    ap.add_argument("--vblank", type=int, default=1673,
                    help="垂直消隐；binning 模式下 1224+1673=2897 行 -> 30fps")
    ap.add_argument("--stats-every", type=float, default=5.0)
    ap.add_argument("--temporal", type=float, default=None, help="时域平滑 0~0.8，越大越干净但越拖影")
    ap.add_argument("--sharp", type=float, default=None, help="未锐化强度 0~1.5")
    ap.add_argument("--saturation", type=float, default=None, help="色度增益，默认 1.22")
    ap.add_argument("--target-luma", type=float, default=None, help="自动曝光目标亮度 0~1，默认 0.58")
    ap.add_argument("--idle-after", type=float, default=3.0,
                    help="没有应用接入多少秒后释放传感器（隐私 LED 随之下灭）")
    ap.add_argument("--no-crop", action="store_true",
                    help="不裁切，直接拉伸到输出比例（默认会按输出比例居中裁切）")
    args = ap.parse_args()

    cw, ch = (int(x) for x in args.size.lower().split("x"))
    ow, oh = (int(x) for x in args.out_size.lower().split("x"))
    if oh % 2 or ow % 2:
        sys.exit("输出宽高必须是偶数（YUYV 两像素一组）")

    subdev = setup_sensor(args.subdev, args.exposure_lines, args.vblank)
    ofd, omaps = open_output(args.output, ow, oh)
    print("输出就绪：%s %dx%d YUYV，去马赛克=%s，曝光 %d 行 / vblank %d；"
          "空闲 %gs 后释放传感器"
          % (args.output, ow, oh, args.demosaic, args.exposure_lines, args.vblank,
             args.idle_after), flush=True)

    isp = SoftwareIsp(ow, oh, args.rotate, args.demosaic, subdev,
                    temporal=args.temporal, sharp=args.sharp,
                    saturation=args.saturation, target_luma=args.target_luma,
                    center_crop=not args.no_crop)
    frame_bytes = ow * oh * 2
    period = 1.0 / args.fps
    next_t = time.monotonic()
    last_stats = time.monotonic()
    last_check = 0.0
    idle_since = None
    frames = 0
    cap = None                                    # (Fd, [mmap]) 或 None

    def cap_open():
        fd, maps = open_capture(args.capture, cw, ch)
        return fd, maps

    def cap_close(fd, maps):
        try:
            stream(fd.fileno(), V4L2_BUF_TYPE_VIDEO_CAPTURE, on=False)
        except OSError:
            pass
        for m in maps:
            m.close()
        fd.close()

    try:
        while True:
            now = time.monotonic()
            if cap is None:
                # 空闲：不占传感器，内核会让它 runtime suspend，隐私 LED 自然熄灭
                if now - last_check > 0.5:
                    last_check = now
                    if consumer_present(args.output, os.getpid()):
                        cap = cap_open()
                        print("有应用接入，启动采集", flush=True)
                        frames, next_t = 0, now
                else:
                    time.sleep(0.2)
                if cap is None:
                    continue

            r, _, _ = select.select([cap[0].fileno()], [], [], 0.5)
            now = time.monotonic()
            # 每秒查一次消费者：应用退出后传感器要能被释放，LED 才会熄灭
            if now - last_check > 1.0:
                last_check = now
                if consumer_present(args.output, os.getpid()):
                    idle_since = None
                elif idle_since is None:
                    idle_since = now
                elif now - idle_since > args.idle_after:
                    cap_close(*cap)
                    cap = None
                    idle_since = None
                    print("没有应用在用，释放传感器（LED 熄灭）", flush=True)
                    continue
            if not r:
                continue

            idx = dqbuf(cap[0].fileno(), V4L2_BUF_TYPE_VIDEO_CAPTURE)
            raw = np.frombuffer(cap[1][idx][: cw * ch * 2],
                                dtype=np.uint16).reshape(ch, cw)
            yuv, stats = isp.process(raw)
            qbuf(cap[0].fileno(), V4L2_BUF_TYPE_VIDEO_CAPTURE, idx)

            oidx = dqbuf(ofd.fileno(), V4L2_BUF_TYPE_VIDEO_OUTPUT)
            omaps[oidx][:frame_bytes] = yuv
            qbuf(ofd.fileno(), V4L2_BUF_TYPE_VIDEO_OUTPUT, oidx, frame_bytes)

            frames += 1
            now = time.monotonic()
            if now - last_stats > args.stats_every:
                span = now - last_stats
                print("帧 %d，%.1f fps，总增益 %.1fx（模拟 %.0f/软件 %.1fx），"
                      "R %.2f B %.2f，亮度 %.3f，暗底 %s"
                      % (frames, frames / span, stats["total"], stats["again"],
                         stats["soft"], stats["rg"], stats["bg"], stats["luma"],
                         stats["floor"]), flush=True)
                last_stats = now
                frames = 0

            next_t += period
            delay = next_t - now
            if delay > 0:
                time.sleep(delay)
            else:
                next_t = now
    except KeyboardInterrupt:
        pass
    finally:
        if cap is not None:
            cap_close(*cap)
        try:
            stream(ofd.fileno(), V4L2_BUF_TYPE_VIDEO_OUTPUT, on=False)
        except OSError:
            pass
        for m in omaps:
            m.close()
        ofd.close()
        if subdev is not None:
            os.close(subdev)


if __name__ == "__main__":
    main()
