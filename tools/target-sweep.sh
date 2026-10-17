#!/bin/bash
# 扫 Agc.relativeLuminanceTarget，看 AE 是否从"顶格"状态退下来（模拟增益 <5）以及噪声变化。
# 用法（root）：target-sweep.sh <目标1> <目标2> ...
PREFIX="$(cd "$(dirname "$0")/.." && pwd)"
DEV=/dev/video0
CCM=${CCM:-2.6}
export GST_PLUGIN_PATH=/usr/local/lib/x86_64-linux-gnu/gstreamer-1.0

for T in "$@"; do
	cat > /tmp/h847-t.yaml <<EOF
# SPDX-License-Identifier: CC0-1.0
%YAML 1.1
---
version: 1
algorithms:
  - BlackLevel:
  - Awb:
  - Ccm:
      ccms:
        - ct: 6500
          ccm: [$CCM, 0, 0,
                0, $CCM, 0,
                0, 0, $CCM]
  - Adjust:
  - Agc:
      relativeLuminanceTarget: $T
...
EOF
	install -m 644 /tmp/h847-t.yaml /usr/local/share/libcamera/ipa/softisp/hi847.yaml
	pkill -x gst-launch-1.0 2>/dev/null
	sleep 7
	rm -f /tmp/ts.log
	setsid stdbuf -o0 -e0 env LIBCAMERA_LOG_LEVELS=Agc:0 \
		gst-launch-1.0 libcamerasrc gamma=2.2 contrast=1.25 saturation=1.15 \
		'scaler-crop=<0, 153, 1632, 918>' \
		'!' 'video/x-raw,width=1280,height=720' '!' videoconvert '!' 'video/x-raw,format=YUY2' \
		'!' v4l2sink "device=$DEV" >/tmp/ts.log 2>&1 < /dev/null &
	sleep 14
	printf '### target=%s ccm=%s\n' "$T" "$CCM"
	grep -a "analogue-gain" /tmp/ts.log | tail -1 | grep -aoE "exposure-time: [0-9.]+us|analogue-gain: [0-9.]+|digital-gain: [0-9.]+" | tr '\n' ' '
	echo
	python3 "$PREFIX/tools/lb-probe.py" "$DEV" 1280 720 100 "/tmp/ts-$T.png" 2>&1 \
		| grep -aE "亮度均值|噪声|分位"
done
pkill -x gst-launch-1.0 2>/dev/null
exit 0
