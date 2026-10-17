#!/bin/sh
# 调参用：按给定 CCM 增益与 AE 目标重写 hi847 调优文件（需已安装），重启喂流并测亮度。
# 用法（普通用户）：tune-sweep.sh <ccm增益> <ae目标> [node]
PREFIX="$(cd "$(dirname "$0")/.." && pwd)"
G="$1"; T="$2"; DEV="${3:-/dev/video0}"
if [ -z "$G" ] || [ -z "$T" ]; then echo "usage: $0 <ccm-gain> <ae-target> [node]"; exit 2; fi

pkill -x gst-launch-1.0 2>/dev/null
# 上一路 libcamera 进程要等传感器 runtime-suspend 后才释放，重启太快会拿不到设备。
sleep 8
rm -f /tmp/feeder.log
GST_PLUGIN_PATH=/usr/local/lib/x86_64-linux-gnu/gstreamer-1.0 \
LIBCAMERA_LOG_LEVELS=Agc:0 \
setsid stdbuf -o0 -e0 gst-launch-1.0 libcamerasrc \
	! "video/x-raw,width=1280,height=720" \
	! videoconvert ! "video/x-raw,format=YUY2" \
	! v4l2sink device="$DEV" >/tmp/feeder.log 2>&1 < /dev/null &
sleep 14
if ! pgrep -x gst-launch-1.0 >/dev/null; then
	echo "feeder 未起来："
	tail -3 /tmp/feeder.log
	exit 1
fi
echo "== ccm=$G target=$T =="
python3 "$PREFIX/tools/lb-probe.py" "$DEV" 1280 720 90 "/tmp/tune-$G-$T.png"
grep -a "analogue-gain" /tmp/feeder.log | tail -1
exit 0
