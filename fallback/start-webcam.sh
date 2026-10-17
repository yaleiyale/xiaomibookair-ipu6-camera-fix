#!/bin/sh
# 启动 hi847 软件 ISP 虚拟摄像头（浏览器/会议软件用打印出来的那个 /dev/videoX）。
# 用法：sudo sh fallback/start-webcam.sh [采集宽 采集高 输出宽 输出高]
set -e

CW=${1:-1632}
CH=${2:-1224}
OW=${3:-1280}
OH=${4:-720}
HERE="$(cd "$(dirname "$0")" && pwd)"
CAP=$(sh "$HERE/../tools/cap-node.sh" /dev/media0 1)   # 传感器在 CSI2 端口 1
SENS='"hi847 3-0020"'
CSI='"Intel IPU6 CSI2 1"'
VCAP='"Intel IPU6 ISYS Capture 8"'
LABEL="Hi847 Webcam"

find_loopback() {
    # v4l2loopback 的设备注册在 /sys/class/video4linux/videoN，
    # name 文件里就是我们设的 card_label。
    for d in /sys/class/video4linux/video*; do
        [ -e "$d/name" ] || continue
        if [ "$(cat "$d/name")" = "$LABEL" ]; then
            basename "$d"
        fi
    done
}

# 1) 虚拟摄像头（v4l2loopback 自己挑空闲编号，避免和 ipu6 的 video0..31 冲突）
DEV=$(find_loopback | head -1)
if [ -z "$DEV" ]; then
    modprobe v4l2loopback devices=1 card_label="Hi847 Webcam" exclusive_caps=1
    DEV=$(find_loopback | head -1)
fi
[ -n "$DEV" ] || { echo "没找到 v4l2loopback 设备节点"; exit 1; }
[ -n "$CAP" ] || { echo "没找到 IPU6 采集节点"; exit 1; }
OUT=/dev/$DEV

# 2) 打通 media graph（传感器 -> CSI2 端口 1 -> ISYS Capture 8）
media-ctl -d /dev/media0 -l "$SENS:0 -> $CSI:0 [1]"
media-ctl -d /dev/media0 -l "$CSI:1 -> $VCAP:0 [1]"
media-ctl -d /dev/media0 --set-v4l2 "$SENS:0 [fmt:SGRBG10_1X10/${CW}x${CH} field:none]"
media-ctl -d /dev/media0 --set-v4l2 "$CSI:0 [fmt:SGRBG10_1X10/${CW}x${CH} field:none]"
media-ctl -d /dev/media0 --set-v4l2 "$CSI:1 [fmt:SGRBG10_1X10/${CW}x${CH} crop:(0,0)/${CW}x${CH}]"

# 3) 曝光设成 10 ms 整数倍，避免 50 Hz 灯管频闪（一行约 11.5us -> 870 行）
v4l2-ctl -d /dev/v4l-subdev4 -c exposure=870 2>/dev/null || true

echo ">> 虚拟摄像头 $OUT，采集 ${CW}x${CH}，输出 ${OW}x${OH}（Ctrl-C 退出）"
exec python3 "$HERE/hi847-webcam.py" \
    --capture $CAP --output $OUT --size ${CW}x${CH} --out-size ${OW}x${OH}
