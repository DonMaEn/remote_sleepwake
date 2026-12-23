"""Coverage tests part 3: daemon loop, CLI commands, install/uninstall, main."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import sleepwake as sw
from test_coverage import FakeTime, base_cfg


class StopLoop(Exception):
    pass


class DaemonTime(FakeTime):
    def __init__(self, stop_after=1_000, start_wall=1_700_000_000.0, start_mono=50_000.0):
        super().__init__(wall=start_wall, mono=start_mono)
        self.step = 1.0
        self.stop_after = stop_after

    def sleep(self, s):
        super().sleep(s)
        if self.sleep_calls >= self.stop_after:
            raise StopLoop()


def _daemon_env(monkeypatch, tmp_path, **cfg_over):
    cfg = base_cfg(tmp_path)
    cfg.update({"poll_s": 1, "interval_s": 10, "idle_timeout_s": 5, "settle_s": 1,
                "request_delay_s": 0, "boot_grace_s": 0, "alarm_margin_s": 0})
    cfg.update(cfg_over)
    bt = {"boot": 10_000.0, "susp": 0.0}
    monkeypatch.setattr(sw, "_boottime", lambda: bt["boot"])
    monkeypatch.setattr(sw, "suspended_total", lambda: bt["susp"])
    monkeypatch.setattr(sw, "human_activity", lambda c: (False, "idle"))
    monkeypatch.setattr(sw, "work_blocking", lambda c: None)
    monkeypatch.setattr(sw, "wait_for_network", lambda c, t=45: True)
    monkeypatch.setattr(sw, "check_cron", lambda c, since: None)
    monkeypatch.setattr(sw, "read_flag", lambda c: (False, ""))
    monkeypatch.setattr(sw, "save_state", lambda s: None)
    return cfg, bt


def test_daemon_idle_suspend_cycle(monkeypatch, tmp_path):
    ft = DaemonTime()
    monkeypatch.setattr(sw, "time", ft)
    cfg, bt = _daemon_env(monkeypatch, tmp_path)
    calls = []
    monkeypatch.setattr(sw, "suspend_and_wait", lambda c: calls.append(1) or 5.0)
    rc = sw.run_daemon(cfg, test_cycles=1)
    assert rc == 0 and calls == [1]


def test_daemon_request_paths(monkeypatch, tmp_path):
    ft = DaemonTime()
    monkeypatch.setattr(sw, "time", ft)
    cfg, bt = _daemon_env(monkeypatch, tmp_path)
    ran = []
    monkeypatch.setattr(sw.subprocess, "run", lambda *a, **k: ran.append(a[0]))

    # reboot request, dry-run: ignored, no subprocess
    Path(cfg["request_file"]).write_text("reboot\n")
    ft.stop_after = 4
    with pytest.raises(StopLoop):
        sw.run_daemon(cfg, dry_run=True)
    assert ran == []

    # reboot request for real
    ft2 = DaemonTime()
    monkeypatch.setattr(sw, "time", ft2)
    ft2.stop_after = 8
    Path(cfg["request_file"]).write_text("reboot\n")
    with pytest.raises(StopLoop):
        sw.run_daemon(cfg)
    assert ran and ran[0][:2] == ["systemctl", "reboot"]

    # reboot that fails to run
    ft3 = DaemonTime()
    monkeypatch.setattr(sw, "time", ft3)
    ft3.stop_after = 8
    Path(cfg["request_file"]).write_text("reboot\n")

    def boom(*a, **k):
        raise OSError("no systemctl")
    monkeypatch.setattr(sw.subprocess, "run", boom)
    with pytest.raises(StopLoop):
        sw.run_daemon(cfg)

    # suspend request, dry-run
    ft4 = DaemonTime()
    monkeypatch.setattr(sw, "time", ft4)
    ft4.stop_after = 4
    susp = []
    monkeypatch.setattr(sw, "suspend_and_wait", lambda c: susp.append(1) or 5.0)
    Path(cfg["request_file"]).write_text("suspend\n")
    with pytest.raises(StopLoop):
        sw.run_daemon(cfg, dry_run=True)
    assert susp == []

    # suspend request, real, one cycle
    ft5 = DaemonTime()
    monkeypatch.setattr(sw, "time", ft5)
    Path(cfg["request_file"]).write_text("suspend\n")
    assert sw.run_daemon(cfg, test_cycles=1) == 0 and len(susp) == 1


def test_daemon_boot_grace_and_busy_paths(monkeypatch, tmp_path):
    ft = DaemonTime()
    monkeypatch.setattr(sw, "time", ft)
    cfg, bt = _daemon_env(monkeypatch, tmp_path)
    bt["boot"] = 100.0            # below boot_grace_s (default 300)
    ft.stop_after = 5
    with pytest.raises(StopLoop):
        sw.run_daemon(cfg)

    # busy human activity + work_blocking + dry-run idle
    ft2 = DaemonTime()
    monkeypatch.setattr(sw, "time", ft2)
    cfg2, bt2 = _daemon_env(monkeypatch, tmp_path, idle_timeout_s=3)
    state = {"n": 0}

    def ha(c):
        state["n"] += 1
        return (True, "hold file")
    monkeypatch.setattr(sw, "human_activity", ha)
    ft2.stop_after = 20
    with pytest.raises(StopLoop):
        sw.run_daemon(cfg2)

    ft3 = DaemonTime()
    monkeypatch.setattr(sw, "time", ft3)
    cfg3, bt3 = _daemon_env(monkeypatch, tmp_path, idle_timeout_s=3)
    monkeypatch.setattr(sw, "human_activity", lambda c: (False, "idle"))
    monkeypatch.setattr(sw, "work_blocking", lambda c: "hermes cron job running (j)")
    ft3.stop_after = 20
    with pytest.raises(StopLoop):
        sw.run_daemon(cfg3)

    # dry-run idle -> "would suspend"
    ft4 = DaemonTime()
    monkeypatch.setattr(sw, "time", ft4)
    monkeypatch.setattr(sw, "work_blocking", lambda c: None)
    cfg4, bt4 = _daemon_env(monkeypatch, tmp_path, idle_timeout_s=3)
    ft4.stop_after = 20
    with pytest.raises(StopLoop):
        sw.run_daemon(cfg4, dry_run=True)


def test_daemon_external_resume_and_holding(monkeypatch, tmp_path):
    ft = DaemonTime()
    monkeypatch.setattr(sw, "time", ft)
    cfg, bt = _daemon_env(monkeypatch, tmp_path)
    resumed = []
    monkeypatch.setattr(sw.Runtime, "on_resume", lambda self, woke_by="unknown": resumed.append(woke_by))
    seq = {"i": 0}

    def susp():
        seq["i"] += 1
        return 0.0 if seq["i"] < 3 else 42.0
    monkeypatch.setattr(sw, "suspended_total", susp)
    ft.stop_after = 8
    with pytest.raises(StopLoop):
        sw.run_daemon(cfg)
    assert len(resumed) == 1

    # holding runtime: loop just spins
    class HoldingRuntime(sw.Runtime):
        def __init__(self, cfg):
            super().__init__(cfg)
            self.holding = True
    ft2 = DaemonTime()
    monkeypatch.setattr(sw, "time", ft2)
    monkeypatch.setattr(sw, "suspended_total", lambda: 0.0)
    monkeypatch.setattr(sw, "Runtime", HoldingRuntime)
    ft2.stop_after = 4
    with pytest.raises(StopLoop):
        sw.run_daemon(cfg)

    # settle window: wall < settle_until -> continue
    class SettleRuntime(sw.Runtime):
        def __init__(self, cfg):
            super().__init__(cfg)
            self.settle_until = time_far()
    ft3 = DaemonTime()
    monkeypatch.setattr(sw, "time", ft3)
    monkeypatch.setattr(sw, "Runtime", SettleRuntime)
    ft3.stop_after = 4
    with pytest.raises(StopLoop):
        sw.run_daemon(cfg)


def time_far():
    return 1e18


# ---------------------------------------------------------------------------
# status / check / simulate / request / selftest / flag
# ---------------------------------------------------------------------------
def test_cmd_status(monkeypatch, tmp_path, capsys):
    cfg = base_cfg(tmp_path)
    monkeypatch.setattr(sw, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(sw, "activity", lambda c: (False, "idle"))
    monkeypatch.setattr(sw, "tailscale_ips", lambda: {"100.1.2.3"})
    monkeypatch.setattr(sw, "_running", lambda c: [])
    monkeypatch.setattr(sw.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(stdout="active\n", stderr=""))
    assert sw.cmd_status(cfg) == 0
    out = capsys.readouterr().out
    assert "state: (none yet)" in out and "tailscale_ips=100.1.2.3" in out

    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "state.json").write_text(json.dumps({"holding": False}))
    cfg["flag"] = {"provider": "telegram", "url": ""}
    cfg["telegram"] = {"token": "tok", "chat_id": "1"}
    cfg["hermes"] = {"enabled": True, "home": str(tmp_path)}
    monkeypatch.setattr(sw, "last_telegram_inbound", lambda c: (True, 1.0, "w"))
    monkeypatch.setattr(sw, "telegram_pending_updates", lambda c: 2)
    assert sw.cmd_status(cfg) == 0
    out = capsys.readouterr().out
    assert "pending at telegram: 2" in out

    # systemctl failure path
    def boom(*a, **k):
        raise OSError("x")
    monkeypatch.setattr(sw.subprocess, "run", boom)
    cfg["flag"] = {"provider": "ntfy", "url": ""}
    monkeypatch.setattr(sw, "read_flag", lambda c: (False, ""))
    assert sw.cmd_status(cfg) == 0


def test_cmd_check_and_simulate(monkeypatch, tmp_path, capsys):
    cfg = base_cfg(tmp_path)
    monkeypatch.setattr(sw, "wait_for_network", lambda c, t=45: True)
    monkeypatch.setattr(sw, "check_cron", lambda c, s: None)
    monkeypatch.setattr(sw, "read_flag", lambda c: (False, ""))
    monkeypatch.setattr(sw, "save_state", lambda s: None)
    assert sw.cmd_check(cfg, 5) == 0
    assert "RESULT: holding=False" in capsys.readouterr().out

    ft = FakeTime()
    monkeypatch.setattr(sw, "time", ft)
    seen = {}
    monkeypatch.setattr(sw, "cmd_check", lambda c, since=None: seen.update(since=since) or 3)
    assert sw.cmd_simulate(cfg, 0, 7) == 3
    assert seen["since"] == 7


def test_cmd_request(monkeypatch, tmp_path, capsys):
    cfg = base_cfg(tmp_path)
    assert sw.cmd_request(cfg) == 0
    assert Path(cfg["request_file"]).read_text().strip() == "suspend"
    assert sw.cmd_request(cfg, "reboot") == 0
    assert Path(cfg["request_file"]).read_text().strip() == "reboot"
    assert sw.cmd_request(cfg, "reboot") == 0
    assert "reboot requested" in capsys.readouterr().out

    bad = base_cfg(tmp_path)
    bad["request_file"] = ""
    assert sw.cmd_request(bad) == 1
    bad2 = base_cfg(tmp_path)
    bad2["request_file"] = "/proc/sleepwake-test/req"
    assert sw.cmd_request(bad2) == 1


def test_cmd_selftest(monkeypatch, tmp_path, capsys):
    cfg = base_cfg(tmp_path)
    got = {}
    def fake_daemon(c, test_cycles=None, dry_run=False, **kw):
        got.update(c)
        got["kw"] = kw
        return 0
    monkeypatch.setattr(sw, "run_daemon", fake_daemon)
    assert sw.cmd_selftest(cfg) == 0
    assert got["interval_s"] == 20 and got["hermes"]["enabled"] is False
    assert got["kw"].get("test_timeout_s") == 20 + 180 + 300
    assert "SELFTEST PASS" in capsys.readouterr().out

    monkeypatch.setattr(sw, "run_daemon",
                        lambda c, test_cycles=None, dry_run=False, **kw: 1)
    assert sw.cmd_selftest(cfg) == 1
    assert "SELFTEST FAIL" in capsys.readouterr().out


def test_daemon_selftest_gives_up_after_failed_attempts(monkeypatch, tmp_path):
    ft = DaemonTime()
    monkeypatch.setattr(sw, "time", ft)
    cfg, bt = _daemon_env(monkeypatch, tmp_path, idle_timeout_s=3, boot_grace_s=0)
    monkeypatch.setattr(sw, "suspend_and_wait", lambda c: None)
    ft.stop_after = 1000
    assert sw.run_daemon(cfg, test_cycles=1, test_max_attempts=2) == 1

    # timeout path
    ft2 = DaemonTime()
    monkeypatch.setattr(sw, "time", ft2)
    cfg2, bt2 = _daemon_env(monkeypatch, tmp_path)
    class HoldingRuntime(sw.Runtime):
        def __init__(self, cfg):
            super().__init__(cfg)
            self.holding = True
    monkeypatch.setattr(sw, "Runtime", HoldingRuntime)
    ft2.stop_after = 1000
    assert sw.run_daemon(cfg2, test_cycles=1, test_timeout_s=3) == 1


def test_cmd_flag(monkeypatch, tmp_path, capsys):
    cfg = base_cfg(tmp_path, flag={"provider": "telegram", "url": ""})
    monkeypatch.setattr(sw, "last_telegram_inbound", lambda c: (True, 1.0, "w"))
    assert sw.cmd_flag(cfg, "show") == 0
    assert "flag provider is telegram" in capsys.readouterr().out
    assert sw.cmd_flag(cfg, "true") == 1

    cfg2 = base_cfg(tmp_path, flag={"provider": "ntfy", "url": "https://ntfy.sh/t"})
    monkeypatch.setattr(sw, "read_flag", lambda c: (True, "true"))
    assert sw.cmd_flag(cfg2, "show") == 0
    monkeypatch.setattr(sw, "write_flag", lambda c, v: True)
    assert sw.cmd_flag(cfg2, "true") == 0
    monkeypatch.setattr(sw, "write_flag", lambda c, v: False)
    assert sw.cmd_flag(cfg2, "true") == 1


def test_read_hermes_env(tmp_path):
    home = tmp_path / "hh"
    home.mkdir()
    (home / ".env").write_text('TELEGRAM_BOT_TOKEN="tok123"\nTELEGRAM_ALLOWED_USERS=111,222\n')
    assert sw._read_hermes_env(home) == ("tok123", "111")

    (home / ".env").write_text("TELEGRAM_BOT_TOKEN=abc\n")
    (home / "channel_directory.json").write_text(
        json.dumps({"platforms": {"telegram": [{"id": "999"}]}}))
    assert sw._read_hermes_env(home) == ("abc", "999")

    (home / "channel_directory.json").write_text("bad json")
    assert sw._read_hermes_env(home) == ("abc", "")

    empty = tmp_path / "empty"
    empty.mkdir()
    assert sw._read_hermes_env(empty) == ("", "")


def test_fix_nvidia_suspend(tmp_path):
    script = tmp_path / "nvidia-sleep.sh"
    backup = tmp_path / "nvidia-sleep.sh.orig"
    assert sw.fix_nvidia_suspend(str(tmp_path / "missing"), str(backup)) == ""
    script.write_text("#!/bin/sh\necho hi\n")
    assert sw.fix_nvidia_suspend(str(script), str(backup)) == ""
    script.write_text('#!/bin/sh\nfgconsole > f\n        chvt 63\n        chvt "${XORG_PID}"\n')
    msg = sw.fix_nvidia_suspend(str(script), str(backup))
    assert "patched" in msg
    text = script.read_text()
    assert "timeout 3 chvt 63 || true" in text and 'timeout 3 chvt "${XORG_PID}" || true' in text
    assert backup.exists()
    assert sw.fix_nvidia_suspend(str(script), str(backup)) == "already patched"


# ---------------------------------------------------------------------------
# install / uninstall
# ---------------------------------------------------------------------------
def _patched_paths(monkeypatch, tmp_path):
    monkeypatch.setattr(sw, "INSTALL_DIR", tmp_path / "lib" / "sleepwake")
    monkeypatch.setattr(sw, "UNIT_PATH", tmp_path / "sleepwake.service")
    monkeypatch.setattr(sw, "CONFIG_PATH", tmp_path / "sleepwake.json")
    monkeypatch.setattr(sw, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(sw, "TMPFILES_PATH", tmp_path / "tmpfiles.conf")
    monkeypatch.setattr(sw.os, "geteuid", lambda: 0)


def _fake_subprocess(monkeypatch, active="active", enable_rc=0):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        if "is-active" in cmd:
            return SimpleNamespace(returncode=0, stdout=active + "\n", stderr="")
        if "enable" in cmd:
            return SimpleNamespace(returncode=enable_rc, stdout="", stderr="enable failed")
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(sw.subprocess, "run", run)
    monkeypatch.setattr(sw.time, "sleep", lambda s: None)
    return calls


def test_install_telegram_provider(monkeypatch, tmp_path, capsys):
    _patched_paths(monkeypatch, tmp_path)
    calls = _fake_subprocess(monkeypatch)
    hh = tmp_path / "hh"
    (hh / "cron").mkdir(parents=True)
    (hh / "cron" / "jobs.json").write_text('{"jobs": []}')
    (hh / ".env").write_text('TELEGRAM_BOT_TOKEN=tok\nTELEGRAM_ALLOWED_USERS=12345\n')
    args = sw.build_parser().parse_args([
        "install", "--hermes-home", str(hh), "--from-hermes",
        "--flag-provider", "telegram", "--wake-text", "Wake up!", "--no-fix-nvidia",
        "--hermes-tick-command", "docker exec c hermes cron tick",
    ])
    assert sw.cmd_install(args) == 0
    cfg = json.loads((tmp_path / "sleepwake.json").read_text())
    assert cfg["telegram"]["token"] == "tok" and cfg["telegram"]["chat_id"] == "12345"
    assert cfg["flag"]["provider"] == "telegram"
    assert cfg["hermes"]["enabled"] is True
    assert cfg["hermes"]["tick_command"] == "docker exec c hermes cron tick"
    assert (tmp_path / "sleepwake.service").exists()
    tf = (tmp_path / "tmpfiles.conf").read_text()
    assert "f /run/sleepwake/control 0666 root root -" in tf
    assert "f /run/sleepwake/first-message 0666 root root -" in tf
    out = capsys.readouterr().out
    assert "sleepwake installed." in out and "WAKE FLAG = a new Telegram message" in out
    if shutil.which("systemctl"):
        assert any(c[:2] == ["systemctl", "daemon-reload"] for c in calls)


def test_install_ntfy_provider_and_options(monkeypatch, tmp_path, capsys):
    _patched_paths(monkeypatch, tmp_path)
    _fake_subprocess(monkeypatch)
    req = tmp_path / "persist" / "control"
    marker = tmp_path / "persist" / "first-message"
    args = sw.build_parser().parse_args([
        "install", "--no-hermes", "--flag-provider", "ntfy", "--ntfy-topic", "mytopic",
        "--ntfy-server", "https://ntfy.example/", "--request-file", str(req),
        "--wake-reply-file", str(marker), "--no-enable", "--no-fix-nvidia",
        "--suspend-method", "systemd", "--settle-s", "9", "--idle-timeout-s", "60",
        "--interval-s", "120", "--poll-s", "3",
    ])
    assert sw.cmd_install(args) == 0
    cfg = json.loads((tmp_path / "sleepwake.json").read_text())
    assert cfg["flag"] == {"provider": "ntfy", "url": "https://ntfy.example/mytopic"}
    assert cfg["interval_s"] == 120 and cfg["settle_s"] == 9 and cfg["poll_s"] == 3
    assert cfg["suspend_method"] == "systemd"
    assert cfg["telegram"]["token"] == ""
    assert req.exists() and (req.stat().st_mode & 0o777) == 0o666
    assert marker.exists()
    assert not (tmp_path / "tmpfiles.conf").exists()
    out = capsys.readouterr().out
    if shutil.which("systemctl"):
        assert "not started: --no-enable" in out
    else:
        assert "no systemd" in out
    assert "WAKE FLAG (set it to 'true'" in out

    # service enable fails -> stderr shown
    args2 = sw.build_parser().parse_args(["install", "--no-hermes", "--no-fix-nvidia",
                                          "--telegram-token", "t", "--telegram-chat", "c",
                                          "--flag-provider", "auto"])
    _fake_subprocess(monkeypatch, active="activating", enable_rc=1)
    assert sw.cmd_install(args2) == 0
    if shutil.which("systemctl"):
        assert "enable failed" in capsys.readouterr().err


def test_install_error_paths(monkeypatch, tmp_path):
    _patched_paths(monkeypatch, tmp_path)
    _fake_subprocess(monkeypatch)
    monkeypatch.setattr(sw.os, "geteuid", lambda: 1000)
    args = sw.build_parser().parse_args(["install", "--no-hermes"])
    assert sw.cmd_install(args) == 1

    _patched_paths(monkeypatch, tmp_path)
    args = sw.build_parser().parse_args(["install", "--no-hermes", "--telegram-token", "t"])
    assert sw.cmd_install(args) == 1
    args = sw.build_parser().parse_args(["install", "--no-hermes", "--flag-provider", "telegram"])
    assert sw.cmd_install(args) == 1


def test_uninstall(monkeypatch, tmp_path, capsys):
    _patched_paths(monkeypatch, tmp_path)
    _fake_subprocess(monkeypatch)
    lib = tmp_path / "lib" / "sleepwake"
    lib.mkdir(parents=True)
    (lib / "sleepwake.py").write_text("#")
    (tmp_path / "sleepwake.service").write_text("#")
    args = sw.build_parser().parse_args(["uninstall"])
    assert sw.cmd_uninstall(args) == 0
    assert not (tmp_path / "sleepwake.service").exists()
    assert not lib.exists()
    assert "uninstalled" in capsys.readouterr().out
    assert sw.cmd_uninstall(args) == 0        # missing files tolerated

    monkeypatch.setattr(sw.os, "geteuid", lambda: 1)
    assert sw.cmd_uninstall(args) == 1


# ---------------------------------------------------------------------------
# main()
# ---------------------------------------------------------------------------
def test_main_dispatch(monkeypatch, tmp_path):
    ap = sw.build_parser()
    assert ap.prog == "sleepwake"
    cfgp = tmp_path / "c.json"
    got = {}
    monkeypatch.setattr(sw, "load_config", lambda p: base_cfg(tmp_path))
    monkeypatch.setattr(sw, "cmd_status", lambda c: got.update(status=1) or 10)
    monkeypatch.setattr(sw, "cmd_check", lambda c, since: got.update(check=since) or 11)
    monkeypatch.setattr(sw, "cmd_simulate", lambda c, s, since: got.update(sim=(s, since)) or 12)
    monkeypatch.setattr(sw, "cmd_flag", lambda c, a: got.update(flag=a) or 13)
    monkeypatch.setattr(sw, "cmd_request", lambda c, a="suspend": got.update(req=a) or 14)
    monkeypatch.setattr(sw, "cmd_selftest", lambda c: got.update(self=1) or 15)
    monkeypatch.setattr(sw, "run_daemon",
                        lambda c, test_cycles=None, dry_run=False: got.update(
                            daemon=(test_cycles, dry_run)) or 16)
    monkeypatch.setattr(sw, "cmd_install", lambda a: 17)
    monkeypatch.setattr(sw, "cmd_uninstall", lambda a: 18)

    assert sw.main(["status", "--config", str(cfgp)]) == 10
    assert sw.main(["check", "--config", str(cfgp), "--since-minutes", "3"]) == 11
    assert got["check"] == 3.0
    assert sw.main(["simulate", "--config", str(cfgp), "--sleep-seconds", "1",
                    "--since-minutes", "2"]) == 12
    assert got["sim"] == (1.0, 2.0)
    assert sw.main(["flag", "show", "--config", str(cfgp)]) == 13
    assert got["flag"] == "show"
    assert sw.main(["request", "--config", str(cfgp)]) == 14
    assert got["req"] == "suspend"
    assert sw.main(["request", "reboot", "--config", str(cfgp)]) == 14
    assert got["req"] == "reboot"
    assert sw.main(["selftest", "--config", str(cfgp)]) == 15
    assert sw.main(["daemon", "--config", str(cfgp), "--test-cycles", "2", "--dry-run"]) == 16
    assert got["daemon"] == (2, True)
    assert sw.main(["install", "--no-hermes"]) == 17
    assert sw.main(["uninstall"]) == 18


def test_install_telegram_provider_without_cron_jobs_json(monkeypatch, tmp_path, capsys):
    """A Hermes home without cron/jobs.json (no cron jobs yet) still counts as Hermes."""
    _patched_paths(monkeypatch, tmp_path)
    _fake_subprocess(monkeypatch)
    hh = tmp_path / "hh2"
    (hh / "logs").mkdir(parents=True)
    (hh / "config.yaml").write_text("x: 1\n")
    args = sw.build_parser().parse_args([
        "install", "--hermes-home", str(hh), "--flag-provider", "telegram",
        "--telegram-token", "tok", "--telegram-chat", "42", "--no-fix-nvidia",
    ])
    assert sw.cmd_install(args) == 0
    cfg = json.loads((tmp_path / "sleepwake.json").read_text())
    assert cfg["hermes"]["enabled"] is True
    assert cfg["flag"]["provider"] == "telegram"

    # a directory that is not a Hermes home: diagnose in the error
    empty = tmp_path / "empty"
    empty.mkdir()
    args2 = sw.build_parser().parse_args([
        "install", "--hermes-home", str(empty), "--flag-provider", "telegram",
        "--telegram-token", "tok", "--telegram-chat", "42", "--no-fix-nvidia",
    ])
    assert sw.cmd_install(args2) == 1
    err = capsys.readouterr().err
    assert "looks like a Hermes home=False" in err



def test_telegram_flag_uses_gateway_log_byte_offset(monkeypatch, tmp_path):
    """Wake-flag detection must not depend on the timezone of whoever wrote
    gateway.log (Hermes in Docker logs in UTC): only bytes appended after the
    offset recorded before sleeping count."""
    cfg = sw.load_config()
    home = tmp_path / "hermes"
    (home / "logs").mkdir(parents=True)
    log = home / "logs" / "gateway.log"
    cfg["hermes"]["home"] = str(home)
    monkeypatch.setattr(sw, "telegram_pending_updates", lambda c: 0)
    log.write_text("2026-12-21 10:00:00,000 INFO gateway.run: inbound message: platform=telegram user=old chat=x\n")
    off = sw.gateway_log_size(cfg)
    assert off == log.stat().st_size
    # nothing new since the offset -> False
    assert sw.telegram_flag(cfg, 0, log_offset=off) == (False, "no new message")
    # a new line appended, with a UTC (or any) timestamp -> True regardless of clock
    with open(log, "a") as f:
        f.write("2099-12-31 23:59:59,999 INFO gateway.run: inbound message: platform=telegram user=x chat=x\n")
    hit, why = sw.telegram_flag(cfg, 0, log_offset=off)
    assert hit and "after wake" in why
    # non-telegram lines appended do not trigger
    off2 = sw.gateway_log_size(cfg)
    with open(log, "a") as f:
        f.write("2099-12-31 23:59:59,999 INFO gateway.run: response ready: platform=telegram\n")
    assert sw.telegram_flag(cfg, 0, log_offset=off2) == (False, "no new message")
    # rotated (smaller) log: scanned from the start
    log.write_text("2026-12-21 10:00:00,000 INFO gateway.run: inbound message: platform=telegram user=x chat=x\n")
    hit, why = sw.telegram_flag(cfg, 0, log_offset=10**9)
    assert hit
    # missing log file
    log.unlink()
    assert sw.telegram_flag(cfg, 0, log_offset=5) == (False, "no new message")
    assert sw.gateway_log_size(cfg) is None


def test_alarm_wake_without_flag_skips_settle(monkeypatch, tmp_path):
    """No user input and nothing pending: re-sleep immediately (no settle wait)."""
    ft = DaemonTime()
    monkeypatch.setattr(sw, "time", ft)
    cfg, bt = _daemon_env(monkeypatch, tmp_path, settle_s=8, boot_grace_s=0)
    monkeypatch.setattr(sw, "wait_for_network", lambda c, t=45: True)
    monkeypatch.setattr(sw, "check_cron", lambda c, s: None)
    monkeypatch.setattr(sw, "telegram_flag",
                        lambda c, since, log_offset=None: (False, "no new message"))
    rt = sw.Runtime(cfg)
    rt.last_active = 0.0
    rt.sleep_start = ft.wall - 900
    rt.on_resume("alarm")
    assert rt.holding is False
    assert rt.settle_until == 0.0


def test_user_wake_keeps_settle(monkeypatch, tmp_path):
    ft = DaemonTime()
    monkeypatch.setattr(sw, "time", ft)
    cfg, bt = _daemon_env(monkeypatch, tmp_path, settle_s=8, boot_grace_s=0)
    monkeypatch.setattr(sw, "wait_for_network", lambda c, t=45: True)
    monkeypatch.setattr(sw, "check_cron", lambda c, s: None)
    monkeypatch.setattr(sw, "telegram_flag",
                        lambda c, since, log_offset=None: (False, "no new message"))
    rt = sw.Runtime(cfg)
    rt.sleep_start = ft.wall - 5
    rt.on_resume("user")
    assert rt.holding is True
    assert rt.settle_until == ft.wall + 8
