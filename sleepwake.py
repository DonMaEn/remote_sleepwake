#!/usr/bin/env python3
"""sleepwake — periodic-wake sleep manager with an online wake flag, a Telegram
notice and Hermes cron catch-up.

What it does (daemon, run as root by a systemd service):

  * sleeps for `interval_s` (default 15 min) on an RTC alarm;
  * on every wake: waits for the network, runs Hermes cron jobs that were due
    while it slept (waits for them to finish), then checks the wake flag (a
    new Telegram message in the chat, or an ntfy topic) — if the flag is set
    it replies on Telegram and stays awake until the machine is suspended
    again; otherwise it settles for `settle_s` and goes straight back to
    sleep — the awake window per wake is just the checks (seconds);
  * only real activity (a Hermes turn in flight, the desktop in use, a hold
    file) keeps it awake for `idle_timeout_s`;
  * keeps the RTC alarm armed while awake, so a manual suspend still wakes on
    the next cycle.

Subcommands: install, uninstall, daemon, status, check, simulate, flag.

Typical install on a machine:
    sudo python3 sleepwake.py install --from-hermes        # this machine
    sudo python3 sleepwake.py install --no-hermes --telegram-token 123:ABC --telegram-chat 12345
    sudo python3 sleepwake.py install --no-hermes --no-telegram         # flag only
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import pwd
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

VERSION = "2.1.0"
SERVICE_NAME = "sleepwake"
INSTALL_DIR = Path("/usr/local/lib/sleepwake")
UNIT_PATH = Path(f"/etc/systemd/system/{SERVICE_NAME}.service")
TMPFILES_PATH = Path("/etc/tmpfiles.d/sleepwake.conf")
CONFIG_PATH = Path("/etc/sleepwake.json")
STATE_DIR = Path("/var/lib/sleepwake")
DEFAULTS = {
    "interval_s": 900,            # RTC wake interval while asleep (15 min)
    "idle_timeout_s": 600,        # real activity keeps it awake this long
    "settle_s": 8,                # short pause after the wake checks before re-sleeping
    "poll_s": 2,
    "flag": {"provider": "ntfy", "url": ""},   # provider: ntfy | telegram
    "telegram": {"token": "", "chat_id": "", "on_flag": True,
                 "wake_text": "Computer waking up — staying awake until you suspend me."},
    "hermes": {"enabled": False, "home": "", "user": "", "bin": "",
               "cron_timeout_s": 900, "tick_command": ""},
    "hold_file": "/var/lib/sleepwake/hold",
    "suspend_method": "systemd",     # "systemd" (default): `systemctl suspend` — logind runs
                                     # systemd-suspend + the distro's NVIDIA/other suspend+resume
                                     # services; "direct": write sleep_state to power_state_file
                                     # ourselves (+ nvidia_sleep_hook), a fallback for boxes where
                                     # the systemd path hangs
    "nvidia_sleep_hook": True,       # direct method only: run /usr/bin/nvidia-sleep.sh suspend|resume
    "request_file": "/run/sleepwake/control",   # write anything here -> suspend now
    "wake_reply_file": "/run/sleepwake/first-message",  # set while asleep: the first Telegram
                                                # message after waking is consumed by the
                                                # sleepwake-wake-reply plugin (automated reply)
    "alarm_margin_s": 180,       # extra time on top of interval_s for the armed wake alarm:
                                 # `systemctl suspend` can take ~30-60 s to actually enter sleep
                                 # (systemd-sleep freeze of user.slice times out, Wayland greeter
                                 # NVKMS flush), and an alarm that fires while still awake is
                                 # lost -> the box would never wake on its own
    "request_delay_s": 3,       # grace after a request before actually sleeping
    "console_stall_s": 25,      # direct method: kernel stuck in the VT switch -> nudge writer (SIGTERM)
    "suspend_wait_s": 120,      # give up on a suspend that never engages after this long
    "boot_grace_s": 300,        # never auto-suspend during the first minutes after a boot
    "rtc_wakealarm": "/sys/class/rtc/rtc0/wakealarm",
    "power_state_file": "/sys/power/state",
    "sleep_state": "mem",           # written to power_state_file; 'mem' uses mem_sleep (deep)
    "local_session_blocks": True,
    "remote_connection_blocks": False,
    # SSH-listen wake path: a listener on `port` holds the machine awake while
    # a connection is active. On accept it writes `hold_file` (blocks suspend
    # like the main hold file) and `flag_file` (a local wake flag `check()`
    # honors alongside the provider flag). Enabled by default (user decision
    # 2026-12-22); disable with {"ssh_listen": {"enabled": false}}.
    "ssh_listen": {"enabled": True, "port": 2222,
                   "hold_file": "/run/sleepwake/ssh-hold",
                   "flag_file": "/run/sleepwake/ssh-flag"},
}
TRUE_VALUES = {"true", "1", "yes", "on", "wake", "awake"}
TCP_ESTABLISHED = "01"


# ---------------------------------------------------------------------------
# small utilities
# ---------------------------------------------------------------------------
def log(msg: str) -> None:
    print(f"[sleepwake {time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def _ts(value) -> float | None:
    """Parse an ISO-8601 timestamp (aware) to epoch seconds."""
    if not isinstance(value, str) or not value:
        return None
    try:
        d = _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.astimezone()
    return d.timestamp()


def _read(path, default=""):
    try:
        return Path(path).read_text()
    except OSError:
        return default


def http_get(url: str, timeout: float = 10) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": f"sleepwake/{VERSION}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def http_post(url: str, data: bytes, timeout: float = 10, method: str = "POST") -> int:
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"User-Agent": f"sleepwake/{VERSION}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status


def load_config(path: str = str(CONFIG_PATH)) -> dict:
    cfg = json.loads(json.dumps(DEFAULTS))
    raw = _read(path)
    if raw:
        user = json.loads(raw)
        for k, v in user.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    return cfg


def save_state(state: dict) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = STATE_DIR / "state.json.tmp"
        tmp.write_text(json.dumps(state, indent=2, default=str))
        tmp.replace(STATE_DIR / "state.json")
    except OSError:
        pass


# ---------------------------------------------------------------------------
# online flag (ntfy topic or plain HTTP URL)
# ---------------------------------------------------------------------------
_INBOUND_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*inbound message:.*platform=telegram")


def last_telegram_inbound(cfg: dict) -> tuple[bool, float | None, str]:
    """Look at the Hermes gateway log for the newest inbound Telegram message.

    Returns (found, epoch, 'YYYY-MM-DD HH:MM:SS'). The gateway log is the
    record of what the gateway actually received (we must not call getUpdates
    ourselves: the gateway owns the bot's update queue)."""
    home = Path((cfg.get("hermes") or {}).get("home") or "")
    log = home / "logs" / "gateway.log"
    try:
        size = log.stat().st_size
        with open(log, "rb") as f:
            f.seek(max(0, size - 512_000))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return False, None, ""
    for line in reversed(text.splitlines()):
        m = _INBOUND_RE.match(line)
        if m:
            try:
                parsed = time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
            ts = time.mktime(parsed)
            return True, ts, m.group(1)
    return False, None, ""


def telegram_pending_updates(cfg: dict) -> int | None:
    """Queued (not yet fetched) update count, straight from the Bot API.

    getWebhookInfo is a read-only metadata call: unlike getUpdates it neither
    consumes updates nor conflicts with the Hermes gateway's long poll. While
    the machine sleeps the gateway is offline, so messages sent meanwhile wait
    at Telegram and show up as pending_update_count > 0 the moment the network
    is back — no need to wait for the gateway to reconnect.
    """
    token = (cfg.get("telegram") or {}).get("token")
    if not token:
        return None
    try:
        raw = http_get(f"https://api.telegram.org/bot{token}/getWebhookInfo", timeout=8)
        return int(json.loads(raw).get("result", {}).get("pending_update_count", 0))
    except Exception as e:  # noqa: BLE001
        log(f"telegram: getWebhookInfo failed ({type(e).__name__})")
        return None


def gateway_log_size(cfg: dict) -> int | None:
    """Current size of the Hermes gateway log (None if it does not exist)."""
    home = Path((cfg.get("hermes") or {}).get("home") or "")
    try:
        return (home / "logs" / "gateway.log").stat().st_size
    except OSError:
        return None


def telegram_inbound_after_offset(cfg: dict, offset: int) -> tuple[bool, str]:
    """Did an inbound Telegram line get appended to gateway.log after `offset`?

    Purely byte-offset based: no timestamps are interpreted, so it does not
    matter which timezone wrote the log or whether the clock is skewed (the
    Hermes gateway may run in a container whose TZ differs from the host).
    A file that shrank (rotation) is scanned from the start.
    """
    home = Path((cfg.get("hermes") or {}).get("home") or "")
    log = home / "logs" / "gateway.log"
    try:
        size = log.stat().st_size
        start = offset if 0 <= offset <= size else 0
        with open(log, "rb") as f:
            f.seek(start)
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return False, ""
    last = ""
    for line in text.splitlines():
        if _INBOUND_RE.match(line):
            last = line
    if last:
        return True, last[:120]
    return False, ""


def telegram_flag(cfg: dict, since: float, log_offset: int | None = None) -> tuple[bool, str]:
    """True when a Telegram message is queued or arrived while we slept."""
    pending = telegram_pending_updates(cfg)
    if pending:
        return True, f"{pending} pending telegram message(s)"
    if log_offset is not None:
        hit, line = telegram_inbound_after_offset(cfg, log_offset)
        if hit:
            return True, "telegram message in gateway log after wake"
    else:
        # no byte offset recorded (rare, e.g. daemon was restarted while asleep):
        # fall back to the newest log timestamp, comparing in local time
        found, ts, when = last_telegram_inbound(cfg)
        if found and ts is not None and ts >= since - 1:
            return True, f"telegram message received {when}"
    if pending is not None:
        return False, "no new message"      # Bot API answered: definitive
    return False, ""                        # API failed: inconclusive, retry


def read_flag(cfg: dict) -> tuple[bool, str]:
    flag = cfg["flag"]
    url = (flag.get("url") or "").rstrip("/")
    if not url:
        return False, ""
    value = ""
    for attempt in range(3):
        try:
            if flag.get("provider", "ntfy") == "ntfy":
                raw = http_get(url + "/raw?poll=1").decode("utf-8", "replace")
                lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
                value = lines[-1] if lines else ""
            else:
                value = http_get(url).decode("utf-8", "replace").strip()
        except Exception as e:  # noqa: BLE001
            log(f"flag: read failed ({e})")
            time.sleep(1)
            continue
        if value:
            break
        time.sleep(1)
    return value.lower() in TRUE_VALUES, value


def write_flag(cfg: dict, value: str) -> bool:
    flag = cfg["flag"]
    url = (flag.get("url") or "").rstrip("/")
    if not url:
        return False
    try:
        if flag.get("provider", "ntfy") == "ntfy":
            http_post(url, value.encode())
        else:
            http_post(url, value.encode(), method=flag.get("clear_method", "POST"))
        return True
    except Exception as e:  # noqa: BLE001
        log(f"flag: write failed ({e})")
        return False


# ---------------------------------------------------------------------------
# telegram
# ---------------------------------------------------------------------------
def telegram_send(cfg: dict, text: str) -> bool:
    tg = cfg.get("telegram") or {}
    token, chat = tg.get("token") or "", str(tg.get("chat_id") or "")
    if not token or not chat:
        return False
    try:
        body = json.dumps({"chat_id": chat, "text": text}).encode()
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        req = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as r:
            ok = json.loads(r.read()).get("ok", False)
        log(f"telegram: message sent ({ok})")
        return bool(ok)
    except Exception as e:  # noqa: BLE001
        log(f"telegram: send failed ({e})")
        return False


def wait_for_network(cfg: dict, timeout: float = 45) -> bool:
    """Wait until outbound HTTPS works (the flag host, else Telegram)."""
    hosts = []
    url = (cfg["flag"].get("url") or "")
    from urllib.parse import urlparse
    if url:
        hosts.append((urlparse(url).hostname, 443))
    if (cfg.get("telegram") or {}).get("token"):
        hosts.append(("api.telegram.org", 443))
    hosts.append(("1.1.1.1", 53))
    end = time.time() + timeout
    while time.time() < end:
        for host, port in hosts:
            try:
                socket.create_connection((host, port), timeout=3).close()
                return True
            except OSError:
                pass
        time.sleep(1)
    return False


# ---------------------------------------------------------------------------
# Hermes cron (missed jobs)
# ---------------------------------------------------------------------------
def hermes_cron_paths(cfg: dict) -> tuple[Path, Path]:
    home = Path(cfg["hermes"].get("home") or "")
    return home / "cron" / "jobs.json", home / "cron" / "executions.db"


def read_jobs(cfg: dict) -> list[dict]:
    path, _ = hermes_cron_paths(cfg)
    try:
        return json.loads(Path(path).read_text()).get("jobs", [])
    except (OSError, ValueError):
        return []


def _job_due(job: dict, now: float) -> bool:
    if not job.get("enabled"):
        return False
    if job.get("state") in ("paused", "completed", "cancelled"):
        return False
    nr = _ts(job.get("next_run_at"))
    return nr is not None and nr <= now + 2


def _overdue(cfg: dict, now: float | None = None) -> list[dict]:
    now = time.time() if now is None else now
    return [j for j in read_jobs(cfg) if _job_due(j, now)]


def _running(cfg: dict) -> list[str]:
    """Jobs with a live fire claim (a run is in flight)."""
    out = []
    for j in read_jobs(cfg):
        fc = j.get("fire_claim")
        if fc:
            out.append(j.get("name") or str(j.get("id")))
    return out


def run_hermes_tick(cfg: dict) -> bool:
    """Fallback: run `hermes cron tick` ourselves if the gateway ticker is slow.

    Returns True when a tick was attempted. `hermes.tick_command`, when set, is
    run with the shell as root (for hosts where Hermes lives in a container:
    e.g. `docker exec <ctr> hermes cron tick`). Otherwise the local hermes
    binary is run as the hermes user; if there is no binary on this host we
    just leave it to the gateway's own ticker."""
    h = cfg["hermes"]
    tick_cmd = (h.get("tick_command") or "").strip()
    try:
        if tick_cmd:
            log("cron: running hermes.tick_command")
            out = subprocess.run(["sh", "-c", tick_cmd], capture_output=True, text=True, timeout=600)
            tail = (out.stdout + out.stderr).strip().splitlines()[-3:]
            log(f"cron: tick exit {out.returncode}" + (f" — {' | '.join(tail)}" if tail else ""))
            return True
        user, home, binp = h.get("user") or "root", h.get("home") or "", h.get("bin") or "hermes"
        if not Path(binp).exists():
            log("cron: no hermes binary on this host and no hermes.tick_command — "
                "leaving it to the gateway's own ticker")
            return False
        try:
            pw = pwd.getpwnam(user)
            home_dir = pw.pw_dir
        except KeyError:
            home_dir = "/root"
        env_cmd = ["env", f"HERMES_HOME={home}", f"HOME={home_dir}",
                   "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"]
        if user == "root" or os.geteuid() != 0:
            cmd = env_cmd + [binp, "cron", "tick"]
        else:
            cmd = ["runuser", "-u", user, "--"] + env_cmd + [binp, "cron", "tick"]
        log(f"cron: running `{Path(binp).name} cron tick` as {user}")
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        tail = (out.stdout + out.stderr).strip().splitlines()[-3:]
        log(f"cron: tick exit {out.returncode}" + (f" — {' | '.join(tail)}" if tail else ""))
        return True
    except Exception as e:  # noqa: BLE001
        log(f"cron: tick failed ({e})")
        return False


def check_cron(cfg: dict, since: float | None) -> dict | None:
    """Detect jobs missed during a suspension window and make sure they run."""
    h = cfg.get("hermes") or {}
    if not h.get("enabled"):
        return None
    since = since if since is not None else time.time() - cfg["interval_s"] - 5
    sessions = (Path(h.get("home") or "") / "cron" / "jobs.json").exists()
    if not sessions:
        log("cron: no Hermes cron store found — skipping")
        return None

    jobs = read_jobs(cfg)
    now = time.time()
    overdue = [j for j in jobs if _job_due(j, now)]
    info = {"overdue_at_wake": [j.get("name") or j.get("id") for j in overdue],
            "ran": [], "not_finished": [], "scheduled_during_sleep": []}
    # what was scheduled to fire while we were asleep (for reporting)
    for j in jobs:
        nr = _ts(j.get("next_run_at"))
        if j.get("enabled") and nr is not None and (since - 2) <= nr <= now:
            info["scheduled_during_sleep"].append(j.get("name") or j.get("id"))

    if not overdue:
        log("cron: no overdue jobs at wake")
        return info
    log(f"cron: overdue at wake: {info['overdue_at_wake']}")

    # 1) give the running gateway's own ticker (~30 s) a chance to fire them
    gw_deadline = time.time() + 45
    while time.time() < gw_deadline and _overdue(cfg):
        time.sleep(2)
    # 2) fall back to an explicit tick (runs script jobs; agent jobs need the gateway)
    if _overdue(cfg):
        run_hermes_tick(cfg)
    # 3) wait for the jobs to finish before we may sleep again
    timeout = float(h.get("cron_timeout_s", 900))
    end = time.time() + timeout
    while time.time() < end:
        if not _overdue(cfg) and not _running(cfg):
            break
        time.sleep(2)

    after = {j.get("id"): j for j in read_jobs(cfg)}
    for j in overdue:
        a = after.get(j.get("id"), {})
        lr = _ts(a.get("last_run_at"))
        if lr is not None and lr >= since - 2:
            info["ran"].append(a.get("name") or j.get("id"))
        elif _job_due(a, time.time()) or a.get("fire_claim"):
            info["not_finished"].append(a.get("name") or j.get("id"))
    log(f"cron: done — ran={info['ran']} not_finished={info['not_finished']}")
    return info


# ---------------------------------------------------------------------------
# activity detection
# ---------------------------------------------------------------------------
def decode_ipv4_hex(hexaddr: str) -> str:
    raw = bytes.fromhex(hexaddr)
    if len(raw) != 4:
        raise ValueError("bad ipv4 hex")
    return socket.inet_ntoa(raw[::-1])


def decode_ipv6_hex(hexaddr: str) -> str:
    raw = bytes.fromhex(hexaddr)
    if len(raw) != 16:
        raise ValueError("bad ipv6 hex")
    words = [raw[i:i + 4][::-1] for i in range(0, 16, 4)]
    return socket.inet_ntop(socket.AF_INET6, b"".join(words))


def parse_proc_net_tcp(text: str, ipv6: bool = False) -> list[dict]:
    out = []
    decode = decode_ipv6_hex if ipv6 else decode_ipv4_hex
    for line in text.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 4:
            continue
        try:
            lh, lp = parts[1].split(":")
            rh, rp = parts[2].split(":")
            out.append({"state": parts[3], "local_ip": decode(lh),
                        "local_port": int(lp, 16), "remote_ip": decode(rh),
                        "remote_port": int(rp, 16)})
        except ValueError:
            continue
    return out


def connections_on_ips(socks: list[dict], ips: set[str]) -> list[dict]:
    return [s for s in socks if s["state"] == TCP_ESTABLISHED and s["local_ip"] in ips]


def tailscale_ips() -> set[str]:
    ips: set[str] = set()
    try:
        out = subprocess.run(["ip", "-j", "addr", "show", "tailscale0"],
                             capture_output=True, text=True, timeout=5).stdout
        for iface in json.loads(out or "[]"):
            for info in iface.get("addr_info", []):
                if info.get("local"):
                    ips.add(info["local"])
    except Exception:  # noqa: BLE001
        pass
    return ips


def local_sessions() -> list[dict]:
    try:
        ids = subprocess.run(["loginctl", "list-sessions", "--no-legend"],
                             capture_output=True, text=True, timeout=5).stdout
    except Exception:  # noqa: BLE001
        return []
    sessions = []
    for line in ids.splitlines():
        parts = line.split()
        if not parts:
            continue
        sid = parts[0]
        try:
            props = subprocess.run(
                ["loginctl", "show-session", sid, "--value", "-p", "Type",
                 "-p", "Remote", "-p", "Active", "-p", "IdleHint"],
                capture_output=True, text=True, timeout=5).stdout.splitlines()
        except Exception:  # noqa: BLE001
            continue
        if len(props) < 4:
            continue
        sessions.append({"id": sid, "type": props[0], "remote": props[1] == "yes",
                         "active": props[2] == "yes", "idle": props[3] == "yes"})
    return sessions


def session_is_busy(s: dict, local_session_blocks: bool) -> bool:
    if not s["active"]:
        return False
    if s["remote"]:
        return True
    if s["type"] in ("x11", "wayland") and not s["idle"]:
        return local_session_blocks
    return False


def hermes_turn_busy(cfg: dict) -> str | None:
    """A Hermes agent turn is in flight (the user is being answered)."""
    h = cfg.get("hermes") or {}
    if not h.get("enabled"):
        return None
    home = Path(h.get("home") or "")
    try:
        st = json.loads((home / "gateway_state.json").read_text())
        n = st.get("active_agents")
        if isinstance(n, int) and n > 0:
            return f"hermes turn in flight (active_agents={n})"
    except (OSError, ValueError):
        pass
    return None


def work_blocking(cfg: dict) -> str | None:
    """Something must finish before we may sleep, but it is not user activity.

    Only a *running* job blocks sleep. An overdue job that nobody has picked up
    is not a reason to stay awake forever (the gateway ticker or the next wake's
    check_cron will catch it up) — a dead ticker must not pin the machine on."""
    h = cfg.get("hermes") or {}
    if not h.get("enabled"):
        return None
    running = _running(cfg)
    if running:
        return f"hermes cron job running ({', '.join(running)})"
    return None


def human_activity(cfg: dict) -> tuple[bool, str]:
    """Things that mean the machine is genuinely in use (resets the idle timer)."""
    if Path(cfg["hold_file"]).exists():
        return True, "hold file"
    sl = cfg.get("ssh_listen") or {}
    if sl.get("hold_file") and Path(sl["hold_file"]).exists():
        return True, "ssh listener connection"
    hb = hermes_turn_busy(cfg)
    if hb:
        return True, hb
    sessions = local_sessions()
    for s in sessions:
        if not s["remote"] and session_is_busy(s, cfg.get("local_session_blocks", True)):
            return True, f"{s['type']} session in use"
    if cfg.get("remote_connection_blocks", False):
        for s in sessions:
            if s["remote"]:
                return True, "remote login session"
        socks = parse_proc_net_tcp(_read("/proc/net/tcp"))
        socks += parse_proc_net_tcp(_read("/proc/net/tcp6"), ipv6=True)
        conns = connections_on_ips(socks, tailscale_ips())
        if conns:
            c = conns[0]
            return True, f"connection on {c['local_ip']}:{c['local_port']}"
    return False, "idle"


def activity(cfg: dict) -> tuple[bool, str]:
    busy, why = human_activity(cfg)
    if busy:
        return True, why
    wb = work_blocking(cfg)
    if wb:
        return True, wb
    return False, "idle"


# ---------------------------------------------------------------------------
# ssh-listen wake path
# ---------------------------------------------------------------------------
def _ssh_set_files(cfg: dict, on: bool) -> None:
    """Write/clear the listener's hold + local flag files together."""
    sl = cfg.get("ssh_listen") or {}
    for key in ("hold_file", "flag_file"):
        p = sl.get(key) or ""
        if not p:
            continue
        try:
            if on:
                Path(p).parent.mkdir(parents=True, exist_ok=True)
                Path(p).write_text(time.strftime("%Y-%m-%d %H:%M:%S"))
            elif Path(p).exists():
                Path(p).unlink()
        except OSError:
            pass


def ssh_flag_active(cfg: dict) -> bool:
    """True while the ssh listener holds a live connection (flag file set)."""
    p = (cfg.get("ssh_listen") or {}).get("flag_file") or ""
    if not p:
        return False
    try:
        return bool(Path(p).read_text().strip())
    except OSError:
        return False


def ssh_listener_loop(cfg: dict, sock) -> None:
    """Accept connections on `sock`; hold + flag while any connection is open.

    Any TCP connection counts (the listener is a wake path, not an SSH server:
    it never speaks the protocol). The hold file blocks suspend via
    human_activity(); the flag file is the local wake flag `check()` honors.
    """
    lock = threading.Lock()
    state = {"n": 0}

    def serve(conn) -> None:
        try:
            while conn.recv(4096):
                pass
        except OSError:
            pass
        finally:
            conn.close()
            with lock:
                state["n"] -= 1
                last = state["n"] == 0
            if last:
                _ssh_set_files(cfg, False)

    while True:
        try:
            conn, _addr = sock.accept()
        except OSError:
            break
        with lock:
            state["n"] += 1
        _ssh_set_files(cfg, True)
        threading.Thread(target=serve, args=(conn,), daemon=True).start()


def start_ssh_listener(cfg: dict):
    """Bind the listen port and spawn the accept thread; None on bind failure.

    A bind failure (port taken, no permission) logs and disables the path —
    it must never kill the daemon loop.
    """
    sl = cfg.get("ssh_listen") or {}
    if not sl.get("enabled"):
        return None
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("0.0.0.0", int(sl.get("port", 2222))))
        sock.listen(8)
    except OSError as e:
        log(f"ssh_listen: cannot bind port {sl.get('port')} ({e}) — disabled")
        sock.close()
        return None
    t = threading.Thread(target=ssh_listener_loop, args=(cfg, sock),
                         daemon=True, name="ssh-listen")
    t.start()
    log(f"ssh_listen: listening on :{sl.get('port')} "
        f"(hold {sl.get('hold_file')}, flag {sl.get('flag_file')})")
    return t


# ---------------------------------------------------------------------------
# RTC alarm + suspend
# ---------------------------------------------------------------------------
def set_rtc_alarm(rtc_path: str, epoch: int) -> None:
    epoch = int(epoch)
    with open(rtc_path, "w") as f:
        f.write("0\n")
    with open(rtc_path, "w") as f:
        f.write(f"{epoch}\n")
    back = Path(rtc_path).read_text().strip()
    if back != str(epoch):
        raise RuntimeError(f"RTC alarm did not stick (wrote {epoch}, read {back!r})")


def clear_rtc_alarm(rtc_path: str) -> None:
    try:
        with open(rtc_path, "w") as f:
            f.write("0\n")
    except OSError:
        pass


def _spawn_state_writer(path: str, state: str) -> int | None:
    """Fork a detached writer that does `echo <state> > /sys/power/state`.

    Returns the writer's pid (not our direct child, so it never lingers as a
    zombie). The writer blocks in the kernel until resume — or forever when the
    kernel's suspend path wedges (see suspend_and_wait)."""
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:  # intermediate child: fork the writer, report its pid, exit
        os.close(r)
        try:
            writer = os.fork()
            if writer == 0:  # writer
                os.close(w)
                try:
                    with open(path, "w") as f:
                        f.write(state)
                    os._exit(0)
                except BaseException:
                    os._exit(1)
            os.write(w, str(writer).encode())
            os.close(w)
        except BaseException:
            pass
        os._exit(0)
    os.close(w)
    data = b""
    while True:
        chunk = os.read(r, 32)
        if not chunk:
            break
        data += chunk
    os.close(r)
    os.waitpid(pid, 0)
    try:
        return int(data.decode() or "")
    except ValueError:
        return None


def _nvidia_hooks(cfg: dict) -> tuple[list[str] | None, list[str] | None]:
    """The NVIDIA driver must be told about suspend/resume via its own hook.

    systemd-sleep normally runs /usr/bin/nvidia-sleep.sh (nvidia-suspend /
    nvidia-resume services): on suspend it remembers the X VT, switches to the
    suspend VT and writes `suspend` to /proc/driver/nvidia/suspend; on resume it
    writes `resume` and switches back. Our direct /sys/power/state write
    bypasses those services, and without the hook the GPU comes back as
    `NVRM: Xid 79 … GPU has fallen off the bus` (or nv_pmops_suspend returns -5
    and the suspend is aborted). We run the same script ourselves."""
    if not cfg.get("nvidia_sleep_hook", True):
        return None, None
    p = Path(cfg.get("nvidia_sleep_script", "/usr/bin/nvidia-sleep.sh"))
    if not p.exists():
        return None, None
    return [str(p), "suspend"], [str(p), "resume"]


def _run_hook(what: str, cmd: list[str] | None, timeout: float = 20) -> bool | None:
    """Run a hook command. True = absent or exit 0, False = non-zero exit,
    None = hung (timed out; the process is left behind, best-effort kill).

    Must never block beyond `timeout`: the NVIDIA hook can wedge in the kernel
    (D state, e.g. nvkms_suspend inside /proc/driver/nvidia/suspend) and then
    even subprocess.run(timeout=…) never returns, because its cleanup waits for
    the killed D-state child forever."""
    if not cmd:
        return True
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    except Exception as e:  # noqa: BLE001
        log(f"{what}: {' '.join(cmd)} failed ({e})")
        return False
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            p.kill()
        except Exception:  # noqa: BLE001
            pass
        log(f"{what}: {' '.join(cmd)} hung for {int(timeout)}s (stuck in the kernel) — giving up on it")
        return None
    if p.returncode != 0:
        msg = (out or err or "").strip().splitlines()[-1:]
        log(f"{what}: {' '.join(cmd)} exit {p.returncode}"
            + (f" — {msg[0][:120]}" if msg else ""))
        return False
    return True


def suspended_total() -> float:
    """Seconds this boot has spent suspended = BOOTTIME - MONOTONIC.

    Unlike a wall-clock vs monotonic comparison this is immune to NTP/RTC
    time steps (a clock step at boot used to look like 'we just resumed from a
    suspend' and made the daemon re-sleep seconds after boot)."""
    return time.clock_gettime(time.CLOCK_BOOTTIME) - time.clock_gettime(time.CLOCK_MONOTONIC)


def _boottime() -> float:
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def classify_wake(wall: float, alarm_at: float | None, tol: float = 10.0) -> str:
    """Was this resume the RTC alarm ('alarm') or a person ('user')?

    The alarm fires at alarm_at and the machine is back up a second or two
    later, so a resume from a few seconds before alarm_at still counts as the
    alarm. Anything earlier (power button, keyboard, mouse, lid, …) is user
    input. No armed alarm → we cannot claim it was automated, so it is 'user'."""
    if alarm_at is None:
        return "user"
    return "alarm" if wall >= alarm_at - tol else "user"


def _writer_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _suspend_via_systemd(cfg: dict) -> float | None:
    """Sleep via `systemctl suspend` (logind -> systemd-suspend.service, which runs the
    distro's own hooks: nvidia-suspend/nvidia-resume, etc.). Resume is detected by the
    wall/boot-time jump because the monotonic clock freezes while suspended."""
    wait_s = float(cfg.get("suspend_wait_s", 120))
    t0_wall, t0_mono, t0_boot = time.time(), time.monotonic(), _boottime()
    log("systemd suspend: running `systemctl suspend`")
    try:
        proc = subprocess.Popen(["systemctl", "suspend"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    except OSError as e:
        log(f"systemd suspend: cannot run systemctl ({e})")
        return None
    rc = None
    while True:
        time.sleep(0.5)
        slept = (_boottime() - t0_boot) - (time.monotonic() - t0_mono)
        if slept >= 3:
            resumed = time.time()
            # the machine slept and is back; let systemctl finish its post-resume
            # work (nvidia-resume etc.) for a moment, then stop waiting on it
            deadline = time.monotonic() + 60
            while proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.2)
            if proc.poll() is None:
                proc.terminate()
            return resumed - t0_wall
        if rc is None:
            rc = proc.poll()
            if rc is not None:
                err = ""
                try:
                    err = ((proc.stderr.read() if proc.stderr else b"") or b"").decode(errors="replace").strip()
                except Exception:  # noqa: BLE001
                    pass
                if rc != 0:
                    log(f"systemd suspend: systemctl returned {rc} without sleeping"
                        + (f" — {err[:200]}" if err else ""))
                    return None
                # rc == 0 does NOT mean the machine slept: with a delay inhibitor
                # (e.g. the GNOME session's lock-screen delay) or logind's async
                # scheduling `systemctl suspend` returns at once and the sleep
                # happens a few seconds later — keep watching the boot-time jump
                # until suspend_wait_s
                log("systemd suspend: systemctl returned 0 — waiting for the machine to sleep")
        mono = time.monotonic()
        if mono - t0_mono >= wait_s:
            # NEVER signal/kill systemd-suspend.service here: systemd-sleep freezes
            # user.slice first, and a SIGTERM landing during/after that freeze leaves
            # the user sessions (greeter, Hermes gateway) frozen forever — the machine
            # looks dead until reboot. Just stop waiting; the job is systemd's.
            log(f"systemd suspend: no sleep after {int(wait_s)}s — giving up waiting "
                f"(leaving the suspend job to systemd; not killing it mid-freeze)")
            return None


def suspend_and_wait(cfg: dict) -> float | None:
    """Sleep by writing to /sys/power/state and return seconds elapsed, or None.

    Two things learned the hard way on a desktop with the NVIDIA driver:

    * Every suspend path — `systemctl suspend` (systemd-sleep) and the direct
      write to /sys/power/state alike — goes through the kernel's
      pm_prepare_console() -> vt_move_to_console() -> vt_waitactive(), which
      switches to the suspend VT. On machines where that VT handshake races or
      never completes (kernel bug 219716; NVIDIA asks for the VT switch even
      when it does not need it), the write() syscall blocks *before* the machine
      sleeps, and the daemon would be wedged in that write forever.
    * Delivering SIGTERM to the blocked writer makes vt_waitactive() return
      -EINTR; pm_prepare_console() ignores the error and the suspend then
      completes normally (kernel bug 219716, comment #7).

    So the write runs in a detached writer process and we supervise it from the
    outside: resume is detected by the wall-clock/monotonic jump (the monotonic
    clock freezes while suspended), never by the write() returning. If no sleep
    is seen after `console_stall_s` we nudge the writer with SIGTERM; if there
    is still nothing after `suspend_wait_s` we kill it and stay awake.
    """
    if str(cfg.get("suspend_method", "direct")).lower() == "systemd":
        # let logind/systemd-suspend run the distro's own suspend/resume hooks
        # (nvidia-suspend/nvidia-resume, etc.) instead of writing /sys/power/state
        return _suspend_via_systemd(cfg)
    path = cfg.get("power_state_file", "/sys/power/state")
    state = cfg.get("sleep_state", "mem")
    stall_s = float(cfg.get("console_stall_s", 25))
    wait_s = float(cfg.get("suspend_wait_s", 120))
    t0_wall, t0_mono, t0_boot = time.time(), time.monotonic(), _boottime()
    pre_hook, post_hook = _nvidia_hooks(cfg)
    # If the GPU driver refuses the suspend handshake (e.g. "write error: Input/output
    # error" from /proc/driver/nvidia/suspend), the kernel will abort the sleep with
    # nv_pmops_suspend -> -5 anyway; bail out now instead of doing a doomed attempt.
    # Give the hook one retry first — a transient busy GPU channel can clear up.
    if pre_hook:
        hooked = _run_hook("pre-suspend hook", pre_hook)
        if hooked is False:          # clean refusal: a busy channel may clear up
            time.sleep(2)
            hooked = _run_hook("pre-suspend hook (retry)", pre_hook)
        if hooked is not True:       # failed or hung — the kernel would abort anyway
            log("pre-suspend hook failed — not attempting to sleep")
            return None
    writer = _spawn_state_writer(path, state)
    if writer is None:
        log(f"suspend: could not start the {path} writer")
        _run_hook("post-resume hook", post_hook)
        return None
    nudged = False
    while True:
        time.sleep(0.5)
        wall, mono = time.time(), time.monotonic()
        slept = (_boottime() - t0_boot) - (mono - t0_mono)
        if slept >= 3:
            elapsed = wall - t0_wall
            if _writer_alive(writer):
                try:
                    os.kill(writer, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            _run_hook("post-resume hook", post_hook)
            return elapsed
        alive = _writer_alive(writer)
        if not alive:
            log("suspend: the kernel refused to sleep (writer returned early)")
            _run_hook("post-resume hook", post_hook)
            return None
        if not nudged and mono - t0_mono >= stall_s:
            log(f"suspend: no sleep after {int(mono - t0_mono)}s — kernel is stuck in the "
                f"VT-console switch; signalling the writer to continue")
            try:
                os.kill(writer, signal.SIGTERM)
            except ProcessLookupError:
                pass
            nudged = True
        if mono - t0_mono >= wait_s:
            log(f"suspend: did not engage within {int(wait_s)}s — staying awake")
            try:
                os.kill(writer, signal.SIGKILL)
            except ProcessLookupError:
                pass
            _run_hook("post-resume hook", post_hook)
            return None


# ---------------------------------------------------------------------------
# wake actions (shared by daemon and `check`/`simulate`)
# ---------------------------------------------------------------------------
class Runtime:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.holding = False
        self.log_offset = None
        self.last_active = time.time()
        self.settle_until = 0.0
        self.sleep_start: float | None = None
        self.alarm_at: float | None = None

    def arm(self, epoch: float) -> None:
        try:
            set_rtc_alarm(self.cfg["rtc_wakealarm"], int(epoch))
            self.alarm_at = float(int(epoch))
        except Exception as e:  # noqa: BLE001
            log(f"rtc: cannot arm alarm ({e})")
            self.alarm_at = None

    def refresh_alarm(self, now: float) -> None:
        """Keep an alarm armed while awake so a manual suspend still wakes."""
        if self.alarm_at is None or self.alarm_at - now < 60:
            self.arm(now + self.cfg["interval_s"])

    def _set_hold(self, on: bool) -> None:
        p = Path(self.cfg["hold_file"])
        try:
            if on:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(time.strftime("%Y-%m-%d %H:%M:%S"))
            elif p.exists():
                p.unlink()
        except OSError:
            pass

    def ensure_control(self) -> None:
        """Create the world-writable control files (any local user may write)."""
        for key in ("request_file", "wake_reply_file"):
            p = Path(self.cfg.get(key) or "")
            if not str(p) or str(p) == ".":
                continue
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                if p.is_dir():
                    # Docker creates a missing bind-mount source as a DIRECTORY;
                    # the control/marker paths have to be files
                    p.rmdir()
                if not p.exists():
                    p.write_text("")
                os.chmod(p, 0o666)
            except OSError as e:
                log(f"control: cannot prepare {p} ({e})")

    def _set_wake_reply(self, on: bool) -> None:
        """Marker for the Hermes plugin that swallows the first Telegram message.

        Written (non-empty) just before the machine sleeps; the sleepwake-wake-reply
        plugin consumes and clears it for the first Telegram message after the wake,
        so that message gets the automated "Computer waking up" notice instead of an
        LLM turn. Cleared here at the end of the wake checks when there was no
        incoming message (so a later message is treated normally)."""
        p = Path(self.cfg.get("wake_reply_file") or "")
        if not str(p) or str(p) == ".":
            return
        try:
            if on:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(str(int(time.time())))
                os.chmod(p, 0o666)
            elif p.exists() and p.read_text().strip():
                p.write_text("")
        except OSError as e:
            log(f"wake-reply marker: cannot update {p} ({e})")

    def take_request(self) -> str:
        """Request text when someone asked for a suspend/reboot ('' if none).

        /run/sleepwake/control: any content = suspend now; content starting with
        'reboot' = reboot now."""
        p = Path(self.cfg.get("request_file") or "")
        try:
            if p.exists():
                text = p.read_text().strip()
                if text:
                    p.write_text("")
                    return text
        except OSError:
            pass
        return ""

    def suspend_now(self, why: str) -> float | None:
        """Arm the alarm, sleep, run the wake checks. Returns seconds slept or None."""
        wall = time.time()
        self.sleep_start = wall
        self.log_offset = gateway_log_size(self.cfg)
        self._set_wake_reply(True)
        wake_at = wall + self.cfg["interval_s"] + float(self.cfg.get("alarm_margin_s", 0))
        self.arm(wake_at)
        log(f"{why} -> suspending; next wake at "
            f"{time.strftime('%H:%M:%S', time.localtime(wake_at))}")
        if self.alarm_at is None:
            log("no RTC alarm armed — refusing to suspend")
            self._set_wake_reply(False)
            self.last_active = time.time()
            return None
        alarm_deadline = self.alarm_at
        slept = suspend_and_wait(self.cfg)
        if slept is None:
            # no sleep happened (hook failed / kernel refused): don't leave the
            # wake-reply marker behind to swallow a message while still awake
            self._set_wake_reply(False)
            log("suspend did not happen — staying awake (backing off 60 s)")
            self.last_active = time.time() - self.cfg["idle_timeout_s"] + 60
            return None
        log(f"resumed after {int(slept)}s")
        self.on_resume(classify_wake(time.time(), alarm_deadline))
        return slept

    def on_resume(self, woke_by: str = "unknown") -> None:
        cfg = self.cfg
        now = time.time()
        if self.holding:
            log("holding ended (machine was suspended)")
        self.holding = False
        self._set_hold(False)
        self.arm(now + cfg["interval_s"])
        log(f"woke at {time.strftime('%H:%M:%S', time.localtime(now))} — running wake checks")

        net_ok = wait_for_network(cfg, 45)
        if not net_ok:
            log("network not reachable after 45 s — flag check skipped")

        window_start = self.sleep_start if self.sleep_start is not None else (now - cfg["interval_s"] - 5)
        cron_info = check_cron(cfg, window_start)
        self.sleep_start = None

        flag_true, raw = (False, "")
        provider = (cfg["flag"].get("provider") or "ntfy").lower()
        if net_ok:
            if provider == "telegram":
                # pending_update_count is instant; retry briefly in case the
                # network just came up
                for attempt in range(3):
                    flag_true, raw = telegram_flag(cfg, window_start, log_offset=self.log_offset)
                    if flag_true or raw == "no new message":
                        break
                    time.sleep(0.5)
                log(f"flag: telegram -> {raw or 'no new message'}")
            else:
                flag_true, raw = read_flag(cfg)
                log(f"flag: latest value is {raw!r}")

        if flag_true:
            self.holding = True
            self._set_hold(True)
            if provider != "telegram":
                write_flag(cfg, "false")
            log("flag TRUE -> staying awake until suspended")
            caught = []
            if cron_info:
                caught = list(dict.fromkeys(cron_info.get("ran", []) +
                                            [n for n in cron_info.get("scheduled_during_sleep", [])
                                             if n not in cron_info.get("ran", []) and
                                             n not in cron_info.get("not_finished", [])]))
            tg = cfg.get("telegram") or {}
            text = tg.get("wake_text") or "Computer waking up — staying awake until you suspend me."
            text = f"{text} ({time.strftime('%H:%M', time.localtime())})"
            if caught:
                text += "\nCaught up while asleep: " + ", ".join(caught) + "."
            if tg.get("on_flag", True):
                telegram_send(cfg, text)

        # ssh-listen wake path: a live listener connection is a local flag the
        # same as a provider flag (hold + stay awake), but no Telegram notice —
        # the connection itself is the signal.
        ssh_flag = ssh_flag_active(cfg)
        if ssh_flag and not flag_true:
            flag_true, raw = True, "ssh listener connection"
            self.holding = True
            self._set_hold(True)
            log("ssh listener flag -> staying awake until suspended")

        if not flag_true:
            # no message came in while we slept (or the plugin already consumed it):
            # don't leave the marker behind to swallow a later, normal message
            self._set_wake_reply(False)
        if not self.holding:
            if woke_by == "user":
                # woken early by a person (power button, keyboard, mouse, …):
                # do NOT go back to sleep on our own — stay awake until the next
                # explicit suspend (/suspend or `sleepwake.py request`)
                self.holding = True
                self._set_hold(True)
                log("woken by user input before the scheduled wake — staying awake until suspended")
            else:
                # nothing to do: allow the loop to re-sleep as soon as the short
                # settle pause is over (real activity seen from here on resets it)
                self.last_active = 0.0
        # The settle pause only protects a wake someone actually caused (user
        # input) or one that is staying awake anyway (flag/message). An alarm
        # wake with nothing pending re-sleeps at once — no reason to stay up.
        self.settle_until = (time.time() + cfg["settle_s"]
                             if (woke_by == "user" or self.holding) else 0.0)
        state = {"holding": self.holding, "woke_by": woke_by,
                 "last_resume_at": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                 "last_flag": raw, "last_cron": cron_info}
        save_state(state)


# ---------------------------------------------------------------------------
# daemon loop
# ---------------------------------------------------------------------------
def run_daemon(cfg: dict, test_cycles: int | None = None, dry_run: bool = False,
               test_max_attempts: int = 2, test_timeout_s: float | None = None) -> int:
    rt = Runtime(cfg)
    rt.ensure_control()
    start_ssh_listener(cfg)
    rt.arm(time.time() + cfg["interval_s"])
    log(f"daemon started v{VERSION}: sleep {cfg['interval_s']}s, settle {cfg['settle_s']}s, "
        f"idle timeout {cfg['idle_timeout_s']}s{' [dry-run]' if dry_run else ''}")
    t_start = time.time()
    failed_attempts = 0

    def _count_failed_suspend() -> int | None:
        """Test mode only: stop after repeated failed suspend attempts."""
        nonlocal failed_attempts
        failed_attempts += 1
        if test_cycles is not None and failed_attempts >= test_max_attempts:
            log(f"selftest failed: suspend did not happen after {failed_attempts} attempts — staying awake")
            return 1
        return None
    prev_wall, prev_mono = time.time(), time.monotonic()
    prev_susp = suspended_total()
    boot_grace_logged = False
    cycles = 0
    while True:
        time.sleep(cfg["poll_s"])
        wall, mono = time.time(), time.monotonic()
        if test_timeout_s is not None and time.time() - t_start > test_timeout_s:
            log(f"selftest failed: no completed sleep/wake cycle within {int(test_timeout_s)}s — exiting")
            return 1
        susp = suspended_total()
        if susp - prev_susp > 5:
            # we really were suspended (BOOTTIME−MONOTONIC only grows while
            # asleep; a wall-clock step cannot fake this)
            log("detected resume from an external suspend")
            rt.sleep_start = prev_wall
            rt.on_resume(classify_wake(wall, rt.alarm_at))
        prev_susp = susp
        prev_wall, prev_mono = wall, mono
        rt.log_offset = gateway_log_size(cfg)
        rt.refresh_alarm(wall)

        # an explicit "suspend now"/"reboot now" request (sleepwake request,
        # /suspend and /reboot quick commands)
        req = rt.take_request()
        if req:
            if req.lower().startswith("reboot"):
                if dry_run:
                    log("reboot requested [dry-run: ignored]")
                    continue
                log("reboot requested")
                # let a just-sent reply / caller finish before going down
                time.sleep(max(0.0, float(cfg.get("request_delay_s", 3))))
                try:
                    subprocess.run(["systemctl", "reboot", "--no-block"], timeout=20)
                except Exception as e:  # noqa: BLE001
                    log(f"reboot failed ({e})")
                continue
            if dry_run:
                log("suspend requested [dry-run: ignored]")
                continue
            log("suspend requested")
            # let a just-sent reply / caller finish before sleeping
            time.sleep(max(0.0, float(cfg.get("request_delay_s", 3))))
            if rt.suspend_now("requested"):
                prev_wall, prev_mono, prev_susp = time.time(), time.monotonic(), suspended_total()
                cycles += 1
                if test_cycles is not None and cycles >= test_cycles:
                    log(f"test cycles done ({cycles}) — exiting")
                    return 0
            else:
                rc = _count_failed_suspend()
                if rc is not None:
                    return rc
            continue

        if _boottime() < float(cfg.get("boot_grace_s", 300)):
            # freshly booted: give the user time to log in (and never let a
            # boot-time surprise put the machine to sleep before anyone can act)
            if not boot_grace_logged:
                log(f"boot grace: not auto-suspending for the first {int(cfg.get('boot_grace_s', 300))}s")
                boot_grace_logged = True
            rt.last_active = wall
            continue

        busy, why = human_activity(cfg)
        if busy:
            if wall - rt.last_active > 15:
                log(f"busy: {why}")
            rt.last_active = wall
        if rt.holding:
            continue
        if wall < rt.settle_until:
            continue
        wb = work_blocking(cfg)
        if wb:
            log(f"waiting: {wb}")
            continue
        if wall - rt.last_active >= cfg["idle_timeout_s"]:
            if dry_run:
                log(f"idle for {int(wall - rt.last_active) if rt.last_active else 0}s -> "
                    f"would suspend; next wake at "
                    f"{time.strftime('%H:%M:%S', time.localtime(wall + cfg['interval_s']))}")
                rt.last_active = wall
                continue
            why = f"idle for {int(wall - rt.last_active) if rt.last_active else 0}s"
            if rt.suspend_now(why):
                prev_wall, prev_mono, prev_susp = time.time(), time.monotonic(), suspended_total()
                cycles += 1
                if test_cycles is not None and cycles >= test_cycles:
                    log(f"test cycles done ({cycles}) — exiting")
                    return 0
            else:
                rc = _count_failed_suspend()
                if rc is not None:
                    return rc
            continue


# ---------------------------------------------------------------------------
# status / check / simulate / flag
# ---------------------------------------------------------------------------
def cmd_status(cfg: dict) -> int:
    busy, why = activity(cfg)
    print(f"busy={busy} reason={why}")
    print(f"holding={Path(cfg['hold_file']).exists()}  "
          f"rtc_alarm={_read(cfg['rtc_wakealarm']).strip() or 'none'}")
    try:
        st = json.loads((STATE_DIR / "state.json").read_text())
        print("state:", json.dumps(st, indent=2)[:1500])
    except (OSError, ValueError):
        print("state: (none yet)")
    try:
        r = subprocess.run(["systemctl", "is-active", SERVICE_NAME],
                           capture_output=True, text=True, timeout=5)
        print("service:", r.stdout.strip())
    except Exception:  # noqa: BLE001
        pass
    provider = (cfg["flag"].get("provider") or "ntfy").lower()
    if provider == "telegram":
        found, ts, when = last_telegram_inbound(cfg)
        pending = telegram_pending_updates(cfg)
        print(f"flag: provider=telegram, last inbound telegram message: {when or 'none'}, "
              f"pending at telegram: {pending if pending is not None else 'unknown'}")
    else:
        ok, val = read_flag(cfg)
        print(f"flag: value={val!r} ({'true' if ok else 'false'})")
    jobs = read_jobs(cfg) if (cfg.get("hermes") or {}).get("enabled") else []
    overdue = [j.get("name") for j in jobs if _job_due(j, time.time())]
    print(f"cron: {len(jobs)} job(s), overdue={overdue}, running={_running(cfg)}")
    sl = cfg.get("ssh_listen") or {}
    print(f"ssh_listen: enabled={bool(sl.get('enabled'))} port={sl.get('port')} "
          f"hold={Path(sl.get('hold_file') or '').exists()} flag={ssh_flag_active(cfg)}")
    print("tailscale_ips=" + ",".join(sorted(tailscale_ips())))
    return 0


def cmd_check(cfg: dict, since_minutes: float | None = None) -> int:
    """Run the wake actions once (no suspend): network wait, cron, flag, telegram."""
    rt = Runtime(cfg)
    rt.sleep_start = (time.time() - since_minutes * 60) if since_minutes is not None \
        else (time.time() - cfg["interval_s"] - 5)
    rt.on_resume()
    print(f"RESULT: holding={rt.holding} (would "
          f"{'STAY AWAKE until suspended' if rt.holding else 're-sleep after ' + str(cfg['settle_s']) + 's settle'})")
    return 0


def cmd_simulate(cfg: dict, sleep_seconds: float, since_minutes: float | None = None) -> int:
    """One simulated wake cycle: pretend to sleep, then run the wake actions."""
    log(f"simulate: pretending to sleep for {sleep_seconds:g}s")
    time.sleep(sleep_seconds)
    return cmd_check(cfg, since_minutes)


def cmd_request(cfg: dict, action: str = "suspend") -> int:
    """Ask the running daemon to suspend (or reboot) right now via the control file."""
    p = Path(cfg.get("request_file") or "")
    if not str(p) or str(p) == ".":
        print("no request_file configured", file=sys.stderr)
        return 1
    try:
        p.write_text(("reboot" if action == "reboot" else "suspend") + "\n")
    except OSError as e:
        print(f"cannot write {p}: {e}", file=sys.stderr)
        return 1
    if action == "reboot":
        print("reboot requested — the daemon reboots within a few seconds")
    else:
        print("suspend requested — the daemon sleeps within a few seconds")
    return 0


def cmd_selftest(cfg: dict) -> int:
    """One real sleep/wake cycle with short timings and no integrations."""
    test = json.loads(json.dumps(cfg))
    test.update({"interval_s": 20, "idle_timeout_s": 5, "settle_s": 3, "poll_s": 1,
                 "local_session_blocks": False, "request_delay_s": 1,
                 # keep the production hold/marker files out of the test: a hold
                 # file left by the service would keep the test daemon busy forever
                 "hold_file": f"/tmp/sleepwake-selftest-hold-{os.getpid()}",
                 "wake_reply_file": f"/tmp/sleepwake-selftest-marker-{os.getpid()}"})
    test["hermes"] = {"enabled": False, "home": "", "user": "", "bin": "", "cron_timeout_s": 60}
    test["telegram"] = {"token": "", "chat_id": "", "on_flag": False, "wake_text": ""}
    test["flag"] = {"provider": "ntfy", "url": ""}
    # keep the ssh listener out of the test too (port clash with a running daemon)
    test["ssh_listen"] = {"enabled": False, "port": 0,
                          "hold_file": f"/tmp/sleepwake-selftest-ssh-hold-{os.getpid()}",
                          "flag_file": f"/tmp/sleepwake-selftest-ssh-flag-{os.getpid()}"}
    print("SELFTEST: one real sleep/wake cycle now (wake alarm at interval + alarm_margin_s)", flush=True)
    rc = run_daemon(test, test_cycles=1,
                    test_timeout_s=20 + float(test.get("alarm_margin_s", 0)) + 300)
    print("SELFTEST PASS" if rc == 0 else "SELFTEST FAIL", flush=True)
    return rc


def cmd_ssh_listen_test(cfg: dict) -> int:
    """Verify the listener sets/clears hold+flag on connect/disconnect (no root).

    Binds an ephemeral port, runs the accept loop in a thread, connects a real
    client, and asserts the hold/flag files appear on connect and disappear on
    the last disconnect.
    """
    base = f"/tmp/sleepwake-ssh-listen-test-{os.getpid()}"
    test = json.loads(json.dumps(cfg))
    test["ssh_listen"] = {"enabled": True, "port": 0,
                          "hold_file": base + ".hold", "flag_file": base + ".flag"}
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(4)
    port = sock.getsockname()[1]
    threading.Thread(target=ssh_listener_loop, args=(test, sock),
                     daemon=True, name="ssh-listen-test").start()

    def wait_for(pred, timeout=3.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if pred():
                return True
            time.sleep(0.02)
        return False

    hold, flag = Path(test["ssh_listen"]["hold_file"]), Path(test["ssh_listen"]["flag_file"])
    ok = True
    client = socket.create_connection(("127.0.0.1", port), timeout=5)
    ok &= wait_for(lambda: hold.exists() and flag.exists())
    print(f"connect    -> hold={hold.exists()} flag={flag.exists()}")
    client.close()
    ok &= wait_for(lambda: not hold.exists() and not flag.exists())
    print(f"disconnect -> hold={hold.exists()} flag={flag.exists()}")
    sock.close()
    print("SSH-LISTEN TEST PASS" if ok else "SSH-LISTEN TEST FAIL", flush=True)
    return 0 if ok else 1


def cmd_flag(cfg: dict, action: str) -> int:
    if (cfg["flag"].get("provider") or "ntfy").lower() == "telegram":
        if action == "show":
            found, ts, when = last_telegram_inbound(cfg)
            print(f"flag provider is telegram: send any message in the Telegram chat to wake "
                  f"the machine. Last inbound message: {when or 'none'}")
            return 0
        print("flag provider is telegram: the flag is simply a new message in the chat — "
              "send one from Telegram instead of setting it here.", file=sys.stderr)
        return 1
    if action == "show":
        ok, val = read_flag(cfg)
        print(f"flag={val!r} ({'true' if ok else 'false'})  url={cfg['flag'].get('url')}")
        return 0
    if not write_flag(cfg, action):
        print("failed to write flag", file=sys.stderr)
        return 1
    print(f"flag set to {action!r}")
    return 0


# ---------------------------------------------------------------------------
# install / uninstall
# ---------------------------------------------------------------------------
UNIT_TEMPLATE = """[Unit]
Description=sleepwake: periodic-wake sleep manager (online wake flag + Hermes cron catch-up)
After=network-online.target multi-user.target
Wants=network-online.target
ConditionPathExists=/sys/class/rtc/rtc0/wakealarm

[Service]
Type=simple
ExecStart=/usr/bin/python3 {script} daemon --config {config}
Restart=always
RestartSec=5
RuntimeDirectory=sleepwake
RuntimeDirectoryMode=0755
StateDirectory=sleepwake
StateDirectoryMode=0755

[Install]
WantedBy=multi-user.target
"""


def _read_hermes_env(hermes_home: Path) -> tuple[str, str]:
    token, chat = "", ""
    for line in _read(hermes_home / ".env").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            if k.strip() == "TELEGRAM_BOT_TOKEN":
                token = v.strip().strip('"').strip("'")
            elif k.strip() == "TELEGRAM_ALLOWED_USERS":
                chat = v.strip().split(",")[0].strip()
    if token and not chat:
        try:
            cd = json.loads(_read(hermes_home / "channel_directory.json"))
            chat = cd["platforms"]["telegram"][0]["id"]
        except Exception:  # noqa: BLE001
            pass
    return token, chat


def fix_nvidia_suspend(script: str = "/usr/bin/nvidia-sleep.sh",
                       backup_path: str = "/usr/bin/nvidia-sleep.sh.orig-sleepwake") -> str:
    """Make NVIDIA's suspend script tolerate a hanging `chvt` (VT switch).

    On some desktops (proprietary driver, no KMS console) `chvt 63` blocks
    forever, so nvidia-suspend.service never finishes and the machine never
    suspends. Wrapping the chvt calls in `timeout 3 ... || true` keeps the
    NVIDIA suspend notification working without the hang."""
    p = Path(script)
    if not p.exists():
        return ""
    text = p.read_text()
    if "timeout 3 chvt" in text:
        return "already patched"
    if "chvt 63" not in text:
        return ""
    backup = Path(backup_path)
    if not backup.exists():
        shutil.copy2(p, backup)
    text = text.replace("        chvt 63\n", "        timeout 3 chvt 63 || true\n")
    text = text.replace('        chvt "${XORG_PID}"\n', '        timeout 3 chvt "${XORG_PID}" || true\n')
    p.write_text(text)
    p.chmod(0o755)
    return "patched (chvt calls now best-effort; backup at nvidia-sleep.sh.orig-sleepwake)"


def cmd_install(args) -> int:
    if os.geteuid() != 0:
        print("install needs root: run with sudo", file=sys.stderr)
        return 1
    systemd_present = Path("/run/systemd/system").exists() and shutil.which("systemctl")
    if not systemd_present:
        print("note: no systemd — installing without a service unit; use direct suspend")
    rtc = DEFAULTS["rtc_wakealarm"]
    if not Path(rtc).exists():
        print(f"warning: {rtc} not found — the daemon will refuse to sleep", file=sys.stderr)

    cfg = json.loads(json.dumps(DEFAULTS))
    cfg["interval_s"] = int(args.interval_s)
    cfg["idle_timeout_s"] = int(args.idle_timeout_s)
    cfg["settle_s"] = int(args.settle_s)
    cfg["poll_s"] = int(args.poll_s)
    if args.request_file:
        cfg["request_file"] = args.request_file
    if getattr(args, "wake_reply_file", None):
        cfg["wake_reply_file"] = args.wake_reply_file
    if getattr(args, "suspend_method", None):
        cfg["suspend_method"] = args.suspend_method



    # --- hermes ----------------------------------------------------------
    sudo_user = os.environ.get("SUDO_USER") or "root"
    hermes_home = Path(args.hermes_home or (Path(pwd.getpwnam(sudo_user).pw_dir) / ".hermes"))
    # A Hermes home normally has cron/jobs.json, but a profile with no cron jobs
    # yet may lack it; accept any of the other Hermes-home markers as well.
    hermes_markers = ("cron", ".env", "config.yaml", "logs", "channel_directory.json")
    hermes_present = any((hermes_home / m).exists() for m in hermes_markers)
    hermes_enabled = not args.no_hermes and (
        (hermes_home / "cron" / "jobs.json").exists() or hermes_present)
    hbin = args.hermes_bin or str(hermes_home / "hermes-agent" / ".hermes" / "bin" / "hermes")
    if not Path(hbin).exists():
        hbin = shutil.which("hermes") or hbin
    cfg["hermes"] = {"enabled": bool(hermes_enabled), "home": str(hermes_home),
                     "user": args.hermes_user or sudo_user, "bin": hbin,
                     "cron_timeout_s": int(args.cron_timeout_s),
                     "tick_command": args.hermes_tick_command or ""}

    # --- telegram --------------------------------------------------------
    token, chat = args.telegram_token or "", args.telegram_chat or ""
    if args.from_hermes and (not token or not chat):
        t2, c2 = _read_hermes_env(hermes_home)
        token, chat = token or t2, chat or c2
    if args.no_telegram:
        token, chat = "", ""
    if bool(token) != bool(chat):
        print("telegram needs both --telegram-token and --telegram-chat", file=sys.stderr)
        return 1
    cfg["telegram"] = {"token": token, "chat_id": str(chat), "on_flag": True,
                       "wake_text": args.wake_text}

    # --- flag provider ---------------------------------------------------
    provider = args.flag_provider
    if provider == "auto":
        provider = "telegram" if (hermes_enabled and token) else "ntfy"
    if provider == "telegram" and not (hermes_enabled and token):
        print("--flag-provider telegram needs Hermes (gateway log) and Telegram configured"
              f" [hermes home={hermes_home}, looks like a Hermes home={hermes_present},"
              f" hermes enabled={not args.no_hermes}, telegram token={'yes' if token else 'no'}]",
              file=sys.stderr)
        return 1
    topic = args.ntfy_topic or ("" if provider == "telegram" else f"sleepwake-{secrets.token_hex(8)}")
    server = args.ntfy_server.rstrip("/")
    cfg["flag"] = {"provider": provider,
                   "url": (f"{server}/{topic}" if provider == "ntfy" else "")}

    # --- write files -------------------------------------------------------
    src = Path(__file__).resolve()
    INSTALL_DIR.mkdir(parents=True, exist_ok=True)
    installed = INSTALL_DIR / "sleepwake.py"
    if src != installed.resolve():
        shutil.copy2(src, installed)
    installed.chmod(0o755)
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2) + "\n")
    os.chmod(CONFIG_PATH, 0o600)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    UNIT_PATH.parent.mkdir(parents=True, exist_ok=True)
    UNIT_PATH.write_text(UNIT_TEMPLATE.format(script=installed, config=CONFIG_PATH))
    ctl = [Path(cfg["request_file"]), Path(cfg.get("wake_reply_file") or "")]
    tmpfiles_lines = []
    for req in ctl:
        if not str(req) or str(req) == ".":
            continue
        if str(req).startswith("/run/"):
            tmpfiles_lines.append(f"f {req} 0666 root root -")
        else:
            # persistent path (e.g. /var/lib/sleepwake/control) so it can be bind-mounted
            # into a container even before the daemon starts
            req.parent.mkdir(parents=True, exist_ok=True)
            if req.is_dir():
                req.rmdir()          # docker made a dir for a missing bind-mount source
            if not req.exists():
                req.write_text("")
            os.chmod(req, 0o666)
    if tmpfiles_lines:
        tmpfiles = TMPFILES_PATH
        tmpfiles.parent.mkdir(parents=True, exist_ok=True)
        tmpfiles.write_text("# world-writable sleepwake control files: any local user (or a\n"
                            "# container with these paths bind-mounted) can ask for a\n"
                            "# suspend/reboot and consume the wake-reply marker\n"
                            + "".join(line + "\n" for line in tmpfiles_lines))

    # retire the older suspend-sentry helper if present
    for old in ("suspend-sentry",):
        if systemd_present and Path(f"/etc/systemd/system/{old}.service").exists():
            subprocess.run(["systemctl", "disable", "--now", old], capture_output=True)
            print(f"note: disabled old service {old}")

    if not args.no_fix_nvidia:
        msg = fix_nvidia_suspend()
        if msg:
            print(f"nvidia sleep script: {msg}")

    if systemd_present:
        subprocess.run(["systemctl", "daemon-reload"], check=False)
        if args.no_enable:
            print("installed (not started: --no-enable)")
        else:
            r = subprocess.run(["systemctl", "enable", "--now", SERVICE_NAME], capture_output=True, text=True)
            if r.returncode != 0:
                print(r.stderr.strip(), file=sys.stderr)
            time.sleep(1.5)
            act = subprocess.run(["systemctl", "is-active", SERVICE_NAME],
                                 capture_output=True, text=True).stdout.strip()
            print(f"service {SERVICE_NAME}: {act}")
    else:
        print("installed (no systemd: start with `python3 %s daemon` or a cron @reboot)" % installed)

    # --- summary -------------------------------------------------------------
    print()
    print("sleepwake installed.")
    print(f"  sleeps {cfg['interval_s']}s, wakes, checks cron + flag, then sleeps again "
          f"(settle {cfg['settle_s']}s); stays awake only when the flag is set or in use")
    print(f"  Hermes cron catch-up: {'on' if cfg['hermes']['enabled'] else 'off'}"
          + (f"  ({hermes_home}, user {cfg['hermes']['user']})" if cfg['hermes']['enabled'] else ""))
    if cfg["hermes"].get("tick_command"):
        print(f"  cron tick fallback : {cfg['hermes']['tick_command']}")
    print(f"  suspend request file: {cfg['request_file']}")
    print(f"  Telegram notice: {'on' if token else 'off'}")
    print()
    if provider == "telegram":
        print("WAKE FLAG = a new Telegram message in your chat:")
        print(f"  send any message to the bot (chat {chat}) while the machine is asleep;")
        print(f"  on its next wake it sees the message, replies \"{args.wake_text}\",")
        print("  and stays awake until you suspend it again.")
    else:
        print("WAKE FLAG (set it to 'true' to wake the machine and keep it awake):")
        print(f"  topic URL : {server}/{topic}")
        print(f"  browser   : open {server}/{topic} and send the message: true")
        print(f"  terminal  : curl -d true {server}/{topic}")
        print(f"  phone     : subscribe to topic '{topic}' in the ntfy app, send: true")
        print("  (the machine resets the flag to 'false' when it acts on it)")
    print()
    print("Commands:")
    print(f"  sudo systemctl status {SERVICE_NAME}      # service state")
    print(f"  sudo python3 {installed} status           # what it sees right now")
    print(f"  sudo python3 {installed} simulate         # one simulated wake cycle, no suspend")
    print(f"  sudo python3 {installed} selftest         # one REAL sleep/wake cycle (short timings)")
    print(f"  python3 {installed} request               # suspend now")
    print(f"  sudo python3 {installed} flag show|true|false")
    print(f"  sudo python3 {installed} uninstall")
    print()
    print("  echo suspend > <request file>   # suspend now (no sudo); default /run/sleepwake/control")
    print("Telegram /suspend (Hermes quick command, no LLM call):")
    print("  hermes config set quick_commands.suspend.type exec")
    print("  hermes config set quick_commands.suspend.command 'echo suspend > /run/sleepwake/control && echo Suspending now'")
    print("  (in a container: bind-mount the request file and use its path in the command)")
    print("  systemctl --user reload hermes-gateway   # takes effect after the current turn")
    return 0


def cmd_uninstall(args) -> int:
    if os.geteuid() != 0:
        print("uninstall needs root: run with sudo", file=sys.stderr)
        return 1
    if shutil.which("systemctl"):
        subprocess.run(["systemctl", "disable", "--now", SERVICE_NAME], capture_output=True)
    for p in (UNIT_PATH, INSTALL_DIR / "sleepwake.py"):
        try:
            p.unlink()
        except OSError:
            pass
    try:
        INSTALL_DIR.rmdir()
    except OSError:
        pass
    if shutil.which("systemctl"):
        subprocess.run(["systemctl", "daemon-reload"], check=False)
    print("sleepwake uninstalled (config and state kept: /etc/sleepwake.json, /var/lib/sleepwake)")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="sleepwake", description=__doc__.split("\n")[0])
    ap.add_argument("--version", action="version", version=f"sleepwake {VERSION}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add_cfg(p):
        p.add_argument("--config", default=str(CONFIG_PATH))

    p = sub.add_parser("daemon", help="run the sleep/wake loop (used by the service)")
    add_cfg(p)
    p.add_argument("--test-cycles", type=int, default=None,
                   help="exit after N real suspend/resume cycles (for testing)")
    p.add_argument("--dry-run", action="store_true", help="log decisions, never suspend")

    for name in ("status", "flag", "uninstall", "request", "selftest", "ssh-listen-test"):
        p = sub.add_parser(name)
        add_cfg(p)
        if name == "flag":
            p.add_argument("action", choices=["show", "true", "false"])
        if name == "request":
            p.add_argument("action", nargs="?", choices=["suspend", "reboot"], default="suspend")

    p = sub.add_parser("check", help="run the wake actions once (no suspend)")
    add_cfg(p)
    p.add_argument("--since-minutes", type=float, default=None,
                   help="pretend the sleep started this many minutes ago (for testing)")

    p = sub.add_parser("simulate", help="one simulated wake cycle (sleep N s for real, suspend not called)")
    add_cfg(p)
    p.add_argument("--sleep-seconds", type=float, default=3.0)
    p.add_argument("--since-minutes", type=float, default=None)

    p = sub.add_parser("install", help="install config + systemd service (run with sudo)")
    p.add_argument("--interval-s", type=int, default=DEFAULTS["interval_s"],
                   help="sleep duration between wake-ups (default 900 s = 15 min)")
    p.add_argument("--idle-timeout-s", type=int, default=DEFAULTS["idle_timeout_s"],
                   help="real activity keeps the machine awake this long (default 600 s)")
    p.add_argument("--settle-s", type=int, default=DEFAULTS["settle_s"],
                   help="pause after the wake checks before re-sleeping (default 8 s)")
    p.add_argument("--poll-s", type=int, default=DEFAULTS["poll_s"])
    p.add_argument("--flag-provider", choices=["auto", "telegram", "ntfy"], default="auto",
                   help="how the wake flag is set: a new Telegram message (needs Hermes), "
                        "an ntfy topic, or auto (telegram when Hermes+Telegram are available)")
    p.add_argument("--wake-text", default=DEFAULTS["telegram"]["wake_text"],
                   help="Telegram reply sent by the wake program when the flag fires")
    p.add_argument("--ntfy-topic", default=None, help="ntfy topic name (default: random sleepwake-<hex>)")
    p.add_argument("--ntfy-server", default="https://ntfy.sh")
    p.add_argument("--telegram-token", default=None)
    p.add_argument("--telegram-chat", default=None)
    p.add_argument("--from-hermes", action="store_true",
                   help="read TELEGRAM_BOT_TOKEN / chat id from the Hermes home's .env")
    p.add_argument("--no-telegram", action="store_true")
    p.add_argument("--hermes-home", default=None)
    p.add_argument("--hermes-user", default=None)
    p.add_argument("--hermes-bin", default=None)
    p.add_argument("--hermes-tick-command", default=None,
                   help="shell command to run `hermes cron tick` when the gateway ticker is slow; "
                        "for a containerised Hermes: \"docker exec <ctr> hermes cron tick\"")
    p.add_argument("--wake-reply-file", default=None,
                   help="marker file set while asleep; the Hermes sleepwake-wake-reply plugin "
                        "consumes it for the first Telegram message after a wake (default "
                        "/run/sleepwake/first-message; e.g. /var/lib/sleepwake/first-message "
                        "so it can be bind-mounted into a container)")
    p.add_argument("--request-file", default=None,
                   help="file watched for suspend requests (default /run/sleepwake/control; "
                        "use e.g. /var/lib/sleepwake/control so it can be bind-mounted into a container)")
    p.add_argument("--no-hermes", action="store_true")
    p.add_argument("--cron-timeout-s", type=int, default=900)
    p.add_argument("--suspend-method", choices=["direct", "systemd"], default=None,
                   help="'systemd' (default) runs `systemctl suspend` so the distro's NVIDIA/other "
                        "suspend+resume services handle the hardware; 'direct' writes sleep_state "
                        "to /sys/power/state itself (fallback)")
    p.add_argument("--no-enable", action="store_true", help="write files but do not enable/start the service")
    p.add_argument("--no-fix-nvidia", action="store_true",
                   help="do not patch /usr/bin/nvidia-sleep.sh (chvt hang workaround)")
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "install":
        return cmd_install(args)
    if args.cmd == "uninstall":
        return cmd_uninstall(args)
    cfg = load_config(args.config)
    if args.cmd == "daemon":
        return run_daemon(cfg, test_cycles=args.test_cycles, dry_run=args.dry_run)
    if args.cmd == "status":
        return cmd_status(cfg)
    if args.cmd == "check":
        return cmd_check(cfg, args.since_minutes)
    if args.cmd == "simulate":
        return cmd_simulate(cfg, args.sleep_seconds, args.since_minutes)
    if args.cmd == "flag":
        return cmd_flag(cfg, args.action)
    if args.cmd == "request":
        return cmd_request(cfg, getattr(args, "action", "suspend") or "suspend")
    if args.cmd == "selftest":
        return cmd_selftest(cfg)
    if args.cmd == "ssh-listen-test":
        return cmd_ssh_listen_test(cfg)
    return 2


if __name__ == "__main__":
    sys.exit(main())
