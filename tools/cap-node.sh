#!/bin/sh
# 打印与传感器相连的 IPU6 采集节点。
# /dev/videoX 的编号在模块重新加载后会漂移（实测冷启动是 video8，
# rmmod/modprobe 之后变成 video9），所以任何脚本都不该写死节点号，
# 而是从 media graph 里按实体名反查。
#
# 用法：CAP=$(sh tools/cap-node.sh)
M=${1:-/dev/media0}
CSI_PAD=${2:-1}          # 传感器所在 CSI2 端口 1 -> 采集实体 "ISYS Capture 8" 的输入来自 pad 1

media-ctl -d "$M" -p 2>/dev/null | awk -v want="Intel IPU6 CSI2 ${CSI_PAD}" '
    /^- entity / { ent=""; node="" }
    /^- entity [0-9]+: Intel IPU6 ISYS Capture / {
        line=$0; sub(/^[^:]+: /,"",line); sub(/ \(.*/,"",line); ent=line
    }
    ent != "" && /device node name/ { node=$NF }
    $0 ~ "<- \"" want "\":1" && ent != "" && node != "" { print node; exit }
'
