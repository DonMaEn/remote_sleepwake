"""Broad unit tests for sleepwake.py (target: >= 90% line coverage).

Everything external (network, systemctl, loginctl/logind, the RTC file) is
monkeypatched or redirected to tmp_path so the tests are fast and side-effect
free.
"""

from __future__ import annotations

import io
import json
import os
import time as _realtime
from pathlib import Path
from types import SimpleNamespace

import pytest

import sleepwake as sw


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
class FakeResp:
    def __init__(self, data=b"", status=200):
        self._data = data
        self.status = status

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeTime:
    """Stand-in for the time module in sw: controllable wall/mono clocks."""

    def __init__(self, wall=1_000_000.0, mono=100.0):
        self.wall = wall
        self.mono = mono
        self.step = 0.0
        self.sleep_calls = 0

    def time(self):
        return self.wall

    def monotonic(self):
        return self.mono

    def sleep(self, s):
        self.sleep_calls += 1
        self.wall += self.step if self.step else s
        self.mono += s

    def strftime(self, *a):
        return _realtime.strftime(*a)

    def localtime(self, *a):
        return _realtime.localtime(*a)

    def strptime(self, *a):
        return _realtime.strptime(*a)

    def mktime(self, *a):
        return _realtime.mktime(*a)

    CLOCK_BOOTTIME = _realtime.CLOCK_BOOTTIME
    CLOCK_MONOTONIC = _realtime.CLOCK_MONOTONIC

    def clock_gettime(self, clk):
        if clk == self.CLOCK_BOOTTIME:
            return 10000.0 + self.mono
        if clk == self.CLOCK_MONOTONIC:
            return self.mono
        return _realtime.clock_gettime(clk)


def base_cfg(tmp_path, **over):
    cfg = json.loads(json.dumps(sw.DEFAULTS))
    cfg["hold_file"] = str(tmp_path / "hold")
    cfg["request_file"] = str(tmp_path / "control")
    cfg["wake_reply_file"] = str(tmp_path / "first-message")
    cfg["rtc_wakealarm"] = str(tmp_path / "wakealarm")
    cfg["power_state_file"] = str(tmp_path / "power_state")
    cfg["hermes"] = dict(cfg["hermes"], enabled=False)
    cfg["telegram"] = dict(cfg["telegram"])
    cfg["flag"] = {"provider": "ntfy", "url": ""}
    cfg.update(over)
    return cfg


# ---------------------------------------------------------------------------
# small utilities
# ---------------------------------------------------------------------------
def test_log_prints(monkeypatch, capsys):
    sw.log("hello")
    out = capsys.readouterr().out
    assert "hello" in out and "[sleepwake" in out


def test_ts_edge_cases():
    assert sw._ts(None) is None
    assert sw._ts("") is None
    assert sw._ts(123) is None
    assert sw._ts("garbage") is None
    naive = sw._ts("2026-12-20T12:00:00")
    assert naive is not None
    assert sw._ts("2026-12-20T12:00:00Z") is not None


def test_read_success_and_default(tmp_path):
    p = tmp_path / "f"
    p.write_text("ok")
    assert sw._read(p) == "ok"
    assert sw._read(tmp_path / "missing", "dflt") == "dflt"


def test_http_get_and_post(monkeypatch):
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url
        seen["method"] = req.get_method()
        seen["data"] = req.data
        return FakeResp(b"body", 201)

    monkeypatch.setattr(sw.urllib.request, "urlopen", fake_urlopen)
    assert sw.http_get("http://x/y") == b"body"
    assert sw.http_post("http://x/z", b"d") == 201
    assert seen["method"] == "POST" and seen["data"] == b"d"


def test_load_config_merges_and_defaults(tmp_path):
    p = tmp_path / "c.json"
    assert sw.load_config(str(p))["interval_s"] == 900
    p.write_text(json.dumps({"interval_s": 42, "telegram": {"token": "t"}, "extra": 1}))
    cfg = sw.load_config(str(p))
    assert cfg["interval_s"] == 42
    assert cfg["telegram"]["token"] == "t"
    assert cfg["telegram"]["chat_id"] == ""      # merged with defaults
    assert cfg["extra"] == 1


def test_save_state(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "STATE_DIR", tmp_path / "state")
    sw.save_state({"a": 1})
    assert json.loads((tmp_path / "state" / "state.json").read_text()) == {"a": 1}
    # failure is swallowed
    monkeypatch.setattr(sw, "STATE_DIR", Path("/proc/nope/nope"))
    sw.save_state({"a": 2})


# ---------------------------------------------------------------------------
# telegram / flags
# ---------------------------------------------------------------------------
def test_last_telegram_inbound(tmp_path):
    cfg = base_cfg(tmp_path, hermes={"enabled": True, "home": str(tmp_path / "hh")})
    assert sw.last_telegram_inbound(cfg) == (False, None, "")
    logs = tmp_path / "hh" / "logs"
    logs.mkdir(parents=True)
    (logs / "gateway.log").write_text(
        "2026-12-20 10:00:00,000 INFO gateway.run: inbound message: platform=telegram user=1\n"
        "2026-12-20 13:37:00,000 INFO gateway.run: inbound message: platform=telegram user=1\n"
        "2026-99-99 99:99:99,000 INFO gateway.run: inbound message: platform=telegram user=1\n"
        "something else\n"
    )
    found, ts, when = sw.last_telegram_inbound(cfg)
    assert found and when == "2026-12-20 13:37:00" and ts is not None


def test_telegram_pending_updates(monkeypatch, tmp_path):
    cfg = base_cfg(tmp_path)
    assert sw.telegram_pending_updates(cfg) is None       # no token
    cfg["telegram"]["token"] = "tok"
    monkeypatch.setattr(sw, "http_get", lambda url, timeout=10: b'{"result":{"pending_update_count":3}}')
    assert sw.telegram_pending_updates(cfg) == 3

    def boom(url, timeout=10):
        raise OSError("down")
    monkeypatch.setattr(sw, "http_get", boom)
    assert sw.telegram_pending_updates(cfg) is None


def test_telegram_flag(monkeypatch, tmp_path):
    cfg = base_cfg(tmp_path, telegram={"token": "tok", "chat_id": "1"})
    monkeypatch.setattr(sw, "telegram_pending_updates", lambda c: 2)
    assert sw.telegram_flag(cfg, 0) == (True, "2 pending telegram message(s)")

    monkeypatch.setattr(sw, "telegram_pending_updates", lambda c: 0)
    monkeypatch.setattr(sw, "last_telegram_inbound", lambda c: (True, 1000.0, "t"))
    assert sw.telegram_flag(cfg, 999) == (True, "telegram message received t")
    assert sw.telegram_flag(cfg, 2000) == (False, "no new message")
    monkeypatch.setattr(sw, "last_telegram_inbound", lambda c: (False, None, ""))
    assert sw.telegram_flag(cfg, 0) == (False, "no new message")
    monkeypatch.setattr(sw, "telegram_pending_updates", lambda c: None)
    assert sw.telegram_flag(cfg, 0) == (False, "")        # API failed: inconclusive


def test_read_flag_ntfy_and_plain(monkeypatch, tmp_path):
    cfg = base_cfg(tmp_path, flag={"provider": "ntfy", "url": "https://ntfy.sh/t/"})
    assert sw.read_flag(base_cfg(tmp_path)) == (False, "")     # no url

    monkeypatch.setattr(sw.time, "sleep", lambda s: None)
    monkeypatch.setattr(sw, "http_get", lambda url, timeout=10: b"\n true \n")
    assert sw.read_flag(cfg) == (True, "true")

    # empty then failure then still empty -> False
    calls = {"n": 0}

    def flaky(url, timeout=10):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("x")
        return b""
    monkeypatch.setattr(sw, "http_get", flaky)
    assert sw.read_flag(cfg) == (False, "")

    cfg2 = base_cfg(tmp_path, flag={"provider": "plain", "url": "https://x/y"})
    monkeypatch.setattr(sw, "http_get", lambda url, timeout=10: b"YES")
    assert sw.read_flag(cfg2) == (True, "YES")


def test_write_flag_paths(monkeypatch, tmp_path):
    assert sw.write_flag(base_cfg(tmp_path), "true") is False       # no url
    seen = {}

    def fake_post(url, data, timeout=10, method="POST"):
        seen.update(url=url, data=data, method=method)
        return 200

    monkeypatch.setattr(sw, "http_post", fake_post)
    cfg = base_cfg(tmp_path, flag={"provider": "ntfy", "url": "https://ntfy.sh/t/"})
    assert sw.write_flag(cfg, "true") is True
    assert seen["url"] == "https://ntfy.sh/t" and seen["data"] == b"true"
    cfg2 = base_cfg(tmp_path, flag={"provider": "plain", "url": "https://x/y", "clear_method": "DELETE"})
    assert sw.write_flag(cfg2, "false") is True
    assert seen["method"] == "DELETE"

    def boom(url, data, timeout=10, method="POST"):
        raise OSError("x")
    monkeypatch.setattr(sw, "http_post", boom)
    assert sw.write_flag(cfg, "true") is False


def test_telegram_send(monkeypatch, tmp_path):
    assert sw.telegram_send(base_cfg(tmp_path), "hi") is False      # no token/chat
    cfg = base_cfg(tmp_path, telegram={"token": "tok", "chat_id": "42"})
    monkeypatch.setattr(sw.urllib.request, "urlopen", lambda req, timeout=15: FakeResp(b'{"ok": true}'))
    assert sw.telegram_send(cfg, "hi") is True

    def boom(req, timeout=15):
        raise OSError("x")
    monkeypatch.setattr(sw.urllib.request, "urlopen", boom)
    assert sw.telegram_send(cfg, "hi") is False


def test_wait_for_network(monkeypatch, tmp_path):
    cfg = base_cfg(tmp_path, flag={"provider": "ntfy", "url": "https://ntfy.sh/t"},
                   telegram={"token": "tok", "chat_id": "1"})
    monkeypatch.setattr(sw.time, "sleep", lambda s: None)
    ok = []

    def conn(addr, timeout=3):
        ok.append(addr)
        return SimpleNamespace(close=lambda: None)

    monkeypatch.setattr(sw.socket, "create_connection", conn)
    assert sw.wait_for_network(cfg, timeout=0.5) is True
    assert ok[0][0] == "ntfy.sh"

    def bad(addr, timeout=3):
        raise OSError("no")
    monkeypatch.setattr(sw.socket, "create_connection", bad)
    assert sw.wait_for_network(cfg, timeout=0.05) is False


# ---------------------------------------------------------------------------
# hermes cron
# ---------------------------------------------------------------------------
def _jobs_home(tmp_path, jobs):
    hh = tmp_path / "hh"
    (hh / "cron").mkdir(parents=True)
    (hh / "cron" / "jobs.json").write_text(json.dumps({"jobs": jobs}))
    return hh


def test_read_jobs_and_due(tmp_path):
    cfg = base_cfg(tmp_path, hermes={"enabled": True, "home": str(tmp_path / "nope")})
    assert sw.read_jobs(cfg) == []
    hh = _jobs_home(tmp_path, [
        {"id": "a", "name": "A", "enabled": True, "next_run_at": "2026-12-20T00:00:00+00:00"},
        {"id": "b", "name": "B", "enabled": False, "next_run_at": "2026-12-20T00:00:00+00:00"},
        {"id": "c", "name": "C", "enabled": True, "state": "paused",
         "next_run_at": "2026-12-20T00:00:00+00:00"},
        {"id": "d", "name": "D", "enabled": True, "next_run_at": "bad"},
        {"id": "e", "name": "E", "enabled": True, "next_run_at": "2099-01-01T00:00:00+00:00",
         "fire_claim": "claim1"},
    ])
    cfg = base_cfg(tmp_path, hermes={"enabled": True, "home": str(hh)})
    jobs, execdb = sw.hermes_cron_paths(cfg)
    assert jobs.name == "jobs.json" and execdb.name == "executions.db"
    now = sw._ts("2026-12-21T00:00:00+00:00")
    overdue = sw._overdue(cfg, now)
    assert [j["id"] for j in overdue] == ["a"]
    assert sw._running(cfg) == ["E"]
    # corrupt file
    (hh / "cron" / "jobs.json").write_text("{not json")
    assert sw.read_jobs(cfg) == []


def test_run_hermes_tick(monkeypatch, tmp_path):
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="ok\n", stderr="")

    monkeypatch.setattr(sw.subprocess, "run", fake_run)
    cfg = base_cfg(tmp_path, hermes={"enabled": True, "home": str(tmp_path),
                                     "tick_command": "docker exec ctr hermes cron tick"})
    assert sw.run_hermes_tick(cfg) is True
    assert calls[0][:2] == ["sh", "-c"]

    # no hermes binary on the host -> False
    cfg2 = base_cfg(tmp_path, hermes={"enabled": True, "home": str(tmp_path), "bin": "/nonexistent/hermes"})
    assert sw.run_hermes_tick(cfg2) is False

    # local hermes binary
    fakebin = tmp_path / "hermes"
    fakebin.write_text("#!/bin/sh\n")
    cfg3 = base_cfg(tmp_path, hermes={"enabled": True, "home": str(tmp_path), "bin": str(fakebin),
                                      "user": "root"})
    monkeypatch.setattr(sw.os, "geteuid", lambda: 0)
    assert sw.run_hermes_tick(cfg3) is True
    assert calls[-1][-2:] == ["cron", "tick"]

    # non-root user with euid 0 -> runuser wrapper
    cfg4 = base_cfg(tmp_path, hermes={"enabled": True, "home": str(tmp_path), "bin": str(fakebin),
                                      "user": "nobody"})
    assert sw.run_hermes_tick(cfg4) is True
    assert calls[-1][0] == "runuser"

    # unknown user -> home /root fallback
    cfg5 = base_cfg(tmp_path, hermes={"enabled": True, "home": str(tmp_path), "bin": str(fakebin),
                                      "user": "no-such-user-xyz"})
    assert sw.run_hermes_tick(cfg5) is True

    def boom(*a, **k):
        raise OSError("exec failed")
    monkeypatch.setattr(sw.subprocess, "run", boom)
    assert sw.run_hermes_tick(cfg5) is False
    assert sw.run_hermes_tick(cfg) is False


def test_check_cron(monkeypatch, tmp_path):
    cfg = base_cfg(tmp_path)
    assert sw.check_cron(cfg, None) is None                      # disabled

    cfg = base_cfg(tmp_path, hermes={"enabled": True, "home": str(tmp_path / "none")})
    assert sw.check_cron(cfg, None) is None                      # no store

    tnow = 1_700_000_000.0
    fmt = lambda e: _realtime.strftime("%Y-%m-%dT%H:%M:%S+00:00", _realtime.gmtime(e))

    def set_time(ft):
        monkeypatch.setattr(sw, "time", ft)

    # overdue jobs: both fire, none finishes within the (tiny) timeout
    hh = _jobs_home(tmp_path, [
        {"id": "a", "name": "A", "enabled": True, "next_run_at": fmt(tnow - 30)},
        {"id": "b", "name": "B", "enabled": True, "next_run_at": fmt(tnow - 60)},
    ])
    cfg = base_cfg(tmp_path, hermes={"enabled": True, "home": str(hh), "cron_timeout_s": 0.01})
    ft = FakeTime(wall=tnow, mono=100.0)
    set_time(ft)
    monkeypatch.setattr(sw, "run_hermes_tick", lambda c: True)
    info = sw.check_cron(cfg, tnow - 3600)
    assert set(info["overdue_at_wake"]) == {"A", "B"}
    assert set(info["scheduled_during_sleep"]) == {"A", "B"}
    assert info["not_finished"] == ["A", "B"]

    # none overdue
    hh2 = _jobs_home(tmp_path / "second", [
        {"id": "x", "name": "X", "enabled": True, "next_run_at": "2099-01-01T00:00:00+00:00"}])
    cfg2 = base_cfg(tmp_path, hermes={"enabled": True, "home": str(hh2)})
    ft2 = FakeTime(wall=tnow, mono=100.0)
    set_time(ft2)
    info2 = sw.check_cron(cfg2, tnow)
    assert info2["overdue_at_wake"] == []

    # overdue job that actually ran during the check
    calls = {"n": 0}

    def read_jobs2(c):
        calls["n"] += 1
        if calls["n"] <= 2:
            return [{"id": "a", "name": "A", "enabled": True, "next_run_at": fmt(tnow - 30)}]
        return [{"id": "a", "name": "A", "enabled": True, "next_run_at": "2099-01-01T00:00:00+00:00",
                 "last_run_at": fmt(tnow)}]
    monkeypatch.setattr(sw, "read_jobs", read_jobs2)
    ft3 = FakeTime(wall=tnow, mono=100.0)
    set_time(ft3)
    info3 = sw.check_cron(cfg, tnow - 3600)
    assert info3["ran"] == ["A"]
    assert info3["not_finished"] == []
