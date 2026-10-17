# 小米 Book Air 13（TM2115）内置摄像头启用步骤

平台：Xiaomi Book Air 13 2022 / i5-1230U（Alder Lake-U，IPU6EP）/ SK hynix Hi-847（ACPI `HYV0847`，I2C4 地址 0x20，挂在 CSI2 端口 1）/ Debian 13 trixie / 内核 6.12。

结果：一个名为 `Hi847 Webcam` 的普通 V4L2 摄像头，1280x720 YUYV、20 fps，画面由 libcamera 的 software ISP 处理。

本文所有路径都相对于本目录（当前为 `/home/carl/projects/xiaomibookair-ipu6-camera-fix`）。全部步骤可用 `sudo sh install.sh` 一次执行，也可按下面的编号单步执行。目录改名或换机器后要重跑第 5 步——`/etc/systemd/system/hi847-*.service` 里的 ExecStart 是渲染进去的绝对路径。

---

## 0. 需要的资源

| 用途 | 来源 |
|---|---|
| 传感器驱动基线源码（本仓库 `kernel/hi847.c` 的原始版本） | <https://git.kernel.org/pub/scm/linux/kernel/git/stable/linux.git/plain/drivers/media/i2c/hi847.c?h=linux-6.12.y> |
| ipu-bridge 基线源码（本仓库 `kernel/ipu-bridge.c` 的原始版本） | <https://git.kernel.org/pub/scm/linux/kernel/git/stable/linux.git/tree/drivers/media/pci/intel/ipu-bridge.c?h=linux-6.12.y> |
| initrd ACPI 表覆盖机制（第 3 步依据） | <https://git.kernel.org/pub/scm/linux/kernel/git/stable/linux.git/tree/drivers/acpi/tables.c?h=linux-6.12.y> |
| 隐私 LED 的内核实现（第 6 步观察依据） | <https://git.kernel.org/pub/scm/linux/kernel/git/stable/linux.git/tree/drivers/platform/x86/intel/int3472/common.c?h=linux-6.12.y> |
| 本机 BIOS 的 DSDT 表 | 由 `acpidump` 从本机导出，无网络来源（第 3 步命令） |
| libcamera（含 softisp 与 GStreamer 插件） | <https://github.com/libcamera-org/libcamera> ／ <https://git.libcamera.org/libcamera/libcamera.git>，固定 commit `0f0450158f4eaa37de633520822a9c4a1c25c5ea` |
| libcamera 构建依赖与要求 | <https://libcamera.org/getting-started.html>、<https://github.com/libcamera-org/libcamera/blob/0f0450158f4eaa37de633520822a9c4a1c25c5ea/Documentation/sensor_driver_requirements.rst> |
| v4l2loopback（虚拟摄像头） | <https://github.com/umlaeute/v4l2loopback>，Debian 包 <https://packages.debian.org/trixie/v4l2loopback-dkms> |
| GStreamer 框架与元件 | <https://gstreamer.freedesktop.org/documentation/> |
| PipeWire / WirePlumber（桌面音频视频会话） | <https://gitlab.freedesktop.org/pipewire/pipewire>、<https://gitlab.freedesktop.org/pipewire/wireplumber> |
| acpica（`acpidump`/`iasl`） | <https://www.acpica.org/downloads>，Debian 包 <https://packages.debian.org/trixie/acpica-tools> |
| 其余 Debian 包 | <https://packages.debian.org/trixie/build-essential>、<https://packages.debian.org/trixie/linux-headers-amd64>、<https://packages.debian.org/trixie/v4l-utils>、<https://packages.debian.org/trixie/i2c-tools>、<https://packages.debian.org/trixie/meson>、<https://packages.debian.org/trixie/libgnutls28-dev>、<https://packages.debian.org/trixie/libgstreamer-plugins-base1.0-dev>、<https://packages.debian.org/trixie/gstreamer1.0-plugins-bad>、<https://packages.debian.org/trixie/python3-gi>、<https://packages.debian.org/trixie/gir1.2-gst-plugins-base-1.0>、<https://packages.debian.org/trixie/python3-opencv> |

本目录自带的文件：

```
kernel/hi847.c kernel/ipu-bridge.c kernel/Makefile      第 2 步
acpi/make-dsdt-override.py acpi/inject-dsdt.py          第 3 步
libcamera/0001-...-hi847-camera-sensor-helper.patch     第 4 步
tuning/hi847.yaml                                       第 5 步
service/  tools/  fallback/                             第 5、6、7 步
install.sh                                              全部步骤
```

---

## 1. 安装依赖

```sh
sudo apt-get update
sudo apt-get install -y build-essential linux-headers-$(uname -r) kmod \
    acpica-tools cpio zstd \
    v4l2loopback-dkms v4l-utils i2c-tools \
    meson ninja-build pkg-config git python3-pyelftools \
    libglib2.0-dev libgnutls28-dev libevent-dev libcap-dev \
    libdrm-dev libgbm-dev libegl-dev libgles-dev \
    python3-jinja2 python3-ply python3-yaml \
    gstreamer1.0-tools gstreamer1.0-plugins-base gstreamer1.0-plugins-good \
    gstreamer1.0-plugins-bad libgstreamer1.0-dev libgstreamer-plugins-base1.0-dev \
    python3 python3-gi gir1.2-gst-plugins-base-1.0 python3-numpy python3-opencv
```

---

## 2. 编译安装两个内核模块

`kernel/hi847.c` 在主线 6.12 源码基础上改了三处：

1. 增加 `clk` 与 `reset` GPIO 并在 `hi847_identify_module()` **之前**上电（`devm_clk_get_optional(dev, "clk")`、`devm_gpiod_get_optional(dev, "reset", GPIOD_OUT_HIGH)`）。int3472 把时钟注册为 `INT3472:01-clk`（con_id `clk`、dev_id `i2c-HYV0847:00`），不给时钟时 0x20 完全不应答。
2. `hi847_check_hwcfg()` 缺 `clock-frequency` 时返回 `-EPROBE_DEFER` 而不是 `-EINVAL`，这样无需 blacklist 就能等 ipu-bridge 就绪。
3. 合并模式帧长 `HI847_FLL_60FPS` 0x05A9 → **0x1122** 并更名 `HI847_FLL_20FPS`（实测行时间约 11.4 µs，原值 1449 行是 60fps；4386 行 = 50 ms = 20 fps，快门吃满 50 ms，且 50 ms 是 50 Hz 工频半周期的整数倍）。全分辨率模式的 `HI847_FLL_30FPS = 0x0B51` 保持主线原值（2897 行就是 30fps，两模式 `llp` 同为 0x33C、行时间相同，别按链路频率换算）。

`kernel/ipu-bridge.c` 改了两处：

1. 支持表加 `IPU_SENSOR_CONFIG("HYV0847", 2, 400000000, 200000000)`。
2. 删掉空置槽位 `IPU_SENSOR_CONFIG("INT3474", ...)`——它与本传感器 SSDB 的 link 号相同，会在同一 IPU 端口建出重复的 `INT343E/port@1`，导致 `ipu_bridge_init` 回滚全部 swnode。

```sh
sudo make -C kernel KDIR=/lib/modules/$(uname -r)/build
sudo mkdir -p /lib/modules/$(uname -r)/updates/local-hi847
sudo cp kernel/hi847.ko kernel/ipu-bridge.ko /lib/modules/$(uname -r)/updates/local-hi847/
sudo depmod -a
sudo reboot
```

重启后确认：

```sh
sudo dmesg | grep -iE "ipu_bridge|hi847|HYV0847"
# 期望：intel-ipu6 0000:00:05.0: Found supported sensor HYV0847:00 / Connected 1 cameras
ls /dev/media*
```

---

## 3. DSDT 覆盖（解除 ACPI 门控）

BIOS 用 NVAR 变量 `SCSS` 门控 `INT3471/INT3472/INT3474` 的 `_STA`，不覆盖则 `ipu_bridge` 枚举不到摄像头节点，装驱动和固件都绕不过去。内核只会用 initrd 里的表**替换**同 signature + 同 `OEM ID`(6B@10) + 同 `OEM Table ID`(8B@16) 且 `OEM Revision`(4B@24) 严格更大的表，所以覆盖表必须逐字节复刻这三个字段。

```sh
# 3.1 导出本机 BIOS 的 DSDT
mkdir -p acpi && (cd acpi && acpidump -b -n DSDT)     # 生成 acpi/dsdt.dat（acpica 6.7 无 -t 选项，-b 直接按表名落地）

# 3.2 生成覆盖表（改 3 处 If((SCSS==One)) 门控 + 重算校验和 + 抬高 OEM Revision）
sudo python3 acpi/make-dsdt-override.py                       # 写到 /etc/acpi/dsdt-override/dsdt.aml

# 3.3 重新生成干净 initrd，再把覆盖表注入 initrd 的**第一个**未压缩 cpio 段
sudo cp -a /boot/initrd.img-$(uname -r) /boot/initrd.img-$(uname -r).bak-nodscfguard
sudo update-initramfs -u -k $(uname -r)
sudo python3 acpi/inject-dsdt.py /boot/initrd.img-$(uname -r)

sudo reboot
```

必须重启。验证：

```sh
sudo dmesg | grep -i "Table Upgrade"      # 必须是 override，出现 install 说明字段没匹配上
sudo dmesg | grep -iE "INT3471|INT3472|ipu_bridge"
```

> 每次重新生成 initrd（内核升级、`update-initramfs`、DKMS 变更）后，3.3 的注入都要重跑一遍。内核升级后的整套恢复清单见第 8 步。

---

## 4. 编译安装 libcamera（master + hi847 补丁）

Debian 自带的 0.4 只有半成品 software ISP；master 的 `ipa_softisp` 才有完整的 BlackLevel/Awb/Agc/Ccm/Adjust 链。装到 `/usr/local`，与系统 0.4 并存。

```sh
git clone https://github.com/libcamera-org/libcamera.git build/libcamera
git -C build/libcamera checkout 0f0450158f4eaa37de633520822a9c4a1c25c5ea
git -C build/libcamera apply libcamera/0001-ipa-libipa-add-hi847-camera-sensor-helper.patch

meson setup build/libcamera/build build/libcamera --buildtype=release \
    -Dpipelines=simple -Dipas=softisp -Dgstreamer=enabled -Dtest=false -Ddoc=disabled
ninja -C build/libcamera/build -j$(nproc)
sudo ninja -C build/libcamera/build install
rm -f ~/.cache/gstreamer-1.0/registry.*.bin
```

补丁内容（唯一的代码改动，可提交上游）：在 `src/ipa/libipa/camera_sensor_helper.cpp` 注册 hi847 的黑电平与增益曲线，否则 IPA 报 `Failed to create camera sensor helper for hi847`。

```sh
# 验证：枚举到相机即成功
cam --list           # 期望：1: 'hi847' (\_SB_.PC00.LNK0)
```

> master 的 GStreamer 插件与 Debian 的 0.4 插件同名，注册表默认解析到 `/usr/lib`。运行任何用到 `libcamerasrc` 的命令前必须 `export GST_PLUGIN_PATH=/usr/local/lib/x86_64-linux-gnu/gstreamer-1.0`（本仓库脚本已内置）。

---

## 5. 运行时配置

```sh
# 5.1 传感器调优数据（IPA 按传感器名找同名文件，改完要重启服务）
sudo install -m 644 tuning/hi847.yaml /usr/local/share/libcamera/ipa/softisp/hi847.yaml

# 5.2 v4l2loopback：开机加载 + 参数
echo v4l2loopback | sudo tee /etc/modules-load.d/v4l2loopback.conf
sudo install -m 644 service/v4l2loopback-hi847.conf /etc/modprobe.d/
#   必须 exclusive_caps=0（否则没有写端时设备格式列表为空，PipeWire 不再创建摄像头节点）
#   必须 max_buffers=8（默认 2 个时写端占 3 个，读端 REQBUFS 分配不到，表现为 EIO）

# 5.3 关掉 WirePlumber 用系统 libcamera 0.4 另注册的那个 hi847 节点
sudo mkdir -p /etc/xdg/wireplumber/wireplumber.conf.d
sudo install -m 644 service/10-disable-libcamera-camera.conf /etc/xdg/wireplumber/wireplumber.conf.d/
#   PipeWire 的 context.rules / pipewire.conf.d 在这里不起作用，设备策略由 WirePlumber 决定

# 5.4 喂流服务（把单元里的 @PREFIX@ 换成本目录绝对路径）
for u in service/hi847-libcamera-webcam.service fallback/hi847-webcam.service; do
    sudo sed "s|@PREFIX@|$(pwd)|g" "$u" > /etc/systemd/system/$(basename "$u")
done
sudo systemctl daemon-reload
sudo systemctl disable --now hi847-webcam.service 2>/dev/null || true
sudo systemctl enable --now hi847-libcamera-webcam.service
```

不重启就让配置生效：

```sh
sudo modprobe v4l2loopback devices=1 card_label="Hi847 Webcam" exclusive_caps=0 max_buffers=8
systemctl --user restart wireplumber
sudo systemctl restart hi847-libcamera-webcam.service
```

---

## 6. 验证

```sh
systemctl is-active hi847-libcamera-webcam.service
journalctl -u hi847-libcamera-webcam.service --no-pager -n 20
v4l2-ctl --list-devices | grep -A1 'Hi847 Webcam'          # 节点号会变，按标签查

DEV=$(v4l2-ctl --list-devices | grep -A1 'Hi847 Webcam' | tail -1 | tr -d ' \t')
python3 tools/lb-probe.py $DEV 1280 720 90 /tmp/hi847.png   # 帧率、亮度分位数、平坦区噪声

# 隐私 LED：空闲应为 0，取流期间为 1
cat /sys/class/leds/HYV0847_00::privacy_led/brightness
sh tools/pipewire-e2e.sh $DEV          # 真 PipeWire 客户端 + LED 联动（必须以桌面用户跑，root 连不上会话总线）

wpctl status | sed -n '/^Video/,/^Streams/p'                # 只应有一个 Hi847 Webcam 源
```

在浏览器里看：`cd tools && python3 -m http.server 8899 --bind 127.0.0.1`，然后打开 <http://127.0.0.1:8899/camera-test.html> 并允许摄像头（该页会打印分辨率、实际帧率与亮度分位数）。

读端不要用 `v4l2-ctl --stream-mmap`（在 loopback 上缓冲区计数不对，报 `4096 != 1843200`）和 `gst-launch-1.0 v4l2src`（会挑 `memory:DMABuf`，loopback 不支持，报 `Failed to allocate a buffer`）。

---

## 7. 调参

| 旋钮 | 位置 | 当前值 | 作用 |
|---|---|---|---|
| `relativeLuminanceTarget` | `tuning/hi847.yaml` | 0.16 | AE 目标亮度，**线性域**量（0.16 = 18% 中间灰 ≈ 编码域 112/255）。调高只会让 AE 更长期顶格，噪点变多 |
| `Ccm` 对角线 | `tuning/hi847.yaml` | 2.6 | 代替 master softisp 未实现的 digital gain（线性域）。调高更亮但高光削顶、噪点上升 |
| `gamma` | `service/libcamera-webcam.py` 的 `CONTROLS` | 2.2 | 纯指数，**不要**用它提亮，会把黑点整体抬起变成发白发灰 |
| `contrast` | 同上 | 1.25 | 以线性 0.5 为枢轴的幂，用来压黑点；>1.4 开始截断暗部 |
| `saturation` | 同上 | 1.15 | 需启用 Ccm 才生效 |
| `scaler-crop` | 同上 | `<0, 153, 1632, 918>` | 4:3 传感器出 16:9 必须居中裁切，否则画面被拉扁 |
| 帧长 | `kernel/hi847.c` 的 `HI847_FLL_20FPS` | 0x1122（50 ms） | 决定快门上限与帧率，是暗光噪点的主控旋钮 |
| 预热窗口 | `service/libcamera-webcam.py` 的 `--warm-seconds` | 2.0 s | 重新接管时用上次收敛的增益起帧，消掉 AE 冷启动的泵动（0 = 关闭） |
| 释放时刷黑 | 同上 `--blank/--no-blank` | 开 | 把 loopback 缓冲池涂黑，新消费者不会先看到上一轮的旧画面 |
| 消费者检测 | 同上 `--rescan` / `--poll` | 2.0 s / 0.2 s | 正常靠 inotify 事件唤醒，`--rescan` 只是兜底重扫；`--poll` 是 inotify 不可用时的退路 |

**启动期明暗跳变**（实测，复现命令 `python3 tools/lum-ctrl-probe.py /dev/video0 /dev/v4l-subdev4 150`，它同时记逐帧亮度和传感器的 exposure/gain/vblank）：
消费者断开 3 秒后服务会释放传感器，下次接管的瞬间 softisp 的 Agc 从零开始收敛——曝光钉在满快门 4382 行，只剩模拟增益一个执行器，于是增益在 0..240 之间来回过冲
（实测一条曲线：70→240→15→240→81），输出亮度约 4 秒内泵动 3~4 次、单帧最大跳变 ±71~±91/255。消费者一直连着不触发释放时完全平稳（增益 88~90、亮度 139.4~139.9）。
机制在 `src/ipa/libipa/agc_mean_luminance.cpp`：`kNumStartupFrames = 10` 允许启动前 10 帧全速大幅改曝光，而 `hi847.yaml` 没写 `AeConstraintMode`，
走的是代码默认那条"直方图最高 2% 不低于 0.5"的**下限**约束——只有下限，过冲时没人拦。
（试过在 yaml 里补一条 `upper: yTarget 0.85`，实测单帧跳变反而放大到 ±115，约束语义要重标定，不是随手加一行，已回退。）
现在的做法在喂流服务里：`release()` 时把传感器当前增益码记下来，`acquire()` 时先按 `gain = 1 + code/60`（换算见 `libcamera/0001-...-helper.patch`）
以手动增益起帧，2 秒后交还 AE——libcamera 规定"手动切回自动时以应用给的值作起点"，所以 AE 接手时已在正确位置。
实测同一次接管：增益全程 120 不动，亮度 140.8→145→148→151→153.5 单调收敛，除"陈旧缓冲帧→真帧"那一次 −14.5 之外单帧跳变 ≤ ±3，AE 接手后只微调曝光 4382→4140。
残留：开机后**第一次**接管没有历史增益可用，仍会走完一次 AE 收敛（约 4 秒）；要消掉它可以把增益码持久化到 `/var/lib/`，跨重启复用。

改完 `hi847.yaml` 或 `libcamera-webcam.py` 后：

```sh
sudo install -m 644 tuning/hi847.yaml /usr/local/share/libcamera/ipa/softisp/hi847.yaml
sudo systemctl restart hi847-libcamera-webcam.service
```

复测：`sudo sh tools/tune-sweep.sh <CCM> <AE目标>`、`sh tools/gamma-sweep.sh <gamma> <contrast>`、`sudo sh tools/target-sweep.sh <目标...>`、`sh tools/eq-mode-ab-test.sh`。

---

## 8. 故障恢复

**apt 升级换了内核（`uname -r` 变了）之后整套失效**。一次内核升级会同时冲掉三样东西：

- `/lib/modules/<新内核>/updates/` 整个不存在——第 2 步的 `hi847.ko`/`ipu-bridge.ko` 没装，DKMS 的 `v4l2loopback`/`ipu6-drivers` 也没重建（`/etc/kernel/postinst.d/dkms` 跑的那一刻 `linux-headers-<新内核>` 还没装上，无处可编）。`dkms status` 只列出旧内核、`modinfo hi847` 报 Module not found 就是这个状态。
- 新内核的 initrd 由 `update-initramfs` 重新生成，里面没有覆盖表：`lsinitramfs /boot/initrd.img-$(uname -r) | grep dsdt.aml` 输出为空即可确认（第 3 步末尾的警告）。
- 第 5.4 步渲染进单元文件的绝对路径失效（目录改过名的话），表现为服务一直 `activating (auto-restart)`、`status=2`。

恢复按编号重跑即可，第 4 步的 libcamera 装在 `/usr/local` 与内核无关、不用重来：

```sh
sudo sh install.sh 1        # 补 linux-headers-$(uname -r)，否则第 2 步和 DKMS 都编不了
sudo sh install.sh 2        # 含 dkms autoinstall -k $(uname -r)
sudo sh install.sh 3        # 重新生成 initrd 并注入覆盖表
sudo sh install.sh 5        # 重渲染 systemd 单元
sudo reboot
```

**必须重启**，本节后面"运行中重加载传感器模块"那套热加载只能换模块、救不了 initrd；而且不重启时 PipeWire 的摄像头节点还挂在失效的 device 实例上，`sh tools/pipewire-e2e.sh` 会一个像素都拿不到（实测：热加载后 e2e 失败，重启后同一条命令取到 1280x720 帧、LED 随取流亮起）。重启后 `sudo dmesg | grep "Table Upgrade"` 必须是 `override [DSDT-XMCC  -XMCC2115]`；`hi847` 那行前面几条 `failed to get HW configuration: -517` 是设计好的 `-EPROBE_DEFER` 在等 ipu-bridge，不是错误。

**接管后先冒出一帧旧画面，再黑约 0.7 秒才出图**（复现：先断开所有消费者等 `release()`，再 `python3 tools/lum-ctrl-probe.py /dev/video0 /dev/v4l-subdev4 12 接管`，看第 0 帧的 `t=0.00`、hash 与亮度）。两件事要分开看：

- **旧画面**：`release()` 只把 `libcamerasrc` 打到 READY，`v4l2sink` 仍占着写端——这是第 5.2 步选 `exclusive_caps=0` 的必然代价（写端在，PipeWire 的节点和格式才不会被摘掉）。内核 loopback 环形缓冲里留着上一轮最后一帧，新读端第一个 `dqbuf` 就是它，**年龄等于距上次用相机的时间**（实测那帧亮度 154/255，正是上次会话收敛后的画面）。现在 `release()` 以**服务自己的进程**把缓冲池涂黑（YUYV 黑 = Y16/U128/V128，实测涂到 3 个缓冲），之后新消费者首帧亮度恒为 16.0。必须在本进程做：换成外部 helper 会被 `consumer_present()` 当成消费者、把相机重新点亮。
- **约 0.6 秒空洞**：时间线是 `打开读端 → 0.00s 拿到黑帧 → 0.63s 第一帧真画面`。这 0.63 s 里 libcamera/传感器上电占大头（隐私 LED 亮起 = `acquire()` 走完，到首帧只差 0.13 s），再往下压空间有限。
  检测消费者**不能定时轮询**：root 下全盘 `/proc/*/[pid]/fd` 扫描一次约 10 ms，0.5 s 轮询实测常驻 **6.9% 单核**（0.2 s 更糟），拿整机空闲换一个功能的响应速度不值得。现在改成 inotify 监视 `/dev`、按节点名过滤 `OPEN/CLOSE_*`，睡着等事件、**醒来就重算一次消费者**，`--rescan`（默认 2 s）只是兜底重扫：实测空闲 **0.93% 单核**，接管延迟也从 0.70~0.78 s 降到 0.63 s。`/dev` 是 devtmpfs，实测收得到 `video0` 的 `IN_OPEN`/`IN_CLOSE_*`；同目录还有 `iio:device*`、`null` 之类的噪声打开，按名字过滤掉不提前唤醒。
  **踩过的坑**：把"被事件唤醒"和"睡到兜底时刻"当成同一件事——醒来必须照样重算消费者，否则早醒等于白醒，实测接管延迟反而涨到 2.97 s、LED 熄灭拖到 9.2 s。

试过但不可行的"空闲期间持续输出黑场"：① 另起 `videotestsrc ! v4l2sink` 当第二个写端 → `Internal data stream error`（设备已有写端）；② 主管线里加 `input-selector` 切黑场/相机分支 → 未激活分支的 pad 不协商，`set_state(PLAYING)` 卡在 async 出不来（`active-pad` 属性本身可用，问题在 preroll）。所以退成"释放时一次性涂黑缓冲池"。

**开机后相机完全不可用、`/dev/media0` 不存在、服务日志反复"建管线失败"**：IPU6 向 CSE 申请固件所有权的偶发时序失败（`dmesg` 里 `CSE authenticate_run failed` → `FW authentication failed (-5)`，驱动返回 `-EIO` 而非 `-EPROBE_DEFER` 就永久放弃）。不用重启：

```sh
sudo modprobe -r intel_ipu6_isys intel_ipu6_psys intel_ipu6 && sudo modprobe intel_ipu6
sudo dmesg | tail            # 应出现 CSE authenticate_run done
```

喂流服务已内置同样的自愈（`service/libcamera-webcam.py: media_ready()`，90 秒冷却）。

**手动测采集前**先释放设备占用：

```sh
systemctl --user stop pipewire wireplumber pipewire.socket   # 测完 start 回去
```

**运行中重加载传感器模块**（改了 `kernel/hi847.c` 之后）：

```sh
sudo systemctl stop hi847-libcamera-webcam.service
sudo systemctl --user stop wireplumber pipewire            # 否则 /dev/media0 被占住，模块卸不掉
sudo make -C kernel KDIR=/lib/modules/$(uname -r)/build
sudo cp kernel/*.ko /lib/modules/$(uname -r)/updates/local-hi847/ && sudo depmod -a
sudo modprobe -r intel_ipu6_isys hi847 && sudo modprobe hi847 && sudo modprobe intel_ipu6_isys
sudo systemctl start hi847-libcamera-webcam.service
```

**换回自研 ISP**（不依赖 libcamera，作为对照或备用）：

```sh
sudo systemctl disable --now hi847-libcamera-webcam.service
sudo systemctl enable --now hi847-webcam.service
```

---

## 9. 卸载

```sh
sudo systemctl disable --now hi847-libcamera-webcam.service
sudo rm -f /etc/systemd/system/hi847-libcamera-webcam.service /etc/systemd/system/hi847-webcam.service
sudo rm -f /etc/modprobe.d/v4l2loopback-hi847.conf /etc/modules-load.d/v4l2loopback.conf
sudo rm -f /usr/local/share/libcamera/ipa/softisp/hi847.yaml \
           /etc/xdg/wireplumber/wireplumber.conf.d/10-disable-libcamera-camera.conf
sudo ninja -C build/libcamera/build uninstall
sudo rm -rf /lib/modules/$(uname -r)/updates/local-hi847 && sudo depmod -a
sudo cp /boot/initrd.img-$(uname -r).bak-nodscfguard /boot/initrd.img-$(uname -r)
sudo apt-get remove -y v4l2loopback-dkms
```

诊断依据、被排除的路线与逐项实测数据见 `/home/carl/camera-fix/摄像头诊断报告.md`。
