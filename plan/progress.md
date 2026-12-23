# progress — sleepwake-rework

## Session 1 (2026-12-22) — planning
- Inspected source repo: v2.0.13, 73 tests, DEFAULTS/config layout, busy
  signals, telegram flag path, subcommands. Logged in findings.md.
- Checked KVM: /dev/kvm present, qemu binaries absent (apt install needed in
  Phase 4).
- Wrote task_plan.md (5 phases), findings.md, this progress.md.
- Posted plan to @reviewer.
- Reviewer round 1: fixed test count 73→79 (Phase 2 acceptance + baseline
  notes); specified wake-flag mechanism (dedicated local flag file
  `ssh_listen.flag_file` honored by `check()` + hold file; tests assert
  against those; no request_file write); recorded reviewer decisions:
  ssh_listen disabled by default, QEMU stop/cont approved. Posted revision.
- User override (2026-12-22): ssh_listen **enabled by default** — updated
  task_plan.md Phase 3 + findings.md; posted to @reviewer.
- Implementation completed (commits 53cb984…4fb4042, VERSION 2.1.0): 90 tests
  green on host; VM harness up/suspend/resume/down verified live; @coder ran
  the script in-guest (suite 90 passed, simulate cycle, ssh-listen-test PASS).
- Plan closed: all checkboxes ticked, completion record appended to
  task_plan.md. Verified collect count (90) and git log independently.

## Session 2 (2026-12-22) — coder: Phases 1-2
- Phase 1: copied sleepwake.py, pyproject.toml, tests/, hermes-plugin/ from
  source; sha256 of sleepwake.py matches source (fc355c18...); baseline commit
  53cb984 "sleepwake 2.0.13 baseline (rework start)". .gitignore merged
  (+.pytest_cache/, vm/monitor.sock).
- Phase 2: fresh .venv. Gotcha: system python3.13 Path.exists() propagates
  PermissionError (2 install tests fail on /root/.hermes); source baseline venv
  is Python 3.14.9 where exists() returns False. Recreated venv with
  /home/don/.hermes/tools/python-3.14.9+20261021-linux-x64/bin/python3.14.
  Result: 79 passed; coverage sleepwake.py 95% (1178 stmts, 58 miss).
  Commit 4422cb6.

## Session 2 (2026-12-22) — coder: Phase 3 (SSH-listen)
- DEFAULTS gains `ssh_listen` {enabled: True (user decision), port 2222,
  hold_file /run/sleepwake/ssh-hold, flag_file /run/sleepwake/ssh-flag}.
- New section: `_ssh_set_files`, `ssh_flag_active`, `ssh_listener_loop`
  (accept loop, per-connection serve thread, counter+lock, last disconnect
  clears both files), `start_ssh_listener` (bind failure → log + None).
- Wiring: `human_activity` treats ssh hold file as busy ("ssh listener
  connection"); `on_resume` honors the local flag file (hold + stay awake,
  no Telegram notice); `run_daemon` starts the listener; `cmd_selftest`
  disables it; `cmd_status` prints its state; new subcommand
  `ssh-listen-test` (ephemeral port, real client, asserts set/clear).
- Tests: tests/test_ssh_listen.py — 8 tests incl. multi-connection clear
  ordering, bind-failure, flag honored by on_resume. Gotcha: host has a real
  /var/lib/sleepwake/hold, so tests override hold_file to tmp.
- Evidence: pytest 87 passed (79 baseline + 8 new); coverage sleepwake.py 95%;
  `sleepwake.py ssh-listen-test` → SSH-LISTEN TEST PASS.

## Session 2 (2026-12-22) — coder: Phase 4 (VM)
- apt installed qemu-system-x86 + qemu-utils (10.0.13) + sshpass.
- vm/make-vm.sh: Debian 12 genericcloud → 8G debian.qcow2 + seed.img (vfat
  "cidata": user don/don, sudo NOPASSWD). vm/vm.sh: up/suspend/resume/status/
  down/console/ssh; monitor via sudo python3 AF_UNIX; DRY_RUN mode.
- Live evidence: up → ssh don@127.0.0.1:2222 works; suspend → SSH unreachable;
  resume → SSH alive; status/down fixed (root pidfile needs sudo cat/kill).
- vm/smoke.sh DRY_RUN → VM SMOKE PASS. vm/README.md written.

## Session 2 (2026-12-22) — coder: Phase 5 (docs/version)
- README: copied source README (Phase 1 had left the stub), fixed 73→87 test
  count line, added "SSH-listen wake path" + "Test VM" sections.
- VERSION 2.0.13 → 2.1.0.
- Added 3 coverage tests (bad-path _ssh_set_files, directory flag_file,
  main dispatch) after coverage dipped to 94%.
- Final: pytest 90 passed; coverage sleepwake.py 95%; vm/smoke.sh PASS;
  `sleepwake.py --version` → 2.1.0.

## Session 3 (2026-12-22/23) — coder: Phase 6 (3-OS validation matrix)
- Telegram misfire fixed: guest seed blanks `telegram.chat_id` so the daemon's
  wake-reply never reaches the user's chat; flag driven locally (gateway.log
  append + ssh-listen socket). No outbound sendMessage left in any seed.
- make-vm.sh hardened: runcmd moved into the heredoc (was being overwritten);
  curl instead of wget (Arch/Alpine lack wget); Alpine gets `apk add curl sudo`
  + root sudoers; no-suspend drop-in; install run with SUDO_USER=don HOME=/home/don
  and --telegram-token/--telegram-chat (installer requires both); val.log dumped
  to serial.
- DEBIAN: 90 tests pass; real suspend/resume cycle; telegram flag via
  gateway.log; ssh cycle hold+flag True/False; install done (uninstall not run).
- ARCH: 90 tests pass in-guest; install ok (telegram provider accepted);
  ssh-listen cycle `connected`; uninstall clean (/run/sleepwake gone, config+
  state kept). RTC alarm cannot arm on QEMU Arch guest (guest limitation) so
  suspend not exercised there.
- ALPINE: 87/90 — 3 install-systemd tests fail (test_coverage3 ntfy/telegram
  options) because bare Alpine has no systemd and the `systemd` package is not
  in its repos; installer requires systemd so install/uninstall cannot run on a
  bare Alpine guest. Documented as OS limitation, not a silent skip.
- Reviewer directive: relax the installer, don't accept 87/90. Added a
  non-systemd install path (skip unit enable/daemon-reload when no systemd;
  still write unit/tmpfiles/config; mkdir unit dir; guard uninstall systemctl).
  Guarded the three systemd-only test asserts with shutil.which("systemctl").
  Result: host 90/90; Alpine 90/90 (commit 03d7813). All 3 OSes now 90/90.