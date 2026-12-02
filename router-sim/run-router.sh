#!/bin/sh
# Boots one OpenWrt router in QEMU.
#  - The disk is copied to a writable volume, so the image stays read-only.
#  - User-mode networking with restrict=on: the router cannot reach anything
#    outside this pod. Only its SSH port is forwarded, as pod port 2222.
#  - Uses KVM if /dev/kvm is available, otherwise software emulation.
set -eu
mkdir -p /run/router
cp /opt/openwrt/disk.img /run/router/disk.img
# Software emulation keeps a cache of translated code; QEMU lets it grow to
# about 1 GiB by default, which exceeds the pod's memory limit. Cap it.
ACCEL=tcg,tb-size=64
if [ -w /dev/kvm ]; then ACCEL=kvm; fi
echo "router ${ROUTER_ID:-?}: starting OpenWrt with accel=$ACCEL"
exec qemu-system-x86_64 \
  -accel "$ACCEL" -m 192 -smp 1 -nographic -no-user-config -nodefaults \
  -serial stdio \
  -drive file=/run/router/disk.img,format=raw,if=virtio \
  -netdev user,id=lan,net=192.168.1.0/24,host=192.168.1.2,dhcpstart=192.168.1.100,restrict=on,hostfwd=tcp::2222-192.168.1.1:22 \
  -device virtio-net-pci,netdev=lan
