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
import os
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

    def __init__(self, dev, width, height):
        self.dev = dev
        args = control_args()
        args.update(dev=dev, w=width, h=height)
        self.desc = PIPELINE.format(**args)
        self.pipe = None
        self.cam = None
        self.acquired = False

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
        self.cam.set_state(Gst.State.READY)
        self.cam.get_state(10 * Gst.SECOND)
        self.acquired = False
        log("已释放相机（传感器断电，LED 灭），loopback 保持可见")

    def acquire(self):
        if self.acquired:
            return
        self.cam.set_state(Gst.State.PLAYING)
        self.cam.get_state(20 * Gst.SECOND)
        # 实测：READY->PLAYING 重新接管后，GObject 属性值还在（gamma 仍是 3.4），
        # 但元素内部往 request 里塞控件的路径被 start() 重置了，画面会从
        # 134/255 暗回 102/255。重新 set 一遍才会真正下发到每一帧请求。
        for name, want in CONTROLS.items():
            if name != "scaler-crop":
                self.cam.set_property(name, want)
        self.acquired = True
        log("重新接管相机，开始出流")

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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--loopback", default="/dev/video0")
    ap.add_argument("--size", default="1280x720")
    ap.add_argument("--idle-after", type=float, default=3.0,
                    help="没有消费者多久后释放相机（秒）")
    ap.add_argument("--poll", type=float, default=0.5)
    args = ap.parse_args()

    if not os.path.exists(args.loopback):
        log("找不到 loopback 节点 %s" % args.loopback)
        return 2
    w, h = (int(v) for v in args.size.lower().split("x"))

    Gst.init(None)
    feeder = Feeder(args.loopback, w, h)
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
            used = consumer_present(args.loopback)
            if used:
                idle_since = None
                feeder.acquire()
            else:
                if idle_since is None:
                    idle_since = time.monotonic()
                elif time.monotonic() - idle_since > args.idle_after:
                    feeder.release()
            time.sleep(args.poll)
        feeder.destroy()
        time.sleep(1)


if __name__ == "__main__":
    sys.exit(main())
