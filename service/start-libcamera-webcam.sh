#!/bin/sh
# 启动 libcamera 官方栈喂流守护进程（softisp 处理画面 -> v4l2loopback 虚拟摄像头）。
# 用法：sudo sh service/start-libcamera-webcam.sh [输出宽 输出高]
set -e

OW=${1:-1280}
OH=${2:-720}
LABEL="Hi847 Webcam"

find_loopback() {
    for d in /sys/class/video4linux/video*; do
        [ -e "$d/name" ] || continue
        if [ "$(cat "$d/name")" = "$LABEL" ]; then
            basename "$d"
        fi
    done
}

DEV=$(find_loopback | head -1)
if [ -z "$DEV" ]; then
    modprobe v4l2loopback devices=1 card_label="$LABEL" exclusive_caps=0 max_buffers=8
    DEV=$(find_loopback | head -1)
fi
[ -n "$DEV" ] || { echo "没找到 v4l2loopback 设备节点"; exit 1; }

# master（0.7）的 libcamera 装在 /usr/local，Debian 自带的 GStreamer libcamera
# 插件（0.4）在 /usr/lib，两者同名，必须让 /usr/local 的路径优先。
export GST_PLUGIN_PATH=/usr/local/lib/x86_64-linux-gnu/gstreamer-1.0

echo ">> 虚拟摄像头 /dev/$DEV，输出 ${OW}x${OH}，由 libcamera softisp 处理画面"
HERE="$(cd "$(dirname "$0")" && pwd)"
exec python3 "$HERE/libcamera-webcam.py" \
    --loopback /dev/$DEV --size ${OW}x${OH}
