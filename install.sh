#!/bin/sh
# 按 README.md 的步骤安装。
#   sudo sh install.sh        顺序执行 1..6（已完成的步骤自动跳过）
#   sudo sh install.sh 4      只执行第 4 步
# 步骤：1 依赖  2 内核模块  3 DSDT 覆盖  4 libcamera  5 运行时配置  6 验证
set -e

PREFIX="$(cd "$(dirname "$0")" && pwd)"
KREL=$(uname -r)
[ "$(id -u)" = 0 ] || { echo "请用 sudo 运行"; exit 1; }

step=${1:-all}
run() { [ "$step" = all ] || [ "$step" = "$1" ]; }

# ---------------------------------------------------------------- 1 依赖
if run 1; then
	echo "== 1/6 依赖 =="
	apt-get update
	apt-get install -y build-essential "linux-headers-$KREL" kmod \
		acpica-tools cpio zstd \
		v4l2loopback-dkms v4l-utils i2c-tools \
		meson ninja-build pkg-config git python3-pyelftools \
		libglib2.0-dev libgnutls28-dev libevent-dev libcap-dev \
		libdrm-dev libgbm-dev libegl-dev libgles-dev \
		python3-jinja2 python3-ply python3-yaml \
		gstreamer1.0-tools gstreamer1.0-plugins-base gstreamer1.0-plugins-good \
		gstreamer1.0-plugins-bad libgstreamer1.0-dev libgstreamer-plugins-base1.0-dev \
		python3 python3-gi gir1.2-gst-plugins-base-1.0 python3-numpy python3-opencv
fi

# ---------------------------------------------------------- 2 两个内核模块
if run 2; then
	echo "== 2/6 内核模块（hi847 + ipu-bridge + DKMS 模块）=="
	[ -e "/lib/modules/$KREL/build" ] || { echo "缺 linux-headers-$KREL，先跑：sudo sh install.sh 1"; exit 1; }
	# v4l2loopback / ipu6-drivers 是 DKMS 模块：内核升级时 /etc/kernel/postinst.d/dkms
	# 跑的那一刻 linux-headers-<新内核> 还没装上，所以不会为新内核重建，这里手动补一次。
	dkms autoinstall -k "$KREL" || echo "dkms autoinstall 未成功，用 dkms status 核对"
	make -C "$PREFIX/kernel" KDIR="/lib/modules/$KREL/build"
	mkdir -p "/lib/modules/$KREL/updates/local-hi847"
	cp "$PREFIX/kernel/hi847.ko" "$PREFIX/kernel/ipu-bridge.ko" \
	   "/lib/modules/$KREL/updates/local-hi847/"
	depmod -a
	# 6.12.113 起 Debian 内核自带 in-tree ipu-bridge.ko.xz，必须确认解析到的是补丁版
	for m in hi847 ipu_bridge; do
		p=$(modinfo -n "$m" || true)
		case "$p" in
			*"/updates/local-hi847/") echo "  $m -> $p";;
			*) echo "  $m 解析到 ${p:-未找到}，没有压过内核自带模块"; exit 1;;
		esac
	done
	echo "已安装到 /lib/modules/$KREL/updates/local-hi847/（运行中重加载见 README 第 8 步）"
fi

# ------------------------------------------------------------ 3 DSDT 覆盖
if run 3; then
	echo "== 3/6 DSDT 覆盖 =="
	mkdir -p "$PREFIX/acpi"
	if [ ! -f "$PREFIX/acpi/dsdt.dat" ]; then
		(cd "$PREFIX/acpi" && acpidump -b -n DSDT)	# 产出 acpi/dsdt.dat（此版本 acpidump 没有 -t 选项）
	fi
	python3 "$PREFIX/acpi/make-dsdt-override.py"
	if lsinitramfs "/boot/initrd.img-$KREL" | grep -q "kernel/firmware/acpi/dsdt.aml"; then
		echo "initrd 里已有覆盖表，跳过注入"
	else
		cp -a "/boot/initrd.img-$KREL" "/boot/initrd.img-$KREL.bak-nodscfguard"
		update-initramfs -u -k "$KREL"
		python3 "$PREFIX/acpi/inject-dsdt.py" "/boot/initrd.img-$KREL"
	fi
	echo "完成后需重启；重启后 dmesg 应出现 'Table Upgrade: override [...DSDT...]'"
fi

# ------------------------------------------------------------- 4 libcamera
if run 4; then
	echo "== 4/6 libcamera master + hi847 helper 补丁 =="
	SO=/usr/local/lib/x86_64-linux-gnu/libcamera.so.0.7
	BUILD="$PREFIX/build/libcamera"
	if [ -e "$SO" ] && [ "$1" != 4 ]; then
		echo "已安装（$SO），跳过。要重装请显式执行：sudo sh install.sh 4"
	else
		mkdir -p "$PREFIX/build"
		if [ ! -d "$BUILD/.git" ]; then
			git clone https://github.com/libcamera-org/libcamera.git "$BUILD"
		fi
		git -C "$BUILD" fetch origin 0f0450158f4eaa37de633520822a9c4a1c25c5ea
		git -C "$BUILD" checkout -f 0f0450158f4eaa37de633520822a9c4a1c25c5ea
		git -C "$BUILD" apply --check "$PREFIX/libcamera/0001-ipa-libipa-add-hi847-camera-sensor-helper.patch" \
			|| echo "补丁可能已应用过，继续"
		git -C "$BUILD" apply "$PREFIX/libcamera/0001-ipa-libipa-add-hi847-camera-sensor-helper.patch" || true
		meson setup "$BUILD/build" "$BUILD" --buildtype=release \
			-Dpipelines=simple -Dipas=softisp -Dgstreamer=enabled \
			-Dtest=false -Ddoc=disabled -Dtools=all
		ninja -C "$BUILD/build" -j"$(nproc)"
		ninja -C "$BUILD/build" install
		rm -f /root/.cache/gstreamer-1.0/registry.*.bin \
		      "$HOME/.cache/gstreamer-1.0/registry.*.bin" 2>/dev/null || true
	fi
fi

# ----------------------------------------------------------- 5 运行时配置
if run 5; then
	echo "== 5/6 运行时配置 =="
	install -m 644 "$PREFIX/tuning/hi847.yaml" \
		/usr/local/share/libcamera/ipa/softisp/hi847.yaml

	echo v4l2loopback > /etc/modules-load.d/v4l2loopback.conf
	install -m 644 "$PREFIX/service/v4l2loopback-hi847.conf" /etc/modprobe.d/

	mkdir -p /etc/xdg/wireplumber/wireplumber.conf.d
	install -m 644 "$PREFIX/service/10-disable-libcamera-camera.conf" \
		/etc/xdg/wireplumber/wireplumber.conf.d/

	chmod +x "$PREFIX/service/start-libcamera-webcam.sh" "$PREFIX/service/libcamera-webcam.py"
	chmod +x "$PREFIX/fallback/start-webcam.sh" "$PREFIX/tools/"*.sh 2>/dev/null || true

	for u in service/hi847-libcamera-webcam.service fallback/hi847-webcam.service; do
		name=$(basename "$u")
		sed "s|@PREFIX@|$PREFIX|g" "$PREFIX/$u" > "/etc/systemd/system/$name"
	done
	systemctl daemon-reload
	systemctl disable --now hi847-webcam.service 2>/dev/null || true
	systemctl enable --now hi847-libcamera-webcam.service
fi

# ---------------------------------------------------------------- 6 验证
if run 6; then
	echo "== 6/6 验证 =="
	sleep 8
	echo "服务: $(systemctl is-active hi847-libcamera-webcam.service) / 开机自启: $(systemctl is-enabled hi847-libcamera-webcam.service)"
	echo "/dev/media0: $(ls /dev/media0 2>&1)"
	DEV=$(v4l2-ctl --list-devices 2>/dev/null | grep -A1 'Hi847 Webcam' | tail -1 | tr -d ' \t')
	echo "loopback: ${DEV:-未找到}"
	echo "空闲 LED=$(cat /sys/class/leds/HYV0847_00::privacy_led/brightness)"
	[ -n "$DEV" ] && python3 "$PREFIX/tools/lb-probe.py" "$DEV" 1280 720 90 /tmp/hi847-verify.png
	sleep 5
	echo "释放后 LED=$(cat /sys/class/leds/HYV0847_00::privacy_led/brightness)"
	# PipeWire 测试必须以桌面用户身份跑（root 连不上会话总线）
if [ -n "${SUDO_USER:-}" ]; then
    runuser -u "$SUDO_USER" -- env XDG_RUNTIME_DIR="/run/user/$(id -u "$SUDO_USER")" \
        sh "$PREFIX/tools/pipewire-e2e.sh" "$DEV" 2>&1 | grep -aE "节点 id|LED=|亮度均值|一个像素"
fi
fi

echo "完成。"
