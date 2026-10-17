#!/bin/bash
# 对照：binning 模式 -> 720p   vs   全尺寸模式 -> 1080p -> 面积缩放到 720p
# 两者输出分辨率相同，可以直接比噪声与细节。
PREFIX="$(cd "$(dirname "$0")/.." && pwd)"
DEV=${1:-/dev/video0}
export GST_PLUGIN_PATH=/usr/local/lib/x86_64-linux-gnu/gstreamer-1.0

run() {
	local tag="$1"; shift
	pkill -x gst-launch-1.0 2>/dev/null
	sleep 7
	rm -f "/tmp/eq-$tag.log"
	setsid stdbuf -o0 -e0 gst-launch-1.0 "$@" \
		'!' v4l2sink "device=$DEV" >"/tmp/eq-$tag.log" 2>&1 < /dev/null &
	sleep 14
	printf '### %s\n' "$tag"
	grep -aoE "Input [0-9]+x[0-9]+-GRBG" "/tmp/eq-$tag.log" | tail -1
	python3 "$PREFIX/tools/lb-probe.py" "$DEV" 1280 720 100 "/tmp/eq-$tag.png" 2>&1 \
		| grep -aE "fps|亮度均值|噪声|分位"
	# 细节指标：灰度梯度能量（越大越锐），同一场景下可横向比较
	python3 - "$tag" <<'PY'
import sys, cv2, numpy as np
t = sys.argv[1]
im = cv2.imread("/tmp/eq-%s.png" % t, cv2.IMREAD_GRAYSCALE).astype(np.float32)
gx = cv2.Sobel(im, cv2.CV_32F, 1, 0, ksize=3)
gy = cv2.Sobel(im, cv2.CV_32F, 0, 1, ksize=3)
print("梯度能量 %.1f" % np.sqrt(gx * gx + gy * gy).mean())
PY
}

run bin720 \
	libcamerasrc gamma=2.2 contrast=1.25 saturation=1.15 \
	'scaler-crop=<0, 153, 1632, 918>' \
	'!' 'video/x-raw,width=1280,height=720' '!' videoconvert '!' 'video/x-raw,format=YUY2'

run full720 \
	libcamerasrc gamma=2.2 contrast=1.25 saturation=1.15 \
	'scaler-crop=<0, 306, 3264, 1836>' \
	'!' 'video/x-raw,width=1920,height=1080' '!' videoconvert '!' videoscale '!' \
	'video/x-raw,width=1280,height=720,format=YUY2'

pkill -x gst-launch-1.0 2>/dev/null
exit 0
