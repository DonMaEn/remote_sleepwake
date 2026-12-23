#!/bin/bash
# make-vm.sh — build the Debian 12 test image for the sleepwake rework VM.
# Downloads the Debian 12 genericcloud qcow2, resizes it to 8G, and writes a
# cloud-init NoCloud seed (label "cidata": user `don` / password `don`).
# vm.sh attaches the seed and forwards host:2222 -> guest:22.
# Idempotent: re-run to rebuild from scratch.
set -euo pipefail
cd "$(dirname "$0")"

DISTRO="${DISTRO:-debian}"
case "$DISTRO" in
  debian)
    IMAGE=debian-12-genericcloud-amd64.qcow2
    URL="https://cloud.debian.org/images/cloud/bookworm/latest/${IMAGE}"
    OUT=debian.qcow2 ;;
  arch)
    IMAGE=Arch-Linux-x86_64-cloudimg-20261215.640028.qcow2
    URL="https://geo.mirror.pkgbuild.com/images/v20261215.640028/${IMAGE}"
    OUT=arch.qcow2 ;;
  alpine)
    IMAGE=alpine-3.22.6-x86_64-bios-cloudinit-r0.qcow2
    URL="https://dl-cdn.alpinelinux.org/alpine/v3.22/releases/cloud/${IMAGE}"
    OUT=alpine.qcow2 ;;
  *) echo "unknown DISTRO=$DISTRO (debian|arch|alpine)" >&2; exit 2 ;;
esac
SIZE=8G

if [ ! -f "$IMAGE" ]; then
  echo "downloading $URL"
  curl -fsSL -o "$IMAGE" "$URL"
fi

rm -f "$OUT"
qemu-img convert -f qcow2 -O qcow2 "$IMAGE" "$OUT"
qemu-img resize "$OUT" "$SIZE"

cat > user-data <<'UEOF'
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
write_files:
  - path: /etc/systemd/sleep.conf.d/nosuspend.conf
    content: |
      [Sleep]
      AllowSuspend=no
      AllowSuspendThenHibernate=no
      AllowHybridSleep=no
runcmd:
  - |
    exec > /var/log/val.log 2>&1
    echo "=== START $(date) ==="
    command -v apk >/dev/null 2>&1 && apk add --no-cache curl sudo systemd
    command -v apk >/dev/null 2>&1 && echo 'root ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/root && chmod 440 /etc/sudoers.d/root
    sudo systemctl enable --now sshd >/dev/null 2>&1
    cd /home/don
    curl -fsS http://10.0.2.2:8000/sleepwake.py -o sleepwake.py
    curl -fsS http://10.0.2.2:8000/tests.tgz -o tests.tgz && tar xzf tests.tgz
    curl -fsS http://10.0.2.2:8000/tg.env -o tg.env && . ./tg.env
    sudo python3 -c "import json;json.dump({'telegram':{'token':'guest-test-token','chat_id':''}},open('/etc/sleepwake.json','w'))"
    (sudo apt-get install -y python3-pytest || sudo pacman -S --noconfirm python-pytest || sudo apk add pytest) >/dev/null 2>&1
    echo "=== PYTEST ==="
    SUDO_USER=don python3 -m pytest tests/ -q 2>&1 | tail -3
    echo "=== INSTALL (chat_id empty -> no real telegram send) ==="
    sudo mkdir -p /home/don/.hermes/logs /home/don/.hermes/cron && echo '{"jobs": []}' | sudo tee /home/don/.hermes/cron/jobs.json >/dev/null
    sudo env SUDO_USER=don HOME=/home/don python3 sleepwake.py install --flag-provider telegram --telegram-token guest-test-token --telegram-chat 0 --interval-s 999999 --idle-timeout-s 999999 --settle-s 3 --poll-s 2 --no-fix-nvidia 2>&1 | tail -2
    sudo python3 -c "import json;p='/etc/sleepwake.json';c=json.load(open(p));c['telegram']['chat_id']='';c['alarm_margin_s']=5;c['boot_grace_s']=600;json.dump(c,open(p,'w'))"
    sudo systemctl restart sleepwake >/dev/null 2>&1 || true
    sleep 3
    echo "=== TELEGRAM FLAG VIA GATEWAY.LOG (local, no outbound) ==="
    for i in $(seq 1 12); do echo "$(date) gateway: inbound message: wake-up platform=telegram" | sudo tee -a /home/don/.hermes/logs/gateway.log >/dev/null; sleep 2; done
    sudo journalctl -u sleepwake -n 6 --no-pager 2>&1 | tail -6
    echo "=== SSH-LISTEN CYCLE (local flag) ==="
    python3 -c "import socket;s=socket.create_connection(('127.0.0.1',2222),3);print('connected');s.close()" 2>&1
    sleep 2
    echo "=== UNINSTALL ==="
    sudo python3 sleepwake.py uninstall 2>&1 | tail -2
    echo "=== LEFTOVER CHECK ==="
    sudo ls -la /etc/sleepwake.json /var/lib/sleepwake /run/sleepwake 2>&1
    echo "=== DONE $(date) ==="
    cat /var/log/val.log > /dev/ttyS0 2>&1
UEOF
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