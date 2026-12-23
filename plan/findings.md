# findings — sleepwake-rework

## Source repo (`~/projects/sleepwake`, v2.0.13)
- Single stdlib-only script `sleepwake.py` (~75 KB), plus `tests/` (79 tests,
  95% coverage — reviewer verified 79 collected/passed), `hermes-plugin/…`,
  `pyproject.toml`.
- Config defaults live in `DEFAULTS` dict (line ~52): interval_s 900,
  idle_timeout_s 600, settle_s 8, alarm_margin_s 180, hold_file,
  request_file `/run/sleepwake/control`, wake_reply_file, suspend_method
  systemd|direct, nvidia_sleep_hook, local_session_blocks True,
  remote_connection_blocks False.
- Wake flag: `flag.provider` ntfy|telegram; telegram path uses Bot API
  `getWebhookInfo` pending_update_count + gateway.log byte offset
  (`telegram_inbound_after_offset`).
- Busy signals in `work_blocking()`/`activity()`: hold file, Hermes turn
  (`gateway_state.json` active_agents), cron job running, local graphical
  session; `remote_connection_blocks` counts open SSH/Tailscale conns
  (`/proc/net/tcp` decoding helpers already exist — reusable for the listener).
- Subcommands: install, uninstall, daemon, status, check, simulate, flag.
- Git history shows active maintenance (2.0.6–2.0.13 fixes: systemd stall
  nudges, UTC log offsets, docker bind-mount dirs).

## Environment
- `/dev/kvm` exists → KVM available.
- `qemu-system-x86_64`, `qemu-img`, `virt-install` NOT installed → Phase 4
  needs `apt install qemu-system-x86 qemu-utils` first.
- Python 3.14 venv in source repo; pytest+coverage available there.

## Design notes
- SSH listener: thread inside the daemon (loop is single-threaded poll);
  wake-flag mechanism = dedicated local flag file (`ssh_listen.flag_file`)
  that `check()` honors + hold file for the awake-hold; tests assert against
  those two files; no `request_file` write (that means suspend). **Enabled by
  default** (user decision, overrides reviewer's disabled-by-default). Reuse
  existing hold-file busy-signal path.
- VM: QEMU monitor `stop`/`cont` approved as suspend/resume on command
  (reviewer decision); `savevm` documented alternative.
