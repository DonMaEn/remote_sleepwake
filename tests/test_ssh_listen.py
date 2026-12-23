"""SSH-listen wake path: listener hold/flag files, busy-signal wiring, and
the local flag file honored by check()/on_resume()."""
import socket
import threading
import time
from pathlib import Path

import sleepwake as sw  # noqa: E402


def _cfg(tmp_path, **sl_over):
    cfg = sw.load_config(str(tmp_path / "missing.json"))  # pure DEFAULTS
    cfg["hold_file"] = str(tmp_path / "hold")  # isolate from the host's hold file
    sl = dict(cfg["ssh_listen"])
    sl.update({"hold_file": str(tmp_path / "ssh-hold"),
               "flag_file": str(tmp_path / "ssh-flag")})
    sl.update(sl_over)
    cfg["ssh_listen"] = sl
    return cfg


def _wait(pred, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


def test_defaults_enabled_by_default():
    sl = sw.DEFAULTS["ssh_listen"]
    assert sl["enabled"] is True          # user decision 2026-12-22
    assert sl["port"] == 2222
    assert sl["hold_file"] and sl["flag_file"]


def test_listener_hold_and_flag_on_connect_disconnect(tmp_path):
    cfg = _cfg(tmp_path)
    hold, flag = Path(cfg["ssh_listen"]["hold_file"]), Path(cfg["ssh_listen"]["flag_file"])
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(4)
    port = sock.getsockname()[1]
    threading.Thread(target=sw.ssh_listener_loop, args=(cfg, sock),
                     daemon=True).start()

    client = socket.create_connection(("127.0.0.1", port), timeout=5)
    assert _wait(lambda: hold.exists() and flag.exists()), "hold/flag not set on connect"
    assert hold.read_text().strip() and flag.read_text().strip()
    assert sw.ssh_flag_active(cfg) is True
    # an active connection blocks suspend like the hold file
    busy, why = sw.human_activity(cfg)
    assert busy and why == "ssh listener connection"

    client.close()
    assert _wait(lambda: not hold.exists() and not flag.exists()), "hold/flag not cleared"
    assert sw.ssh_flag_active(cfg) is False
    sock.close()


def test_last_disconnect_clears_only_after_all_close(tmp_path):
    cfg = _cfg(tmp_path)
    hold = Path(cfg["ssh_listen"]["hold_file"])
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(4)
    port = sock.getsockname()[1]
    threading.Thread(target=sw.ssh_listener_loop, args=(cfg, sock), daemon=True).start()
    c1 = socket.create_connection(("127.0.0.1", port), timeout=5)
    c2 = socket.create_connection(("127.0.0.1", port), timeout=5)
    assert _wait(lambda: hold.exists())
    c1.close()
    time.sleep(0.1)
    assert hold.exists(), "hold cleared while a connection was still open"
    c2.close()
    assert _wait(lambda: not hold.exists())
    sock.close()


def test_bind_failure_disables_and_never_raises(tmp_path, capsys):
    cfg = _cfg(tmp_path, port=0)
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("0.0.0.0", 0))
    blocker.listen(1)
    cfg["ssh_listen"]["port"] = blocker.getsockname()[1]
    assert sw.start_ssh_listener(cfg) is None       # bind failure -> None
    blocker.close()
    # disabled config -> no listener, no error
    cfg["ssh_listen"]["enabled"] = False
    assert sw.start_ssh_listener(cfg) is None


def test_ssh_hold_blocks_suspend_via_activity(tmp_path):
    cfg = _cfg(tmp_path)
    Path(cfg["ssh_listen"]["hold_file"]).write_text("x")
    busy, why = sw.activity(cfg)
    assert busy and why == "ssh listener connection"


def test_ssh_flag_honored_by_check(tmp_path, monkeypatch):
    """The local flag file makes on_resume (check/simulate) hold, like a flag."""
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(sw, "wait_for_network", lambda c, t=45: True)
    monkeypatch.setattr(sw, "STATE_DIR", tmp_path / "state")
    Path(cfg["ssh_listen"]["flag_file"]).write_text("1")
    rt = sw.Runtime(cfg)
    rt.on_resume("alarm")
    assert rt.holding is True
    assert Path(cfg["hold_file"]).exists()          # hold file set by the wake path


def test_ssh_flag_inactive_does_not_hold(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(sw, "wait_for_network", lambda c, t=45: True)
    monkeypatch.setattr(sw, "STATE_DIR", tmp_path / "state")
    rt = sw.Runtime(cfg)
    rt.on_resume("alarm")
    assert rt.holding is False


def test_ssh_listen_test_command_passes(tmp_path):
    cfg = _cfg(tmp_path)
    assert sw.cmd_ssh_listen_test(cfg) == 0


def test_ssh_set_files_tolerates_bad_paths(tmp_path):
    blocker = tmp_path / "afile"
    blocker.write_text("x")
    cfg = _cfg(tmp_path)
    cfg["ssh_listen"]["hold_file"] = str(blocker / "sub" / "hold")  # under a file
    cfg["ssh_listen"]["flag_file"] = ""                              # empty skipped
    sw._ssh_set_files(cfg, True)   # OSError branches swallowed, no raise
    sw._ssh_set_files(cfg, False)


def test_ssh_flag_active_directory_is_false(tmp_path):
    cfg = _cfg(tmp_path)
    d = tmp_path / "flagdir"
    d.mkdir()
    cfg["ssh_listen"]["flag_file"] = str(d)
    assert sw.ssh_flag_active(cfg) is False   # IsADirectoryError -> False


def test_main_dispatches_ssh_listen_test():
    assert sw.main(["ssh-listen-test"]) == 0