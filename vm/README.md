# sleepwake test VM

QEMU/KVM Debian 12 guest for testing the sleepwake rework end-to-end
(suspend/resume on command, SSH wake path).

## Build

    ./make-vm.sh        # downloads Debian 12 genericcloud (~450 MB),
                        # resizes to 8G, writes seed.img (cidata: user
                        # `don`, password `don`)

## Control

    ./vm.sh up          # boot (KVM, 2G RAM, host 127.0.0.1:2222 -> guest 22)
    ./vm.sh suspend     # pause the whole guest (QEMU monitor `stop`)
    ./vm.sh resume      # unpause (monitor `cont`)
    ./vm.sh status      # pid + monitor status
    ./vm.sh down        # kill
    ./vm.sh console     # attach to the QEMU monitor
    ./vm.sh ssh         # ssh don@127.0.0.1 -p 2222

`suspend`/`resume` pause the entire guest via the QEMU monitor — that is the
approved "suspend and resume on command" semantics (reviewer decision
2026-12-22). Alternative that also saves RAM to disk: send `savevm name` /
`loadvm name` on the monitor socket (`vm/monitor.sock`).

Note: `vm.sh up` runs qemu under sudo, so `vm.pid` and `monitor.sock` are
root-owned. `vm.sh` handles both with sudo (status/down/monitor), but if you
start qemu manually without sudo, manage the socket with sudo too — or chown
them to your user first. `status`/`down` fall back to probing/killing via the
monitor socket when the pidfile is missing.

## Testing sleepwake inside the guest

    ./vm.sh ssh
    # inside: copy sleepwake.py over, run it with short timings:
    python3 sleepwake.py daemon --dry-run   # or install with a small interval

The host-side SSH-listen wake path can be exercised from inside the guest:
`nc 127.0.0.1 2222` on the host opens a connection that the daemon's listener
counts as active (hold file set) — see ../README.md.

## Smoke test (no KVM needed)

    ./smoke.sh          # DRY_RUN mode: exercises up/suspend/resume/status/down