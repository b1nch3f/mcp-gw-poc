# OpenWrt router simulator: OpenWrt x86-64 in QEMU.
#   buildctl ... --local context=. --local dockerfile=. --output type=image,name=docker.io/local/router-sim:dev
ARG OPENWRT_VERSION=25.12.6
ARG OPENWRT_SHA256=f8538784d0288b4133a99ac2a68443e4922ffde6343e80df56a5882364b9d499

FROM docker.io/library/debian:trixie-slim AS image
ARG OPENWRT_VERSION
ARG OPENWRT_SHA256
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl e2fsprogs fdisk gzip \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /work
RUN curl -fsSLo openwrt.img.gz \
      "https://downloads.openwrt.org/releases/${OPENWRT_VERSION}/targets/x86/64/openwrt-${OPENWRT_VERSION}-x86-64-generic-ext4-combined.img.gz" \
 && echo "${OPENWRT_SHA256}  openwrt.img.gz" | sha256sum -c - \
 && (gunzip -c openwrt.img.gz > disk.img || [ $? -eq 2 ])  # OpenWrt images have trailing padding
COPY dev-keys/driver_ed25519.pub authorized_keys
COPY 99-poc-router 99-poc-router
# Write the driver's key and first-boot settings into the root file system
# (partition 2) with debugfs, without mounting anything.
RUN set -eux; \
    start=$(sfdisk -d disk.img | awk -F'[=,]' '/disk.img2/ {gsub(/ /,"",$2); print $2}'); \
    size=$(sfdisk -d disk.img | awk -F'[=,]' '/disk.img2/ {gsub(/ /,"",$4); print $4}'); \
    dd if=disk.img of=rootfs.img bs=512 skip="$start" count="$size" status=none; \
    printf '%s\n' \
      'mkdir /etc/dropbear' \
      'write authorized_keys /etc/dropbear/authorized_keys' \
      'sif /etc/dropbear/authorized_keys mode 0100600' \
      'write 99-poc-router /etc/uci-defaults/99-poc-router' \
      'sif /etc/uci-defaults/99-poc-router mode 0100755' > cmds; \
    debugfs -w -f cmds rootfs.img; \
    debugfs -R 'stat /etc/dropbear/authorized_keys' rootfs.img | head -3; \
    dd if=rootfs.img of=disk.img bs=512 seek="$start" conv=notrunc status=none

FROM docker.io/library/alpine:3.24.4
RUN apk add --no-cache qemu-system-x86_64 \
 && adduser -D -H -u 10001 router
COPY --from=image /work/disk.img /opt/openwrt/disk.img
COPY run-router.sh /usr/local/bin/run-router
USER 10001
EXPOSE 2222
ENTRYPOINT ["/usr/local/bin/run-router"]
