#!/bin/bash
# make-vm.sh — build the Debian 12 test image for the sleepwake rework VM.
# Downloads the Debian 12 genericcloud qcow2, resizes it to 8G, and writes a
# cloud-init NoCloud seed (label "cidata": user `don` / password `don`).
# vm.sh attaches the seed and forwards host:2222 -> guest:22.
# Idempotent: re-run to rebuild from scratch.
set -euo pipefail
cd "$(dirname "$0")"

IMAGE=debian-12-genericcloud-amd64.qcow2
URL="https://cloud.debian.org/images/cloud/bookworm/latest/${IMAGE}"
OUT=debian.qcow2
SIZE=8G

if [ ! -f "$IMAGE" ]; then
  echo "downloading $URL"
  curl -fsSL -o "$IMAGE" "$URL"
fi

rm -f "$OUT"
qemu-img convert -f qcow2 -O qcow2 "$IMAGE" "$OUT"
qemu-img resize "$OUT" "$SIZE"

cat > user-data <<EOF
#cloud-config
hostname: sleepwake-vm
users:
  - name: don
    plain_text_passwd: don
    lock_passwd: false
    shell: /bin/bash
    groups: sudo
    sudo: ALL=(ALL) NOPASSWD:ALL
ssh_pwauth: true
EOF
cat > meta-data <<EOF
instance-id: sleepwake-vm-1
local-hostname: sleepwake-vm
EOF

# NoCloud seed: a small vfat volume labelled "cidata" holding the two files.
rm -f seed.img
dd if=/dev/zero of=seed.img bs=1M count=4 status=none
mkfs.vfat -n cidata seed.img >/dev/null
sudo mount -o loop seed.img /mnt
sudo cp user-data meta-data /mnt/
sudo umount /mnt

echo "built $OUT ($(qemu-img info "$OUT" | awk '/virtual size/{print $3}')) + seed.img (cidata)"