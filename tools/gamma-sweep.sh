#!/bin/sh
# 调参用：固定 yaml，只扫 gamma/contrast/saturation，量黑点与高光。
# 用法（普通用户）：gamma-sweep.sh <gamma> <contrast> [saturation]
PREFIX="$(cd "$(dirname "$0")/.." && pwd)"
G="$1"; C="$2"; S="${3:-1.15}"
[ -z "$G" ] || [ -z "$C" ] && { echo "usage: $0 <gamma> <contrast> [saturation]"; exit 2; }
DEV=${4:-/dev/video0}

pkill -x gst-launch-1.0 2>/dev/null
sleep 6
rm -f /tmp/gs.log
GST_PLUGIN_PATH=/usr/local/lib/x86_64-linux-gnu/gstreamer-1.0 \
setsid stdbuf -o0 -e0 gst-launch-1.0 libcamerasrc gamma=$G contrast=$C saturation=$S \
	scaler-crop="<0, 153, 1632, 918>" \
	! "video/x-raw,width=1280,height=720" ! videoconvert \
	! "video/x-raw,format=YUY2" ! v4l2sink device=$DEV >/tmp/gs.log 2>&1 < /dev/null &
sleep 13
if ! pgrep -x gst-launch-1.0 >/dev/null; then echo "喂流没起来"; tail -3 /tmp/gs.log; exit 1; fi
echo "== gamma=$G contrast=$C sat=$S =="
python3 "$PREFIX/tools/lb-probe.py" "$DEV" 1280 720 100 "/tmp/gs-$G-$C.png" 2>&1 \
	| grep -aE "亮度均值|分位|暗部占比"
exit 0
