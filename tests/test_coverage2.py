"""Coverage tests part 2: activity detection, RTC, suspend paths, Runtime."""

from __future__ import annotations

import io
import json
import os
import time as _realtime
from pathlib import Path
from types import SimpleNamespace

import pytest

import sleepwake as sw
from test_coverage import FakeResp, FakeTime, base_cfg  # noqa: F401  (reuse helpers)


# ---------------------------------------------------------------------------
# activity detection
# ---------------------------------------------------------------------------
def test_decode_ip_helpers():
    assert sw.decode_ipv4_hex("0100007F") == "127.0.0.1"
    with pytest.raises(ValueError):
        sw.decode_ipv4_hex("0100")
    assert sw.decode_ipv6_hex("00000000000000000000000001000000") == "::1"
    with pytest.raises(ValueError):
        sw.decode_ipv6_hex("00")


def test_parse_proc_net_tcp_and_connections():
    text = (
        "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
        "   0: 0100007F:1F90 01010101:01BB 01 00000000:00000000 00:00000000 00000000  1000        0 1 1\n"
        "   bad line\n"
        "   1: zzzz:1 yyyy:2 01 0:0 0:0 0 0 0 2 2\n"
        "   2: 00000000000000000000000001000000:0AAA 00000000000000000000000001000000:0050 01 0:0 0:0 0 0 0 3 3\n"
    )
    socks = sw.parse_proc_net_tcp(text)
    assert len(socks) == 1
    assert socks[0]["local_port"] == 0x1F90 and socks[0]["local_ip"] == "127.0.0.1"
    socks6 = sw.parse_proc_net_tcp(text, ipv6=True)
    assert len(socks6) == 1 and socks6[0]["local_ip"] == "::1"
    conns = sw.connections_on_ips(socks, {"127.0.0.1"})
    assert len(conns) == 1
    assert sw.connections_on_ips(socks, {"10.0.0.1"}) == []


def test_tailscale_ips(monkeypatch):
    def run(cmd, **kw):
        return SimpleNamespace(stdout=json.dumps([{"addr_info": [{"local": "100.1.2.3"},
                                                                  {"family": "inet6"}]}]))
    monkeypatch.setattr(sw.subprocess, "run", run)
    assert sw.tailscale_ips() == {"100.1.2.3"}

    def boom(*a, **k):
        raise OSError("no ip")
    monkeypatch.setattr(sw.subprocess, "run", boom)
    assert sw.tailscale_ips() == set()


def test_local_sessions(monkeypatch):
    outputs = {
        ("list-sessions",): "1 1000 don 1000 manager - 979 - no -\n"
                            "c2 110 Debian-gdm 110 seat0 1278 greeter tty1 no -\n"
                            "x 1 x 1 -\n",
    }

    def run(cmd, **kw):
        if cmd[:2] == ["loginctl", "list-sessions"]:
            return SimpleNamespace(stdout=outputs[("list-sessions",)])
        sid = cmd[2]
        if sid == "1":
            return SimpleNamespace(stdout="x11\nyes\nyes\nno\n")
        if sid == "c2":
            return SimpleNamespace(stdout="tty\nno\nno\nyes\n")
        return SimpleNamespace(stdout="short\n")
    monkeypatch.setattr(sw.subprocess, "run", run)
    sessions = sw.local_sessions()
    assert [s["id"] for s in sessions] == ["1", "c2"]
    assert sessions[0] == {"id": "1", "type": "x11", "remote": True, "active": True, "idle": False}

    def raise_on_show(cmd, **kw):
        if cmd[:2] == ["loginctl", "list-sessions"]:
            return SimpleNamespace(stdout="1 1000 don\n")
        raise OSError("no")
    monkeypatch.setattr(sw.subprocess, "run", raise_on_show)
    assert sw.local_sessions() == []

    def raise_list(*a, **k):
        raise OSError("no loginctl")
    monkeypatch.setattr(sw.subprocess, "run", raise_list)
    assert sw.local_sessions() == []


def test_session_is_busy():
    s = {"type": "wayland", "remote": False, "active": True, "idle": False}
    assert sw.session_is_busy(s, True) is True
    assert sw.session_is_busy(s, False) is False
    assert sw.session_is_busy(dict(s, idle=True), True) is False
    assert sw.session_is_busy(dict(s, active=False), True) is False
    assert sw.session_is_busy({"type": "tty", "remote": True, "active": True, "idle": True}, False) is True
    assert sw.session_is_busy({"type": "tty", "remote": False, "active": True, "idle": False}, True) is False


def test_hermes_turn_busy(tmp_path):
    cfg = base_cfg(tmp_path, hermes={"enabled": False, "home": str(tmp_path)})
    assert sw.hermes_turn_busy(cfg) is None
    cfg["hermes"]["enabled"] = True
    assert sw.hermes_turn_busy(cfg) is None                        # no file
    (tmp_path / "gateway_state.json").write_text(json.dumps({"active_agents": 2}))
    assert "2" in sw.hermes_turn_busy(cfg)
    (tmp_path / "gateway_state.json").write_text(json.dumps({"active_agents": 0}))
    assert sw.hermes_turn_busy(cfg) is None
    (tmp_path / "gateway_state.json").write_text("{bad")
    assert sw.hermes_turn_busy(cfg) is None


def test_work_blocking(tmp_path, monkeypatch):
    cfg = base_cfg(tmp_path, hermes={"enabled": False, "home": str(tmp_path)})
    assert sw.work_blocking(cfg) is None
    cfg["hermes"]["enabled"] = True
    monkeypatch.setattr(sw, "_running", lambda c: ["job1"])
    assert sw.work_blocking(cfg) == "hermes cron job running (job1)"
    monkeypatch.setattr(sw, "_running", lambda c: [])
    assert sw.work_blocking(cfg) is None


def test_human_activity_and_activity(tmp_path, monkeypatch):
    cfg = base_cfg(tmp_path)
    monkeypatch.setattr(sw, "local_sessions", lambda: [])
    monkeypatch.setattr(sw, "hermes_turn_busy", lambda c: None)
    assert sw.human_activity(cfg) == (False, "idle")
    assert sw.activity(cfg) == (False, "idle")

    (tmp_path / "hold").write_text("x")
    assert sw.human_activity(cfg) == (True, "hold file")
    (tmp_path / "hold").unlink()

    monkeypatch.setattr(sw, "hermes_turn_busy", lambda c: "hermes turn in flight (active_agents=1)")
    assert sw.human_activity(cfg) == (True, "hermes turn in flight (active_agents=1)")
    monkeypatch.setattr(sw, "hermes_turn_busy", lambda c: None)

    monkeypatch.setattr(sw, "local_sessions",
                        lambda: [{"type": "wayland", "remote": False, "active": True, "idle": False}])
    assert sw.human_activity(cfg) == (True, "wayland session in use")

    # remote connections
    cfg["remote_connection_blocks"] = True
    monkeypatch.setattr(sw, "local_sessions",
                        lambda: [{"type": "tty", "remote": True, "active": True, "idle": True}])
    assert sw.human_activity(cfg) == (True, "remote login session")

    monkeypatch.setattr(sw, "local_sessions", lambda: [])
    monkeypatch.setattr(sw, "parse_proc_net_tcp", lambda text, ipv6=False: [
        {"state": "01", "local_ip": "100.1.1.1", "local_port": 22, "remote_ip": "1", "remote_port": 2}])
    monkeypatch.setattr(sw, "tailscale_ips", lambda: {"100.1.1.1"})
    assert sw.human_activity(cfg) == (True, "connection on 100.1.1.1:22")

    monkeypatch.setattr(sw, "parse_proc_net_tcp", lambda text, ipv6=False: [])
    assert sw.human_activity(cfg) == (False, "idle")

    # work blocking via activity()
    cfg["remote_connection_blocks"] = False
    monkeypatch.setattr(sw, "work_blocking", lambda c: "hermes cron job running (j)")
    assert sw.activity(cfg) == (True, "hermes cron job running (j)")


# ---------------------------------------------------------------------------
# RTC + hooks + suspend paths
# ---------------------------------------------------------------------------
def test_set_and_clear_rtc_alarm(tmp_path):
    p = tmp_path / "wakealarm"
    sw.set_rtc_alarm(str(p), 1234567)
    assert p.read_text().strip() == "1234567"
    sw.clear_rtc_alarm(str(p))
    assert p.read_text().strip() == "0"
    sw.clear_rtc_alarm(str(tmp_path / "missing-dir" / "x"))        # OSError swallowed
    with pytest.raises(OSError):
        sw.set_rtc_alarm(str(tmp_path / "missing-dir" / "x"), 1)


def test_spawn_state_writer(tmp_path):
    target = tmp_path / "power_state"
    pid = sw._spawn_state_writer(str(target), "mem")
    assert isinstance(pid, int)
    for _ in range(100):
        if target.exists() and target.read_text() == "mem":
            break
        _realtime.sleep(0.05)
    assert target.read_text() == "mem"
    # writer that cannot open the path just exits
    pid2 = sw._spawn_state_writer(str(tmp_path / "nodir" / "ps"), "mem")
    assert isinstance(pid2, int)


def test_nvidia_hooks(tmp_path):
    cfg = base_cfg(tmp_path, nvidia_sleep_hook=False)
    assert sw._nvidia_hooks(cfg) == (None, None)
    cfg = base_cfg(tmp_path)
    script = tmp_path / "nvidia-sleep.sh"
    script.write_text("#!/bin/sh\n")
    cfg["nvidia_sleep_script"] = str(script)
    assert sw._nvidia_hooks(cfg) == ([str(script), "suspend"], [str(script), "resume"])
    cfg["nvidia_sleep_script"] = str(tmp_path / "missing.sh")
    assert sw._nvidia_hooks(cfg) == (None, None)


def test_run_hook(monkeypatch):
    assert sw._run_hook("noop", None) is True
    assert sw._run_hook("ok", ["/bin/true"]) is True
    assert sw._run_hook("fail", ["/bin/false"]) is False
    assert sw._run_hook("missing", ["/nonexistent-binary-xyz"]) is False
    assert sw._run_hook("hung", ["/bin/sleep", "2"], timeout=0.2) is None


def test_clocks_and_wake_classification():
    assert sw._boottime() > 0
    assert sw.suspended_total() > -1.0  # boottime - monotonic, tiny float noise possible
    assert sw.classify_wake(1000.0, None) == "user"
    assert sw.classify_wake(1000.0, 1005.0) == "alarm"
    assert sw.classify_wake(1000.0, 1030.0) == "user"


def test_writer_alive(monkeypatch):
    assert sw._writer_alive(os.getpid()) is True
    assert sw._writer_alive(999_999_999) is False

    def perm(pid, sig):
        raise PermissionError()
    monkeypatch.setattr(sw.os, "kill", perm)
    assert sw._writer_alive(1) is True


def _sysd_cfg(tmp_path, **over):
    cfg = base_cfg(tmp_path, **over)
    cfg["suspend_method"] = "systemd"
    cfg["console_stall_s"] = 5
    cfg["suspend_wait_s"] = 10
    return cfg


class _Proc:
    def __init__(self, rcs=None, err=b""):
        self.rcs = list(rcs) if rcs is not None else [None]
        self.stderr = io.BytesIO(err)
        self.terminated = False
        self.i = 0

    def poll(self):
        rc = self.rcs[min(self.i, len(self.rcs) - 1)]
        self.i += 1
        return rc

    def terminate(self):
        self.terminated = True


def test_suspend_via_systemd_popen_failure(monkeypatch, tmp_path):
    def boom(*a, **k):
        raise OSError("no systemctl")
    monkeypatch.setattr(sw.subprocess, "Popen", boom)
    assert sw._suspend_via_systemd(_sysd_cfg(tmp_path)) is None


def test_suspend_via_systemd_rc_nonzero(monkeypatch, tmp_path):
    ft = FakeTime()
    monkeypatch.setattr(sw, "time", ft)
    monkeypatch.setattr(sw.subprocess, "Popen", lambda *a, **k: _Proc(rcs=[1], err=b"boom"))
    assert sw._suspend_via_systemd(_sysd_cfg(tmp_path)) is None


def test_suspend_via_systemd_never_kills_the_job(monkeypatch, tmp_path):
    """Giving up must NOT signal systemd-suspend.service: killing systemd-sleep
    while it freezes user.slice leaves the frozen sessions frozen forever."""
    ft = FakeTime()
    monkeypatch.setattr(sw, "time", ft)
    p = _Proc(rcs=[None])
    monkeypatch.setattr(sw.subprocess, "Popen", lambda *a, **k: p)
    killed = []
    monkeypatch.setattr(sw.subprocess, "run", lambda *a, **k: killed.append(a[0]))
    cfg = _sysd_cfg(tmp_path, console_stall_s=1.0, suspend_wait_s=2.0)
    assert sw._suspend_via_systemd(cfg) is None
    assert p.terminated is False
    assert killed == []


def test_suspend_via_systemd_rc0_then_sleep(monkeypatch, tmp_path):
    """rc==0 before sleeping: keep waiting; on resume the still-running
    systemctl is waited on and then terminated."""
    class FT(FakeTime):
        def __init__(self):
            super().__init__()
            self.b = 500.0
            self.n = 0

        def sleep(self, s):
            super().sleep(s)
            self.n += 1
            if self.n == 4:
                self.wall += 20.0
                self.b += 20.0
    ft = FT()
    monkeypatch.setattr(sw, "time", ft)
    p = _Proc(rcs=[0])
    monkeypatch.setattr(sw.subprocess, "Popen", lambda *a, **k: p)
    monkeypatch.setattr(sw, "_boottime", lambda: ft.b)
    cfg = _sysd_cfg(tmp_path, console_stall_s=1.0, suspend_wait_s=10.0)
    slept = sw._suspend_via_systemd(cfg)
    assert slept is not None


# ---------------------------------------------------------------------------
# suspend_and_wait (direct method)
# ---------------------------------------------------------------------------
class _DirectTime(FakeTime):
    def __init__(self, jump_at=None, jump=60.0):
        super().__init__()
        self.b = 400.0
        self.n = 0
        self.jump_at = jump_at
        self.jump = jump

    def sleep(self, s):
        super().sleep(s)
        self.n += 1
        if self.jump_at is not None and self.n == self.jump_at:
            self.wall += self.jump
            self.b += self.jump


def _direct_cfg(tmp_path, **over):
    cfg = base_cfg(tmp_path, **over)
    cfg["suspend_method"] = "direct"
    cfg.setdefault("nvidia_sleep_hook", False)
    if "nvidia_sleep_hook" not in over:
        cfg["nvidia_sleep_hook"] = False
    cfg["console_stall_s"] = 1.0
    cfg["suspend_wait_s"] = 2.0
    return cfg


def test_direct_suspend_sleeps_and_resumes(monkeypatch, tmp_path):
    ft = _DirectTime(jump_at=2, jump=60.0)
    monkeypatch.setattr(sw, "time", ft)
    monkeypatch.setattr(sw, "_boottime", lambda: ft.b)
    monkeypatch.setattr(sw, "_spawn_state_writer", lambda path, state: 4242)
    monkeypatch.setattr(sw, "_writer_alive", lambda pid: True)
    killed = []
    monkeypatch.setattr(sw.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    slept = sw.suspend_and_wait(_direct_cfg(tmp_path))
    assert slept is not None and 55 < slept < 70
    assert killed and killed[0][0] == 4242


def test_direct_suspend_writer_none(monkeypatch, tmp_path):
    ft = _DirectTime()
    monkeypatch.setattr(sw, "time", ft)
    monkeypatch.setattr(sw, "_boottime", lambda: ft.b)
    monkeypatch.setattr(sw, "_spawn_state_writer", lambda path, state: None)
    assert sw.suspend_and_wait(_direct_cfg(tmp_path)) is None


def test_direct_suspend_writer_dies(monkeypatch, tmp_path):
    ft = _DirectTime()
    monkeypatch.setattr(sw, "time", ft)
    monkeypatch.setattr(sw, "_boottime", lambda: ft.b)
    monkeypatch.setattr(sw, "_spawn_state_writer", lambda path, state: 11)
    monkeypatch.setattr(sw, "_writer_alive", lambda pid: False)
    assert sw.suspend_and_wait(_direct_cfg(tmp_path)) is None


def test_direct_suspend_nudge_then_sleep(monkeypatch, tmp_path):
    ft = _DirectTime(jump_at=4, jump=30.0)
    monkeypatch.setattr(sw, "time", ft)
    monkeypatch.setattr(sw, "_boottime", lambda: ft.b)
    monkeypatch.setattr(sw, "_spawn_state_writer", lambda path, state: 77)
    monkeypatch.setattr(sw, "_writer_alive", lambda pid: True)
    killed = []
    monkeypatch.setattr(sw.os, "kill", lambda pid, sig: killed.append(sig))
    slept = sw.suspend_and_wait(_direct_cfg(tmp_path))
    assert slept is not None


def test_direct_suspend_gives_up(monkeypatch, tmp_path):
    ft = _DirectTime()
    monkeypatch.setattr(sw, "time", ft)
    monkeypatch.setattr(sw, "_boottime", lambda: ft.b)
    monkeypatch.setattr(sw, "_spawn_state_writer", lambda path, state: 78)
    monkeypatch.setattr(sw, "_writer_alive", lambda pid: True)
    killed = []
    monkeypatch.setattr(sw.os, "kill", lambda pid, sig: killed.append(sig))
    assert sw.suspend_and_wait(_direct_cfg(tmp_path)) is None
    assert any(s == 9 or s == 15 for s in killed)      # SIGKILL or SIGTERM nudges


def test_direct_suspend_pre_hook_failures(monkeypatch, tmp_path):
    ft = _DirectTime()
    monkeypatch.setattr(sw, "time", ft)
    monkeypatch.setattr(sw, "_boottime", lambda: ft.b)
    script = tmp_path / "nvidia-sleep.sh"
    script.write_text("#!/bin/sh\n")
    cfg = _direct_cfg(tmp_path, nvidia_sleep_hook=True)
    cfg["nvidia_sleep_script"] = str(script)
    seq = []

    def hook(what, cmd, timeout=20):
        seq.append(what)
        return False
    monkeypatch.setattr(sw, "_run_hook", hook)
    assert sw.suspend_and_wait(cfg) is None          # refused twice
    assert len(seq) == 2

    seq.clear()

    def hook_hung(what, cmd, timeout=20):
        seq.append(what)
        return None
    monkeypatch.setattr(sw, "_run_hook", hook_hung)
    assert sw.suspend_and_wait(cfg) is None          # hung
    assert len(seq) == 1

    # retry succeeds -> proceeds to spawn (which fails -> None, post hook run)
    res = iter([False, True, None])

    def hook_mixed(what, cmd, timeout=20):
        v = next(res)
        seq.append((what, v))
        return v
    monkeypatch.setattr(sw, "_run_hook", hook_mixed)
    monkeypatch.setattr(sw, "_spawn_state_writer", lambda path, state: None)
    assert sw.suspend_and_wait(cfg) is None


# ---------------------------------------------------------------------------
# Runtime
# ---------------------------------------------------------------------------
def test_runtime_arm_refresh_hold_control(tmp_path, monkeypatch):
    cfg = base_cfg(tmp_path)
    rt = sw.Runtime(cfg)
    rt.arm(2000000)
    assert rt.alarm_at == 2000000.0 and Path(cfg["rtc_wakealarm"]).read_text().strip() == "2000000"

    # arm failure
    cfg_bad = base_cfg(tmp_path)
    cfg_bad["rtc_wakealarm"] = str(tmp_path / "nodir" / "wakealarm")
    rt_bad = sw.Runtime(cfg_bad)
    rt_bad.arm(5)
    assert rt_bad.alarm_at is None

    # refresh_alarm
    rt.arm(2000000)
    rt.refresh_alarm(1000000)                        # far in future -> untouched
    assert rt.alarm_at == 2000000.0
    rt.refresh_alarm(1999995)                        # < 60 s away -> re-armed
    assert rt.alarm_at == 1999995 + cfg["interval_s"]
    rt.alarm_at = None
    rt.refresh_alarm(500000)
    assert rt.alarm_at == 500000 + cfg["interval_s"]

    # hold file
    rt._set_hold(True)
    assert Path(cfg["hold_file"]).exists()
    rt._set_hold(False)
    assert not Path(cfg["hold_file"]).exists()
    rt._set_hold(False)                              # absent -> no error

    # ensure_control
    rt.ensure_control()
    assert Path(cfg["request_file"]).exists() and Path(cfg["wake_reply_file"]).exists()
    assert (Path(cfg["request_file"]).stat().st_mode & 0o777) == 0o666
    cfg_badc = base_cfg(tmp_path)
    cfg_badc["request_file"] = "/proc/sleepwake-test/control"
    rt_badc = sw.Runtime(cfg_badc)
    rt_badc.ensure_control()                         # logs, does not raise
    cfg_skip = base_cfg(tmp_path)
    cfg_skip["request_file"] = ""
    cfg_skip["wake_reply_file"] = "."
    sw.Runtime(cfg_skip).ensure_control()

    # wake reply marker
    rt._set_wake_reply(True)
    assert Path(cfg["wake_reply_file"]).read_text().strip() != ""
    rt._set_wake_reply(False)
    assert Path(cfg["wake_reply_file"]).read_text() == ""
    rt._set_wake_reply(False)                        # already empty
    cfg_badw = base_cfg(tmp_path)
    cfg_badw["wake_reply_file"] = "/proc/sleepwake-test/marker"
    sw.Runtime(cfg_badw)._set_wake_reply(True)
    cfg_skip2 = base_cfg(tmp_path)
    cfg_skip2["wake_reply_file"] = ""
    sw.Runtime(cfg_skip2)._set_wake_reply(True)

    # take_request
    assert rt.take_request() == ""
    Path(cfg["request_file"]).write_text("suspend\n")
    assert rt.take_request() == "suspend"
    assert Path(cfg["request_file"]).read_text() == ""
    cfg_badr = base_cfg(tmp_path)
    cfg_badr["request_file"] = "/proc/sleepwake-test/x"
    assert sw.Runtime(cfg_badr).take_request() == ""


def test_suspend_now_refuses_without_alarm(tmp_path, monkeypatch):
    cfg = base_cfg(tmp_path)
    rt = sw.Runtime(cfg)
    monkeypatch.setattr(sw, "set_rtc_alarm", lambda path, ep: (_ for _ in ()).throw(OSError("x")))
    assert rt.suspend_now("idle") is None
    assert rt.alarm_at is None
    assert Path(cfg["wake_reply_file"]).read_text() == ""


def test_runtime_suspend_now_success(monkeypatch, tmp_path):
    cfg = base_cfg(tmp_path)
    rt = sw.Runtime(cfg)
    monkeypatch.setattr(sw, "suspend_and_wait", lambda c: None)
    assert rt.suspend_now("idle") is None
    assert Path(cfg["wake_reply_file"]).read_text() == ""
    assert rt.last_active is not None

    monkeypatch.setattr(sw, "suspend_and_wait", lambda c: 123.4)
    rec = []
    monkeypatch.setattr(sw.Runtime, "on_resume", lambda self, woke_by="unknown": rec.append(woke_by))
    assert rt.suspend_now("requested") == 123.4
    assert rec == ["user"]


def _resume_cfg(tmp_path, **over):
    cfg = base_cfg(tmp_path)
    cfg.update(over)
    return cfg


def test_on_resume_ntfy_flag_and_cron(monkeypatch, tmp_path):
    cfg = _resume_cfg(tmp_path)
    rt = sw.Runtime(cfg)
    rt.holding = True
    rt.sleep_start = 111.0
    monkeypatch.setattr(sw, "wait_for_network", lambda c, t=45: True)
    cron_info = {"ran": ["A"], "not_finished": [], "scheduled_during_sleep": ["A", "B"]}
    monkeypatch.setattr(sw, "check_cron", lambda c, since: cron_info)
    monkeypatch.setattr(sw, "read_flag", lambda c: (True, "true"))
    wf = []
    monkeypatch.setattr(sw, "write_flag", lambda c, v: wf.append(v) or True)
    sent = []
    monkeypatch.setattr(sw, "telegram_send", lambda c, text: sent.append(text) or True)
    states = []
    monkeypatch.setattr(sw, "save_state", lambda s: states.append(s))
    rt.on_resume("alarm")
    assert rt.holding is True and Path(cfg["hold_file"]).exists()
    assert wf == ["false"]
    assert "Caught up while asleep: A, B." in sent[0]
    assert states[0]["woke_by"] == "alarm" and states[0]["last_flag"] == "true"
    assert rt.sleep_start is None


def test_on_resume_telegram_flag_false_re_sleeps(monkeypatch, tmp_path):
    cfg = _resume_cfg(tmp_path, telegram={"token": "tok", "chat_id": "1", "on_flag": True,
                                          "wake_text": "Computer waking up"})
    cfg["flag"] = {"provider": "telegram", "url": ""}
    rt = sw.Runtime(cfg)
    monkeypatch.setattr(sw, "wait_for_network", lambda c, t=45: True)
    calls = {"n": 0}

    def tg_flag(c, since, log_offset=None):
        calls["n"] += 1
        return (False, "")
    monkeypatch.setattr(sw, "telegram_flag", tg_flag)
    monkeypatch.setattr(sw, "check_cron", lambda c, since: None)
    monkeypatch.setattr(sw.time, "sleep", lambda s: None)
    rt.on_resume("alarm")
    assert calls["n"] == 3
    assert rt.holding is False and rt.last_active == 0.0
    assert not Path(cfg["hold_file"]).exists()


def test_on_resume_user_wake_holds(monkeypatch, tmp_path):
    cfg = _resume_cfg(tmp_path, flag={"provider": "ntfy", "url": "https://ntfy.sh/t"})
    rt = sw.Runtime(cfg)
    monkeypatch.setattr(sw, "wait_for_network", lambda c, t=45: True)
    monkeypatch.setattr(sw, "read_flag", lambda c: (False, ""))
    monkeypatch.setattr(sw, "check_cron", lambda c, since: None)
    rt.on_resume("user")
    assert rt.holding is True and Path(cfg["hold_file"]).exists()


def test_on_resume_no_network_no_notice(monkeypatch, tmp_path):
    cfg = _resume_cfg(tmp_path, telegram={"token": "tok", "chat_id": "1", "on_flag": False,
                                          "wake_text": "w"})
    cfg["flag"] = {"provider": "telegram", "url": ""}
    rt = sw.Runtime(cfg)
    monkeypatch.setattr(sw, "wait_for_network", lambda c, t=45: False)
    monkeypatch.setattr(sw, "check_cron", lambda c, since: None)
    monkeypatch.setattr(sw, "telegram_flag", lambda c, since, log_offset=None: (True, "1 pending telegram message(s)"))
    sent = []
    monkeypatch.setattr(sw, "telegram_send", lambda c, t: sent.append(t) or True)
    rt.on_resume("alarm")
    assert rt.holding is False and sent == []         # no net / no flag / on_flag False


def test_ensure_control_replaces_docker_created_directory(tmp_path):
    cfg = base_cfg(tmp_path)
    Path(cfg["wake_reply_file"]).mkdir()        # empty dir, as docker creates it
    sw.Runtime(cfg).ensure_control()
    assert Path(cfg["wake_reply_file"]).is_file()
    assert (Path(cfg["wake_reply_file"]).stat().st_mode & 0o777) == 0o666
    # non-empty directory: cannot fix, just logs
    cfg2 = base_cfg(tmp_path)
    d = Path(cfg2["request_file"] + "-dirreq")
    cfg2["request_file"] = str(d)
    d.mkdir()
    (d / "x").write_text("keep")
    sw.Runtime(cfg2).ensure_control()
    assert d.is_dir()
