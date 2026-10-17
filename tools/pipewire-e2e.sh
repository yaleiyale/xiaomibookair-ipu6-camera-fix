#!/bin/sh
# 端到端验证：用真·PipeWire 客户端（pipewiresrc）从摄像头节点取帧，
# 同时采样隐私 LED 是否随消费者出现/消失而亮/灭。
#
# 两个必须注意的点：
#  1. 要以**桌面用户**身份运行（root 连不上会话的 PipeWire 总线）。
#  2. 必须显式给 target-object：本机 PipeWire 还会枚举出十几个 IPU6 的原始
#     v4l2 采集节点，pipewiresrc 默认可能挑中它们，而那些节点被 libcamera 占着，
#     结果是 "Failed to connect / Failed to open stream"。
DEV=${1:-/dev/video0}
WORK=$(mktemp -d /tmp/hi847-e2e.XXXXXX)   # 私有目录，避免残留的 root 文件把重定向打死
LED=/sys/class/leds/HYV0847_00::privacy_led/brightness
export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}

node=$(wpctl status 2>/dev/null | sed -n '/^Video/,/^Filters/p' \
	| grep -a 'Hi847 Webcam (V4L2)' | grep -aoE '[0-9]+' | head -1)
[ -n "$node" ] || { echo "PipeWire 里没有 Hi847 Webcam 源节点"; wpctl status | sed -n '/^Video/,/^Filters/p'; exit 1; }
echo "Hi847 Webcam 源节点 id=$node"

rm -f "$WORK"/*
# 后台每秒采一次 LED，前台取 120 帧后自然结束
( for i in $(seq 1 16); do echo "$(date +%s) $(cat "$LED")" >> "$WORK/led.log"; sleep 1; done ) &
SAMPLER=$!
sleep 0.3
echo "取流前 LED=$(cat "$LED")（空闲应为 0）"
timeout -s INT 40 gst-launch-1.0 pipewiresrc num-buffers=120 target-object="$node" \
	! videoconvert ! "video/x-raw,format=RGB" \
	! pngenc snapshot=false ! multifilesink location="$WORK/pw-%03d.png" max-files=4 \
	> "$WORK/client.log" 2>&1
echo "取流后 LED=$(cat "$LED")（取流期间应为 1）"
wait "$SAMPLER" 2>/dev/null
echo "LED 采样序列: $(awk '{printf "%s ", $2}' "$WORK/led.log")"
sleep 6
echo "客户端退出 6 秒后 LED=$(cat "$LED")（应回到 0）"
echo "--- PipeWire 客户端拿到的帧 ---"
ls -l "$WORK"/pw-*.png 2>/dev/null | awk '{print $5, $9}' | tail -4
export WORK
python3 - <<'PY'
import glob
import os
import numpy as np
import cv2
fs = sorted(glob.glob(os.environ["WORK"] + "/pw-*.png"))
for f in fs[-2:]:
    im = cv2.imread(f)
    if im is None:
        print(f, "读不到")
        continue
    lum = im.reshape(-1, 3).mean(axis=1)
    print("%s %dx%d  亮度均值 %.1f  p0.5=%.0f p50=%.0f p95=%.0f" % (
        f, im.shape[1], im.shape[0], im.mean(),
        np.percentile(lum, 0.5), np.percentile(lum, 50), np.percentile(lum, 95)))
if not fs:
    print("一个像素都没拿到 —— PipeWire 侧链路有问题")
    print(open(os.environ["WORK"] + "/client.log", encoding="utf-8", errors="replace").read()[-400:])
PY
