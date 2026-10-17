#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hi847 喂流守护进程：libcamera softisp（官方栈）→ v4l2loopback。

画面本身完全交给 libcamera：黑电平、AWB、AGC、CCM、gamma、EGL 去马赛克和
缩放都在 libcamera/GStreamer 里做，本脚本不含任何图像处理代码，只做两件事：

  1. 常驻持有 loopback 的写端，让会议软件始终能看到一个 1280x720 YUYV 的摄像头；
  2. 只有当确实有消费者打开该节点时，才把 libcamerasrc 从 READY 拉到 PLAYING。
     隐私 LED 由内核 int3472 跟着传感器电源走，空闲 3 秒后释放相机即可灭灯。

管线上的 gamma/contrast/saturation/scaler-crop 都是 libcamera 的标准控制，
传感器侧的调优数据在 /usr/local/share/libcamera/ipa/softisp/hi847.yaml。

用法：libcamera-webcam.py [--loopback /dev/video0] [--idle-after 3] [--size 1280x720]
"""

import argparse
import fcntl
import mmap
import os
import select
import struct
import subprocess
import sys
import time

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

# 开机时 IPU6 的 CSE 固件认证偶尔失败（dmesg: "CSE authenticate_run failed"
# -> "FW authentication failed (-5)"），驱动 probe 就此永久失败，/dev/media0
# 不存在，libcamera 一个相机也枚举不到。实测重绑一次模块就能成功（认证服务那时
# 已经就绪），所以这里在发现 media0 缺失时主动重试，而不是等用户重启。
IPU6_MODULES = ("intel_ipu6_isys", "intel_ipu6_psys", "intel_ipu6")


def ipu6_reprobe():
    """重新加载 IPU6 驱动，给固件认证第二次机会。"""
    for mod in IPU6_MODULES:
        subprocess.run(["modprobe", "-r", mod], capture_output=True)
    time.sleep(1)
    r = subprocess.run(["modprobe", "intel_ipu6"], capture_output=True, text=True)
    if r.returncode:
        log("modprobe intel_ipu6 失败：%s" % r.stderr.strip())
    time.sleep(3)
    return os.path.exists("/dev/media0")


def media_ready(cooldown=90.0, _state={"last": 0.0}):
    """/dev/media0 在不在；不在就按需重绑驱动（带冷却，避免反复卸装模块）。"""
    if os.path.exists("/dev/media0"):
        return True
    now = time.monotonic()
    if now - _state["last"] < cooldown:
        return False
    _state["last"] = now
    log("/dev/media0 不存在（IPU6 未就绪），尝试重绑驱动")
    ok = ipu6_reprobe()
    log("重绑结果：/dev/media0 %s" % ("已出现" if ok else "仍缺失"))
    return ok

# 1632x1224 是 4:3，输出 16:9 时必须裁而不是拉：scaler-crop 取居中 1632x918。
#
# gamma 用回标准 2.2：softisp 的 gamma 是纯指数（bayer_unpacked.frag:153
# `rgb = pow(rgb, vec3(gamma))`，且 params->gamma = 1/knobs.gamma），之前为了提亮
# 把它拉到 3.4，结果黑点被整体抬起——实测 p0.5=85/255、暗部 0% 低于 32，
# 就是肉眼看到的“发白发灰”。提亮应该走线性域的 CCM（见 hi847.yaml），
# 黑点靠 contrast 压：contrast 是以线性 0.5 为枢轴的幂（同文件 :33-40），
# 1.25 实测把 p0.5 压回 25~29 且不糊暗部（<16 占比 0%）。
CONTROLS = {
    "gamma": 2.2,
    "contrast": 1.25,
    "saturation": 1.15,
    "scaler-crop": (0, 153, 1632, 918),
}

PIPELINE = (
    'libcamerasrc name=cam gamma={gamma} contrast={contrast} '
    'saturation={saturation} scaler-crop="<{cx}, {cy}, {cw}, {ch}>" '
    '! video/x-raw,width={w},height={h} ! videoconvert '
    '! video/x-raw,format=YUY2 ! v4l2sink name=sink device={dev}'
)


def control_args():
    """把 CONTROLS 摊平成 PIPELINE 模板要的关键字。"""
    return dict(
        gamma=CONTROLS["gamma"],
        contrast=CONTROLS["contrast"],
        saturation=CONTROLS["saturation"],
        cx=CONTROLS["scaler-crop"][0], cy=CONTROLS["scaler-crop"][1],
        cw=CONTROLS["scaler-crop"][2], ch=CONTROLS["scaler-crop"][3],
    )


# ---------------------------------------------------------------------------
# 启动期 AE 预热
#
# 实测（tools/lum-ctrl-probe.py）：每次 release 之后再 acquire，softisp 的 Agc
# 都从零开始收敛。曝光钉在满快门 4382 行（=50 ms，见 README 第 2 步的帧长设计），
# 只剩模拟增益一个执行器，于是增益在 0..240 之间来回过冲（70→240→15→240→81），
# 输出亮度约 4 秒内泵动 3~4 次、单帧最大跳变 ±90/255；消费者一直连着（不触发
# release）时增益 88~90、亮度 139.4~139.9，完全不跳。
#
# 对策：释放前把传感器当前收敛好的增益码记下来，重新接管时先用手动增益起帧，
# 预热窗口结束后再交还给 AE。libcamera 的规定是"从手动切回自动时以应用给出的
# 值作为起点"（见 libcamerasrc 的 exposure-time-mode 说明），所以 AE 接手时已经
# 在正确位置上，不需要从头抢。
GAIN_CODE_PER_UNIT = 60.0        # 换算见 libcamera/0001-...-hi847-camera-sensor-helper.patch
V4L2_CID_ANALOGUE_GAIN = 0x009E0903
VIDIOC_G_CTRL = 0xC008561B
# 下面这些 ioctl 编号与结构体偏移和 tools/v4l2mm.py 一致（取自 <linux/videodev2.h>）
V4L2_BUF_TYPE_VIDEO_CAPTURE = 1
V4L2_MEMORY_MMAP = 1
V4L2_PIX_FMT_YUYV = struct.unpack("<I", b"YUYV")[0]
VIDIOC_S_FMT = 0xC0D05605
VIDIOC_REQBUFS = 0xC0145608
VIDIOC_QUERYBUF = 0xC0585609
FMT_SIZE = 208
BUF_SIZE = 88
PIX_W, PIX_FIELD = 8, 20
BUF_INDEX, BUF_MEMORY, BUF_M, BUF_LENGTH = 0, 60, 64, 72
STATE_FILE = "/var/lib/hi847-webcam/gain"
TRACK_STEP = 4                   # 中位数变化超过这个码数才更新记忆
TRACK_INTERVAL = 5.0             # 落盘节流（秒）


def save_gain_code(code):
    """把收敛好的增益码存盘，让开机后的第一次接管也能预热。"""
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            f.write("%d\n" % code)
        os.replace(tmp, STATE_FILE)
    except OSError as e:
        log("增益码存盘失败：%s" % e)


def load_gain_code():
    """读回上次存的增益码，没有或非法返回 None。"""
    try:
        with open(STATE_FILE) as f:
            code = int(f.read().strip())
    except (OSError, ValueError):
        return None
    return code if 0 <= code <= 240 else None


def sensor_gain_code():
    """读回 hi847 子设备当前的模拟增益码（0..240），读不到返回 None。"""
    import fcntl
    import glob
    import struct

    for sysdir in sorted(glob.glob("/sys/class/video4linux/v4l-subdev*")):
        try:
            name = open(os.path.join(sysdir, "name")).read()
        except OSError:
            continue
        if not name.startswith("hi847"):
            continue
        node = "/dev/v4l-subdev" + os.path.basename(sysdir)[len("v4l-subdev"):]
        try:
            fd = os.open(node, os.O_RDWR)
        except OSError:
            return None
        try:
            buf = bytearray(8)
            struct.pack_into("<I", buf, 0, V4L2_CID_ANALOGUE_GAIN)
            fcntl.ioctl(fd, VIDIOC_G_CTRL, buf, True)
            return struct.unpack_from("<i", buf, 4)[0]
        except OSError:
            return None
        finally:
            os.close(fd)
    return None


def blank_loopback(path, width, height):
    """把 loopback 的缓冲池涂成黑场。

    释放相机后 v4l2sink 仍占着写端（第 5.2 步选 exclusive_caps=0 的代价），内核
    缓冲里留着上一轮最后一帧，新读端第一个 dqbuf 就是它——实测那帧亮度 154/255，
    正是上次会话收敛后的画面，"年龄"等于距上次用相机的时间。
    必须在服务自己的进程里做：consumer_present() 会跳过本进程，换成外部 helper
    反而会被当成消费者、把相机重新点亮。
    """
    black_row = bytes([16, 128, 16, 128]) * (width // 2)      # YUYV：Y=16、U=V=128
    data = (black_row * height)[:width * height * 2]
    try:
        fd = os.open(path, os.O_RDWR)
    except OSError as e:
        log("刷黑失败：打不开 %s（%s）" % (path, e))
        return
    try:
        fmt = bytearray(FMT_SIZE)
        struct.pack_into("<I", fmt, 0, V4L2_BUF_TYPE_VIDEO_CAPTURE)
        struct.pack_into("<III", fmt, PIX_W, width, height, V4L2_PIX_FMT_YUYV)
        struct.pack_into("<I", fmt, PIX_FIELD, 1)             # V4L2_FIELD_ANY
        fcntl.ioctl(fd, VIDIOC_S_FMT, fmt, True)
        rb = bytearray(20)
        struct.pack_into("<III", rb, 0, 4, V4L2_BUF_TYPE_VIDEO_CAPTURE, V4L2_MEMORY_MMAP)
        fcntl.ioctl(fd, VIDIOC_REQBUFS, rb, True)
        nbuf = struct.unpack_from("<I", rb, 0)[0]
        for i in range(nbuf):
            q = bytearray(BUF_SIZE)
            struct.pack_into("<IIII", q, BUF_INDEX, i, V4L2_BUF_TYPE_VIDEO_CAPTURE, 0, 0)
            struct.pack_into("<I", q, BUF_MEMORY, V4L2_MEMORY_MMAP)
            fcntl.ioctl(fd, VIDIOC_QUERYBUF, q, True)
            off = struct.unpack_from("<I", q, BUF_M)[0]
            length = struct.unpack_from("<I", q, BUF_LENGTH)[0]
            m = mmap.mmap(fd, length, mmap.MAP_SHARED,
                          mmap.PROT_READ | mmap.PROT_WRITE, offset=off)
            try:
                m[:] = data[:length]
            finally:
                m.close()
        log("loopback 缓冲已刷黑（%d 个缓冲）" % nbuf)
    except OSError as e:
        log("刷黑未完成：%s" % e)
    finally:
        os.close(fd)


def open_node_watcher(path):
    """用 inotify 监视本节点的 open/close，返回 (fd, 名字) 或 None。

    消费者进出必须立刻知道，但每 0.2 秒全盘扫一次 /proc/*/*/fd 要常驻吃掉
    ~7% 单核（实测），那是拿整机空闲换自己一个功能的响应速度，不能接受。
    改成阻塞在 inotify 上：/dev 是 devtmpfs，实测能收到 video0 的 IN_OPEN/
    IN_CLOSE_*；/dev 上还有 iio:device*、null 之类的噪声打开，按名字过滤掉，
    只有本节点的事件才提前唤醒。
    """
    try:
        import ctypes

        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        ifd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if ifd < 0:
            raise OSError(ctypes.get_errno(), "inotify_init1")
        mask = 0x00000008 | 0x00000010 | 0x00000020        # CLOSE_WRITE|CLOSE_NOWRITE|OPEN
        wd = libc.inotify_add_watch(ifd, os.path.dirname(path).encode(), mask)
        if wd < 0:
            raise OSError(ctypes.get_errno(), "inotify_add_watch")
        return (ifd, os.path.basename(path))
    except OSError as e:
        log("inotify 不可用（%s），退回定时轮询" % e)
        return None


def wait_for_node(watch, timeout):
    """最多等 timeout 秒；只有指向本节点的 open/close 才提前返回。"""
    ifd, name = watch
    end = time.monotonic() + timeout
    while True:
        left = end - time.monotonic()
        if left <= 0:
            return
        r, _, _ = select.select([ifd], [], [], min(left, 1.0))
        if not r:
            continue
        try:
            buf = os.read(ifd, 65536)
        except BlockingIOError:
            continue
        except OSError:
            return
        i = 0
        while i + 16 <= len(buf):
            nlen = struct.unpack_from("<I", buf, i + 12)[0]
            nm = buf[i + 16:i + 16 + nlen].split(b"\0")[0].decode("utf-8", "replace")
            i += 16 + nlen
            if nm == name:
                return                      # 本节点有人开/关，立刻重算消费者


def consumer_present(path):
    """有没有别的进程打开了这个视频节点。"""
    try:
        st = os.stat(path)
    except OSError:
        return False
    key = (st.st_dev, st.st_ino)
    me = os.getpid()
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or int(pid) == me:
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


def log(msg):
    print(msg, flush=True)


class Feeder:
    """一条常驻管线，靠切 libcamerasrc 的状态来开关传感器。"""

    def __init__(self, dev, width, height, warm_seconds=2.0, blank=True):
        self.dev = dev
        self.w, self.h = width, height
        self.warm_seconds = warm_seconds
        self.blank = blank
        args = control_args()
        args.update(dev=dev, w=width, h=height)
        self.desc = PIPELINE.format(**args)
        self.pipe = None
        self.cam = None
        self.acquired = False
        self.last_code = load_gain_code()   # 开机第一次接管也能预热
        self.warm_until = 0.0         # 手动增益的到期时刻，0 表示不在预热中
        self._hist = []               # AE 自动期间的增益码采样，取中位数抗振铃
        self._saved = self.last_code
        self._next_save = 0.0

    def build(self):
        self.destroy()
        pipe = Gst.parse_launch(self.desc)
        cam = pipe.get_by_name("cam")
        if cam is None:
            raise RuntimeError("管线里找不到 libcamerasrc")
        pipe.set_state(Gst.State.PLAYING)
        ret = pipe.get_state(20 * Gst.SECOND)[0]
        if ret != Gst.StateChangeReturn.SUCCESS:
            pipe.set_state(Gst.State.NULL)
            raise RuntimeError("管线起不来（%s）" % ret.value_nick)
        self.pipe, self.cam, self.acquired = pipe, cam, True
        log("相机已接管，loopback=%s" % self.dev)

    def release(self):
        if not self.acquired:
            return
        # 趁传感器还上电，把 AE 收敛好的增益码记下来并落盘，供下次接管起帧用
        code = sensor_gain_code()
        if code is not None:
            self.last_code = code
            save_gain_code(code)
        self.cam.set_state(Gst.State.READY)
        self.cam.get_state(10 * Gst.SECOND)
        self.acquired = False
        self.warm_until = 0.0
        if self.blank:
            blank_loopback(self.dev, self.w, self.h)
        log("已释放相机（传感器断电，LED 灭），loopback 保持可见，记住增益码 %s"
            % self.last_code)

    def acquire(self):
        if self.acquired:
            return
        # 预热：先用上一次的增益手动起帧，避免 Agc 从零开始过冲（见文件头注释）
        if self.last_code is not None and self.warm_seconds > 0:
            self.cam.set_property("analogue-gain", 1.0 + self.last_code / GAIN_CODE_PER_UNIT)
            self.cam.set_property("analogue-gain-mode", 1)      # 1 = manual
        self.cam.set_state(Gst.State.PLAYING)
        self.cam.get_state(20 * Gst.SECOND)
        # 实测：READY->PLAYING 重新接管后，GObject 属性值还在（gamma 仍是 3.4），
        # 但元素内部往 request 里塞控件的路径被 start() 重置了，画面会从
        # 134/255 暗回 102/255。重新 set 一遍才会真正下发到每一帧请求。
        for name, want in CONTROLS.items():
            if name != "scaler-crop":
                self.cam.set_property(name, want)
        if self.last_code is not None and self.warm_seconds > 0:
            self.warm_until = time.monotonic() + self.warm_seconds
        self.acquired = True
        log("重新接管相机，开始出流（增益起点 %s）"
            % ("手动钉在码 %s" % self.last_code if self.warm_until else "交给 AE"))

    def end_warm(self):
        """预热窗口结束，把增益交还给 AE。"""
        if not self.warm_until or not self.acquired:
            return
        if time.monotonic() < self.warm_until:
            return
        self.warm_until = 0.0
        self.cam.set_property("analogue-gain-mode", 0)          # 0 = auto
        log("预热结束，增益交还 AE（当前码 %s）" % sensor_gain_code())

    def track_gain(self):
        """AE 自动期间持续跟踪收敛好的增益码：取最近 8 次采样的中位数，
        变化够大才更新记忆并落盘（节流 5 秒），免得把冷启动振铃的瞬时值存进去。"""
        if self.warm_until:
            return
        code = sensor_gain_code()
        if code is None:
            return
        self._hist.append(code)
        if len(self._hist) > 8:
            self._hist.pop(0)
        if len(self._hist) < 4:
            return
        med = sorted(self._hist)[len(self._hist) // 2]
        if self.last_code is None or abs(med - self.last_code) >= TRACK_STEP:
            self.last_code = med
        now = time.monotonic()
        if (self._saved != self.last_code and self.last_code is not None
                and now >= self._next_save):
            self._saved = self.last_code
            self._next_save = now + TRACK_INTERVAL
            save_gain_code(self.last_code)

    def pump(self):
        """处理总线消息；出错时返回 False 让上层重建管线。"""
        bus = self.pipe.get_bus()
        msg = bus.poll(Gst.MessageType.ERROR | Gst.MessageType.EOS, 0)
        if msg is None:
            return True
        if msg.type == Gst.MessageType.EOS:
            log("管线 EOS")
        else:
            err = msg.parse_error()[1]
            log("管线错误：%s" % err)
        return False

    def destroy(self):
        if self.pipe is not None:
            self.pipe.set_state(Gst.State.NULL)
        self.pipe = self.cam = None
        self.acquired = False
        self.warm_until = 0.0
        self._hist = []


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--loopback", default="/dev/video0")
    ap.add_argument("--size", default="1280x720")
    ap.add_argument("--idle-after", type=float, default=3.0,
                    help="没有消费者多久后释放相机（秒）")
    ap.add_argument("--warm-seconds", type=float, default=2.0,
                    help="重新接管后用上次增益手动起帧的时长（秒，0 表示关闭预热）")
    ap.add_argument("--blank", action=argparse.BooleanOptionalAction, default=True,
                    help="释放后把 loopback 缓冲涂黑，别把上一轮的旧画面交给新消费者")
    ap.add_argument("--poll", type=float, default=0.2,
                    help="inotify 不可用时的轮询间隔（秒）")
    ap.add_argument("--rescan", type=float, default=2.0,
                    help="有 inotify 时兜底重扫消费者的间隔（秒），也是增益跟踪的采样间隔")
    args = ap.parse_args()

    if not os.path.exists(args.loopback):
        log("找不到 loopback 节点 %s" % args.loopback)
        return 2
    w, h = (int(v) for v in args.size.lower().split("x"))

    watch = open_node_watcher(args.loopback)
    nap = args.rescan if watch else args.poll
    log("消费者检测：%s" % ("inotify 事件驱动，兜底每 %.0fs 重扫" % nap if watch
                            else "轮询，每 %.1fs" % nap))

    Gst.init(None)
    feeder = Feeder(args.loopback, w, h, args.warm_seconds, args.blank)
    while True:
        try:
            feeder.build()
        except Exception as e:                      # noqa: BLE001
            log("建管线失败：%s，3 秒后重试" % e)
            media_ready()                           # 若是 IPU6 没认证上，顺手重绑
            time.sleep(3)
            continue

        idle_since = None
        while True:
            if not feeder.pump():
                break
            if consumer_present(args.loopback):
                idle_since = None
                feeder.acquire()
                feeder.end_warm()
                feeder.track_gain()
            else:
                now = time.monotonic()
                if idle_since is None:
                    idle_since = now
                elif now - idle_since > args.idle_after:
                    feeder.release()
            # 睡着等：本节点有人开/关立刻醒（醒来就重扫一次），否则最多睡到兜底时刻。
            # 注意不能把"醒来"当成"到点"——早醒必须照样重算消费者，否则接管要等满 5 秒。
            wait = nap
            if feeder.warm_until:                 # 预热窗口到点要醒，否则手动增益会多钉几秒
                due = feeder.warm_until - time.monotonic()
                if 0 < due < wait:
                    wait = due
            if idle_since is not None:
                due = idle_since + args.idle_after - time.monotonic()
                if 0 < due < wait:
                    wait = due
            if watch:
                wait_for_node(watch, max(0.05, wait))
            else:
                time.sleep(max(0.05, wait))
        feeder.destroy()
        time.sleep(1)


if __name__ == "__main__":
    sys.exit(main())
