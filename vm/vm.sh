#!/bin/bash
# vm.sh — control the sleepwake test VM.
#   up | suspend | resume | status | down | console | ssh
# suspend/resume use the QEMU monitor socket (stop/cont): the whole guest is
# paused, which is what "suspend and resume on command" means here.
# `savevm`/`loadvm` remain the documented alternative (vm/README.md).
set -euo pipefail
cd "$(dirname "$0")"

MON=monitor.sock
PIDFILE=vm.pid
IMG=${VM_IMAGE:-debian.qcow2}
MEM=2048
HOSTPORT=2222

monitor() {  # monitor() <command> — send to the QEMU monitor, print reply
  local cmd="$1"
  [ -S "$MON" ] || { echo "monitor socket $MON not present (VM down?)" >&2; return 1; }
  sudo python3 - "$MON" "$cmd" <<'PY'
import socket, sys, time
path, cmd = sys.argv[1], sys.argv[2]
s = socket.socket(socket.AF_UNIX)
s.connect(path)
s.sendall((cmd + "\n").encode())
time.sleep(0.3)
try:
    print(s.recv(65536).decode(errors="replace").strip())
except OSError:
    pass
PY
}

case "${1:-}" in
  up)
    [ -f "$IMG" ] || { echo "run ./make-vm.sh first" >&2; exit 1; }
    if [ "${DRY_RUN:-0}" = 1 ]; then
      echo "DRY-RUN: would start qemu-system-x86_64 -enable-kvm -m $MEM -smp 2 \
-drive $IMG -drive seed.img -netdev user,hostfwd=tcp:127.0.0.1:${HOSTPORT}-:22 \
-monitor unix:$MON -daemonize"
      exit 0
    fi
    rm -f "$MON" "$PIDFILE"
    sudo qemu-system-x86_64 -enable-kvm -m "$MEM" -smp 2 \
      -drive file="$IMG",if=virtio,format=qcow2 \
      -drive file=seed.img,if=virtio,format=raw \
      -netdev user,id=n0,hostfwd=tcp:127.0.0.1:${HOSTPORT}-:22 \
      -device virtio-net-pci,netdev=n0 \
      -monitor unix:"$MON",server,nowait \
      -pidfile "$PIDFILE" \
      -daemonize \
      -display none
    echo "VM up (pid $(sudo cat "$PIDFILE"), ssh -p ${HOSTPORT} don@127.0.0.1)"
    ;;
  suspend)
    [ "${DRY_RUN:-0}" = 1 ] && { echo "DRY-RUN: would send 'stop' to $MON"; exit 0; }
    monitor "stop"
    echo "VM suspended (guest paused via monitor 'stop')"
    ;;
  resume)
    [ "${DRY_RUN:-0}" = 1 ] && { echo "DRY-RUN: would send 'cont' to $MON"; exit 0; }
    monitor "cont"
    echo "VM resumed (monitor 'cont')"
    ;;
  status)
    if [ -f "$PIDFILE" ] && sudo kill -0 "$(sudo cat "$PIDFILE")" 2>/dev/null; then
      echo "running (pid $(sudo cat "$PIDFILE"))"
      monitor "info status" || true
    elif [ -S "$MON" ]; then
      # pidfile missing but the monitor socket answers: qemu is still up
      echo "running (no pidfile; monitor socket present)"
      monitor "info status" || true
    else
      echo "down"
    fi
    ;;
  down)
    if [ -f "$PIDFILE" ]; then
      sudo kill "$(sudo cat "$PIDFILE")" 2>/dev/null || true
      rm -f "$PIDFILE" "$MON"
      echo "VM stopped"
    elif [ -S "$MON" ]; then
      sudo pkill -f "qemu-system-x86_64.*monitor.sock" 2>/dev/null || true
      rm -f "$MON"
      echo "VM stopped (no pidfile; killed via monitor-socket match)"
    else
      echo "VM not running"
    fi
    ;;
  console)
    sudo cat "$MON"
    ;;
  ssh)
    exec ssh -p "$HOSTPORT" -o StrictHostKeyChecking=accept-new don@127.0.0.1
    ;;
  *)
    echo "usage: vm.sh up|suspend|resume|status|down|console|ssh" >&2
    exit 2
    ;;
esac