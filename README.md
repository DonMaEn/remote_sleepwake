# sleepwake

Periodic-wake sleep manager for a Linux desktop: sleeps when idle, wakes on an
RTC alarm every N minutes to check for work, and stays awake when there is any.

One self-contained Python 3 script (stdlib only) with an installer:

```bash
sudo python3 sleepwake.py install --from-hermes        # this machine
sudo python3 sleepwake.py install --no-hermes --no-telegram   # flag only
```

What it does:

- **Cycle**: sleeps `interval_s` (default 900 s = 15 min) on the RTC alarm,
  wakes, does its checks, settles for `settle_s` (default 8 s) and goes straight
  back to sleep. It does not sit awake between wake-ups; the awake time per
  cycle is just the checks (a few seconds). `idle_timeout_s` (600 s) only
  applies to real activity (a Hermes turn in flight, the desktop in use) — after
  that it sleeps again.
- **Wake alarm margin** (`alarm_margin_s`, default 180 s): the RTC alarm is
  armed at `interval_s + alarm_margin_s` from the suspend request. `systemctl
  suspend` can take 30–60 s to actually enter sleep (systemd-sleep freeze of
  `user.slice` timing out, greeter GPU flush), and an alarm that fires while the
  machine is still awake is lost — the box then never wakes by itself.
- **Two suspend methods** (`suspend_method`):
  - `systemd` (default since 2.0.1): arms the RTC alarm, then runs
    `systemctl suspend` — logind + `systemd-suspend.service` run the distro's
    own hooks (`nvidia-suspend.service` / `nvidia-resume.service`, or whatever
    the machine needs), which is the path that actually brought the NVIDIA
    desktop back with a working GPU. Resume is detected by the boot/wall-time
    jump; the same VT-console stall nudge (SIGTERM to `systemd-suspend.service`
    after 25 s) and 120 s give-up apply.
  - `direct` (fallback; only for boxes where the systemd path hangs): writes `mem` to `/sys/power/state`
    from a detached writer process and supervises it from outside (resume via
    the wall/monotonic jump, SIGTERM nudge after `console_stall_s` (25 s) for
    the kernel VT-console hang, bug 219716, give up after `suspend_wait_s`
    (120 s)). Because that bypasses systemd-sleep, it runs the NVIDIA hook
    itself: `/usr/bin/nvidia-sleep.sh suspend` before the write and `... resume`
    after the wake (`nvidia_sleep_hook: true`, direct method only). Without
    it the GPU comes back as `Xid 79 … GPU has fallen off the bus`.
- **Only the alarm re-sleeps**: a resume is classed as *alarm* when it happens at
  or after the armed RTC alarm time (within a 10 s tolerance) and as *user input*
  otherwise (power button, keyboard, mouse …). After a user wake the daemon
  holds — it stays awake until the next explicit `/suspend` / `sleepwake.py
  request` — so only an automated wake is followed by an automatic sleep.
- **On every wake**: waits for the network, lets missed Hermes cron jobs run
  (waits for the gateway ticker, falls back to `hermes cron tick`, then waits
  until no job is overdue or running), then checks the wake flag.
- **Wake flag** (`--flag-provider`): `telegram` — any new Telegram message in the
  Hermes chat; the daemon reads `pending_update_count` from the Bot API
  `getWebhookInfo` (read-only, no conflict with the gateway's `getUpdates`) and
  also checks the gateway log for an inbound message since the sleep started —
  or `ntfy` — a secret ntfy.sh topic you publish `true` to. On a flag it replies
  "Computer waking up" on Telegram, stays awake until the machine is suspended
  again, and (ntfy only) resets the flag to `false`.
- **Busy signals** that keep it awake: hold file `/run/sleepwake/hold`, a Hermes
  turn in flight (`gateway_state.json` `active_agents > 0`), a Hermes cron job
  running, a local graphical session in use. Open SSH/Tailscale connections do
  not block sleep unless `remote_connection_blocks` is set.
- The RTC alarm is kept armed while awake (refreshed when < 60 s away), so a
  manual suspend still wakes on the cycle.

## Hermes in Docker (host install)

The daemon must run on the **host** (it needs root, `/sys/power/state`, the RTC);
Hermes stays in its container. Only three things cross the boundary:

1. **Hermes home on the host** — pass its host path as `--hermes-home` (find the
   mount with `docker inspect <ctr> --format '{{range .Mounts}}{{.Source}} -> {{.Destination}}{{"\n"}}{{end}}'`).
   The daemon reads `cron/jobs.json`, `gateway_state.json` and `logs/gateway.log`
   from there; the gateway inside the container keeps ticking and catches missed
   jobs up by itself (~30 s after resume).
2. **Cron tick fallback** — there is no `hermes` binary on the host, so give the
   daemon a shell command to tick inside the container, or leave it out (the
   gateway ticker is then the only path; a stuck ticker no longer keeps the
   machine awake):
   `--hermes-tick-command "docker exec <container> hermes cron tick"`.
3. **`/suspend`** — the container can only write a path that is mounted in. Use a
   persistent request file on the host and bind-mount it:
   `--request-file /var/lib/sleepwake/control` (the installer creates it 0666
   right away), add `-v /var/lib/sleepwake/control:/suspend-request` to the
   container, and set the quick command to
   `echo suspend > /suspend-request && echo Suspending now`.

```bash
sudo python3 sleepwake.py install \
    --hermes-home /srv/hermes --from-hermes \
    --request-file /var/lib/sleepwake/control \
    --hermes-tick-command "docker exec hermes hermes cron tick"
```

If the container gets its Telegram token from compose `environment:` rather than
a `.env` file in the mounted home, pass `--telegram-token` / `--telegram-chat`
explicitly instead of `--from-hermes`. Without Hermes on that machine, skip it
entirely: `--no-hermes --no-telegram` gives the ntfy-topic flag.

## Wire a Telegram `/suspend` command (Hermes)

The daemon watches a world-writable control file (`/run/sleepwake/control`,
created 0666 by systemd tmpfiles/daemon) — writing anything to it makes the
daemon sleep within a few seconds using the safe direct-suspend path. That
gives a no-LLM `/suspend` via a Hermes quick command (handled by the gateway
before the agent loop):

```bash
hermes config set quick_commands.suspend.type exec
hermes config set quick_commands.suspend.command 'echo suspend > /run/sleepwake/control && echo Suspending now'
systemctl --user reload hermes-gateway      # SIGUSR1 in-band reload; quick commands load at gateway start
```

Also `python3 /usr/local/lib/sleepwake/sleepwake.py request` does the same from
a shell without sudo. Writing `reboot` instead of `suspend` to the control file
(or `sleepwake.py request reboot`) makes the daemon do a clean restart 3 s
later — wire it the same way:

```bash
hermes config set quick_commands.reboot.type exec
hermes config set quick_commands.reboot.command 'echo reboot > /run/sleepwake/control && echo Rebooting now'
```

If the machine is asleep when `/suspend` arrives, the next
wake picks the message up as the flag (machine replies "Computer waking up"),
the gateway handles `/suspend` as a quick command and the machine sleeps again.

## First Telegram message after an alarm wake = automated notice, no LLM

`suspend_now` writes a timestamp to `wake_reply_file`
(`/run/sleepwake/first-message`, 0666) before sleeping; the Hermes plugin
`~/.hermes/plugins/sleepwake-wake-reply` (`post_gateway_admission`) consumes it
for the **first** Telegram message after the wake and returns
`{"action": "handled"}` — the message never becomes an LLM turn; what the user
sees is sleepwake's own "Computer waking up …" notice (flag check) and the
machine holds. The marker is cleared on claim (stale markers >15 min ignored)
and sleepwake clears it at the end of the wake checks when no message came in.
Enable it on the Hermes side with `hermes plugins enable sleepwake-wake-reply`
(takes effect immediately: "Re-wired plugin handlers"); in a container the
marker path must be bind-mounted too.

## Commands

```bash
sudo systemctl status sleepwake
sudo python3 /usr/local/lib/sleepwake/sleepwake.py status
sudo python3 /usr/local/lib/sleepwake/sleepwake.py simulate      # one wake cycle, no suspend
sudo python3 /usr/local/lib/sleepwake/sleepwake.py check --since-minutes 30
sudo python3 /usr/local/lib/sleepwake/sleepwake.py flag show
sudo python3 /usr/local/lib/sleepwake/sleepwake.py uninstall
```

Config: `/etc/sleepwake.json` (0600). State: `/var/lib/sleepwake/state.json`.
Log: `journalctl -u sleepwake`.

## Tests

`tests/` holds the pytest suite — unit tests for every layer of the script
(helpers, flag parsing, Hermes cron store interpretation, activity
classification, `/proc/net/tcp` decoding, RTC + both suspend methods with fake
clocks, the daemon loop branches, the command handlers, install/uninstall),
with all external effects monkeypatched or redirected to temp paths.
90 tests, 95 % line coverage of `sleepwake.py`:

```bash
python3 -m venv .venv && .venv/bin/pip install pytest coverage
.venv/bin/pytest                              # quick run
.venv/bin/coverage run --source=sleepwake -m pytest && .venv/bin/coverage report -m
```

## SSH-listen wake path (new in 2.1.0)

A TCP listener (default port 2222, **enabled by default**) that keeps the
machine awake while a connection is active. It is a wake path, not an SSH
server: any accepted connection counts.

- On accept the listener writes its hold file (`/run/sleepwake/ssh-hold`) —
  `human_activity()` treats it like the main hold file, so an active
  connection blocks suspend — and a local flag file
  (`/run/sleepwake/ssh-flag`) that `check()`/the wake path honors like a
  provider flag (hold + "staying awake", no Telegram notice).
- On the last disconnect both files are cleared.
- Config: `{"ssh_listen": {"enabled": true, "port": 2222, "hold_file": ...,
  "flag_file": ...}}`; disable with `"enabled": false`. Bind failure logs and
  disables the path — it never kills the daemon loop.
- This is separate from `remote_connection_blocks`, which counts *existing*
  SSH/Tailscale sessions; the listener is its own wake path.
- Verify locally without root: `sleepwake.py ssh-listen-test` (binds an
  ephemeral port, connects a real client, asserts hold/flag set on connect
  and cleared on disconnect).

## Test VM (new in 2.1.0)

`vm/` holds a QEMU/KVM Debian 12 guest you can suspend and resume on command:

    cd vm && ./make-vm.sh     # build debian.qcow2 (8G) + cidata seed
    ./vm.sh up                # boot; ssh -p 2222 don@127.0.0.1 (pw: don)
    ./vm.sh suspend           # pause the whole guest (QEMU monitor 'stop')
    ./vm.sh resume            # unpause ('cont')
    ./vm.sh status|down|console|ssh

`savevm`/`loadvm` on `vm/monitor.sock` remain the documented alternative that
also saves RAM to disk. `./vm/smoke.sh` exercises the script in DRY_RUN mode
(no KVM needed). Details in `vm/README.md`.
