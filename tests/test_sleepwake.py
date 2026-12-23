import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import sleepwake as sw  # noqa: E402


def test_decode_ips():
    assert sw.decode_ipv4_hex("0100007F") == "127.0.0.1"
    assert sw.decode_ipv4_hex("34556264") == "100.98.85.52"
    assert sw.decode_ipv6_hex("00000000000000000000000001000000") == "::1"


SAMPLE = """\
  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode
   0: 00000000:0016 00000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 1 1 0000000000000000 100 0 0 10 0
   1: 34556264:0016 0101A8C0:9C40 01 00000000:00000000 00:00000000 00000000     0        0 2 1 0000000000000000 20 4 30 10 -1
   2: 34556264:223C 0A0000C8:99AA 01 00000000:00000000 00:00000000 00000000  1000        0 3 1 0000000000000000 20 4 30 10 -1
   3: 0101A8C0:0016 0101A8C0:9C41 01 00000000:00000000 00:00000000 00000000     0        0 4 1 0000000000000000 20 4 30 10 -1
"""


def test_parse_proc_and_filter():
    socks = sw.parse_proc_net_tcp(SAMPLE)
    assert len(socks) == 4
    assert socks[0]["state"] == "0A" and socks[0]["local_port"] == 22
    conns = sw.connections_on_ips(socks, {"100.98.85.52"})
    assert [(c["local_port"], c["remote_ip"]) for c in conns] == [
        (22, "192.168.1.1"), (8764, "200.0.0.10")]
    assert sw.connections_on_ips(socks, set()) == []


def test_session_is_busy():
    greeter = {"type": "x11", "remote": False, "active": True, "idle": True}
    desktop = {"type": "wayland", "remote": False, "active": True, "idle": False}
    ssh = {"type": "tty", "remote": True, "active": True, "idle": False}
    dormant = {"type": "x11", "remote": False, "active": False, "idle": False}
    assert sw.session_is_busy(greeter, True) is False
    assert sw.session_is_busy(desktop, True) is True
    assert sw.session_is_busy(desktop, False) is False
    assert sw.session_is_busy(ssh, True) is True
    assert sw.session_is_busy(dormant, True) is False


def _job(**kw):
    base = {"id": "j1", "name": "podcast", "enabled": True, "state": "scheduled",
            "next_run_at": "2000-01-01T00:00:00-06:00", "fire_claim": None}
    base.update(kw)
    return base


def test_job_due_rules():
    now = sw._ts("2026-01-01T00:00:00+00:00")
    assert sw._job_due(_job(), now) is True
    assert sw._job_due(_job(enabled=False), now) is False
    assert sw._job_due(_job(state="paused"), now) is False
    assert sw._job_due(_job(next_run_at="2999-01-01T00:00:00+00:00"), now) is False
    assert sw._job_due(_job(next_run_at=None), now) is False


def test_last_telegram_inbound_and_flag(tmp_path):
    home = tmp_path / "hermes"
    (home / "logs").mkdir(parents=True)
    log = home / "logs" / "gateway.log"
    log.write_text(
        "2026-12-20 12:31:48,842 INFO gateway.run: inbound message: platform=telegram "
        "user=h:x chat=h:x msg_len=78\n"
        "2026-12-20 13:58:05,859 INFO gateway.run: inbound message: platform=telegram "
        "user=h:x chat=h:x msg_len=1070\n")
    cfg = dict(sw.DEFAULTS)
    cfg["hermes"] = dict(cfg["hermes"], home=str(home))
    found, ts, when = sw.last_telegram_inbound(cfg)
    assert found is True and when == "2026-12-20 13:58:05"
    # a sleep window that started before that message -> flag TRUE
    hit, why = sw.telegram_flag(cfg, ts - 600)
    assert hit is True and "13:58:05" in why
    # a window that started after it -> no flag
    assert sw.telegram_flag(cfg, ts + 5) == (False, "")


def test_hold_file_is_activity(tmp_path):
    hold = tmp_path / "hold"
    cfg = dict(sw.DEFAULTS)
    cfg["hold_file"] = str(hold)
    cfg["hermes"] = dict(cfg["hermes"], enabled=False)
    orig = sw.local_sessions
    sw.local_sessions = lambda: []
    try:
        assert sw.activity(cfg) == (False, "idle")
        hold.write_text("x")
        busy, why = sw.activity(cfg)
        assert busy is True and why == "hold file"
    finally:
        sw.local_sessions = orig


def test_parse_iso_timestamps():
    assert sw._ts("2026-12-20T18:00:00-06:00") == sw._ts("2026-12-21T00:00:00+00:00")
    assert sw._ts("2026-12-20T18:00:00Z") is not None
    assert sw._ts("nonsense") is None


def test_suspend_method_systemd_dispatch(monkeypatch):
    monkeypatch.setattr(sw, "_suspend_via_systemd", lambda cfg: 12.5)
    cfg = dict(sw.DEFAULTS)
    cfg["suspend_method"] = "systemd"
    assert sw.suspend_and_wait(cfg) == 12.5


def test_systemd_suspend_resume_detected(monkeypatch):
    class P:
        stderr = None
        def __init__(self, *a, **k):
            pass
        def poll(self):
            return None
        def terminate(self):
            pass

    import time as _realtime

    class FT:
        def __init__(self):
            self.w, self.m, self.b, self.n = 1000.0, 100.0, 500.0, 0
        def strftime(self, *a):
            return _realtime.strftime(*a)
        def localtime(self, *a):
            return _realtime.localtime(*a)
        def time(self):
            return self.w
        def monotonic(self):
            return self.m
        def sleep(self, s):
            self.n += 1
            self.m += s
            self.w += s
            if self.n == 3:          # the machine slept 60 s between polls
                self.w += 60.0
                self.b += 60.0

    ft = FT()
    monkeypatch.setattr(sw, "time", ft)
    monkeypatch.setattr(sw.subprocess, "Popen", lambda *a, **k: P())
    monkeypatch.setattr(sw, "_boottime", lambda: ft.b)
    cfg = dict(sw.DEFAULTS)
    cfg["suspend_method"] = "systemd"
    slept = sw._suspend_via_systemd(cfg)
    assert slept is not None and 60 < slept < 80


def test_systemd_suspend_waits_after_rc0(monkeypatch):
    """`systemctl suspend` may return 0 before sleeping (delay inhibitor):
    the method must keep waiting for the boot-time jump, not report failure."""
    class P:
        stderr = None
        def __init__(self, *a, **k):
            pass
        def poll(self):
            return 0
        def terminate(self):
            pass

    import time as _realtime
    class FT:
        def __init__(self):
            self.w, self.m, self.b, self.n = 1000.0, 100.0, 500.0, 0
        def strftime(self, *a):
            return _realtime.strftime(*a)
        def localtime(self, *a):
            return _realtime.localtime(*a)
        def time(self):
            return self.w
        def monotonic(self):
            return self.m
        def sleep(self, s):
            self.n += 1
            self.m += s
            self.w += s
            if self.n == 8:          # sleep starts ~3 s after systemctl returned
                self.w += 20.0
                self.b += 20.0

    ft = FT()
    monkeypatch.setattr(sw, "time", ft)
    monkeypatch.setattr(sw.subprocess, "Popen", lambda *a, **k: P())
    monkeypatch.setattr(sw, "_boottime", lambda: ft.b)
    cfg = dict(sw.DEFAULTS)
    cfg["suspend_method"] = "systemd"
    slept = sw._suspend_via_systemd(cfg)
    assert slept is not None and 15 < slept < 40
