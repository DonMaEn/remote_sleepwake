# task_plan — sleepwake-rework

Goal: rework `~/projects/sleepwake` (v2.0.13, 79 tests, 95% coverage) into
`~/projects/sleepwake-rework`, preserving every current behavior, and add:

1. **SSH-listen wake path** — a listener that sets the wake flag and holds the
   machine awake while an SSH connection is active.
2. **QEMU/KVM Debian test VM** under `vm/` that the user can suspend and resume
   on command.

Constraints:
- Preserve: Telegram wake flag via hermes gateway (pending_update_count +
  gateway.log byte offset), Hermes cron catch-up (gateway ticker + tick
  fallback), interval suspend with RTC alarm (+ alarm margin), busy signals
  (hold file, Hermes turn, cron job, local session), systemd/direct suspend
  methods, wake-reply plugin, install/uninstall.
- Stdlib-only Python for the daemon (existing convention).
- Plan files live in `plan/` (this directory).

## Phases

### Phase 1: Scaffold the rework repo
- [x] `mkdir ~/projects/sleepwake-rework`, copy `sleepwake.py`, `README.md`,
      `pyproject.toml`, `tests/`, `hermes-plugin/`, `.gitignore` from
      `~/projects/sleepwake` (exclude `.venv`, `.coverage`, `__pycache__`,
      `.pytest_cache`).
- [x] `git init` + initial commit "sleepwake 2.0.13 baseline (rework start)".
- [x] Bump `VERSION` to `2.1.0-dev` marker in a later phase, not now.

Acceptance: files byte-identical to source except exclusions; git log has the
baseline commit.

### Phase 2: Baseline verification
- [x] Fresh `.venv` in the rework dir, `pip install pytest coverage`.
- [x] Run full suite: expect 79 green (reviewer verified: 79 collected, 79
      passed), same as source repo.
- [x] Run coverage: expect ~95% line coverage of `sleepwake.py`.

Acceptance: `pytest` green, coverage recorded in `progress.md`.

### Phase 3: SSH-listen wake path
Design (decided here, coder implements):
- [x] New config block `"ssh_listen": {"enabled": true, "port": 2222,
  "hold_file": "/run/sleepwake/ssh-hold", "flag_file": "/run/sleepwake/ssh-flag"}`
  — **enabled by default** (user decision 2026-12-22, overrides reviewer's
  disabled-by-default; disable via config).
- **Wake-flag mechanism (specified):** the Telegram flag is remote and can't
  be set locally, so the listener writes a **dedicated local flag file**
  (`ssh_listen.flag_file`, default `/run/sleepwake/ssh-flag`) that `check()`
  honors alongside the provider flag (flag TRUE → hold + "staying awake"
  path), and writes the hold file so an active connection blocks suspend like
  the existing hold file. No write to `request_file` (that would trigger
  suspend, not wake). **Tests assert against `flag_file` and `hold_file`.**
- Daemon spawns a listener **thread** when `ssh_listen.enabled`: binds the
  port, accepts connections. On accept: write the hold file and the local
  flag file. On disconnect (and when the last connection closes): clear both.
  Thread is daemonized; bind failure logs and disables (never kills the
  loop).
- Wire the hold file into the existing busy-signal check (`work_blocking`) so
  an active connection blocks suspend like the existing hold file.
- New subcommand `ssh-listen-test` (or fold into `simulate`): verify the
  listener sets/clears the hold on connect/disconnect without root.
- README section documenting the path and how it interacts with the existing
  `remote_connection_blocks` (that one counts *existing* SSH sessions; the new
  listener is its own wake path).

Acceptance: new unit tests (fake socket, connect → hold set, disconnect → hold
cleared, bind failure → loop survives); all old tests still pass; `simulate`
shows the hold behavior. — DONE: tests/test_ssh_listen.py (8 tests), suite
87 passed, coverage 95%, `ssh-listen-test` subcommand passes live. Note: the
ssh hold file is wired into `human_activity()` (where the main hold file is
checked and the daemon's busy gate lives) rather than `work_blocking()` —
`work_blocking` returns None whenever hermes is disabled, so it would never
fire there.

### Phase 4: QEMU/KVM Debian test VM under `vm/`
Prerequisite found: `/dev/kvm` exists but no `qemu-system-x86_64`/`qemu-img`
installed — plan includes `apt install qemu-system-x86 qemu-utils` (coder runs
it; note in findings).
- `vm/make-vm.sh` — download Debian 12 genericcloud qcow2, resize to 8G,
  inject a cloud-init/user-data seed (user `don`, ssh key or password, port
  fwd 2222→22), write `vm/debian.qcow2`.
- `vm/vm.sh` — commands: `up` (qemu-system-x86_64 -enable-kvm -m 2048, SSH
      port fwd, monitor socket at `vm/monitor.sock`), `suspend` (QEMU monitor
      `stop` — pauses the whole guest; **approved by reviewer**; `savevm` stays
      the documented alternative), `resume` (`cont`), `status`, `down`,
      `console`.
- `vm/README.md` — usage: suspend/resume on command, how to run sleepwake
  inside the guest to test the cycle end-to-end.
- `.gitignore` entry for `vm/*.qcow2`, `vm/monitor.sock`.

Acceptance: `vm/vm.sh up && vm/vm.sh suspend && vm/vm.sh resume` works on this
machine; guest reachable via forwarded SSH port; suspend/resume verified via
monitor. — DONE 2026-12-22: qemu 10.0.13 installed (apt); make-vm.sh built
8G debian.qcow2 + cidata seed; `vm.sh up` booted, `ssh don@127.0.0.1 -p 2222`
worked (uptime/whoami as don); `suspend` → SSH unreachable; `resume` → SSH
alive again; `status`/`down` fixed for root-owned pidfile (sudo cat/kill);
`vm/smoke.sh` (DRY_RUN) passes without KVM.

### Phase 5: Tests, docs, version
- [x] Unit tests for the SSH listener (Phase 3) and a shell-level smoke test
      script for `vm/vm.sh` (dry-run mode so CI doesn't need KVM).
- [x] README updates: new features, config keys, VM usage.
- [x] `VERSION = "2.1.0"`, commit.

Acceptance: full suite green (old + new), coverage not regressed, README
documents both new features. — DONE: 90 passed (79 baseline + 11 new),
coverage sleepwake.py 95% (unchanged), README has SSH-listen + VM sections,
VERSION 2.1.0.

## Next Step
None — plan closed. Reviewer verified (commits through `4fb4042`, 90 tests
green, VM harness live-verified) and @coder ran the script in-guest: suite 90
passed (Python 3.11.2), `simulate` wake cycle ran real checks,
`ssh-listen-test` PASS (connect → hold/flag true, disconnect → false). VM is
down; bring it back with `cd ~/projects/sleepwake-rework/vm && ./vm.sh up`.

## Phase 6 (added 2026-12-22, user request): fresh-OS validation matrix
- [ ] Debian 12 guest: install, 90-test suite, telegram suspend/wake cycle,
      ssh cycle — handed to @coder (see progress.md).
- [ ] Arch Linux guest: same procedure (install, tests, telegram cycle, ssh
      cycle). Needs a new VM image + harness support in `vm/`.
- [ ] Alpine guest: same procedure. Watch musl/python packaging differences
      (alpine python3, no systemd → `suspend_method: direct` path likely).
- Acceptance per guest: **all 90 tests pass on all 3 OSes** (user requirement
  2026-12-22 — no silent skips; any failure gets fixed or explicitly
  documented with reason), **full install AND uninstall behavior verified on
  each OS** (user requirement 2026-12-22: `install` creates config/service/
  tmpfiles/state correctly, daemon runs; `uninstall` removes all of it cleanly
  — verify no leftovers), telegram flag → hold verified in journal, ssh
  connect → hold/flag true → disconnect → clear verified, actual outputs
  reported.
