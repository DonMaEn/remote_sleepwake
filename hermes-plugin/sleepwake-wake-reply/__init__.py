"""sleepwake wake-reply plugin.

sleepwake (the host suspend/wake daemon) writes a non-empty marker to its
`wake_reply_file` (default /run/sleepwake/first-message) just before the
machine goes to sleep. When an RTC-alarm wake brings the machine back and a
Telegram message was waiting, the first admitted Telegram message is consumed
here so it does not become an LLM turn; the user sees sleepwake's own
"Computer waking up" Telegram notice from its wake-flag check instead.

The marker is cleared on claim. A stale marker (older than STALE_S, default 1 h,
overridable with SLEEPWAKE_WAKE_REPLY_STALE_S) is ignored
(and cleared), and when the wake found no message sleepwake itself clears the
marker at the end of its wake checks, so ordinary messages are never swallowed.

Docker/container install: set SLEEPWAKE_WAKE_REPLY_FILE to the path where the
host's marker file is bind-mounted inside the container, e.g.
`SLEEPWAKE_WAKE_REPLY_FILE=/sleepwake-first-message`, and point the host
installer at a persistent file: `--wake-reply-file /var/lib/sleepwake/first-message`.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

MARKER = Path(os.environ.get("SLEEPWAKE_WAKE_REPLY_FILE") or "/run/sleepwake/first-message")
# A marker written just before sleeping is naturally as old as the sleep itself:
# the default real cycle is interval_s (900) + alarm_margin_s (180) + wake-check
# delay, i.e. ~1100 s. A 900 s limit therefore rejected every real 15-minute
# cycle (only short selftests passed). 1 hour is safely above any scheduled
# sleep while still stopping a leftover marker from swallowing normal messages.
STALE_S = int(os.environ.get("SLEEPWAKE_WAKE_REPLY_STALE_S") or 3600)


def _claim() -> bool:
    """True when the marker was present, fresh and is now consumed."""
    try:
        text = MARKER.read_text().strip()
        if not text:
            return False
        fresh = (time.time() - MARKER.stat().st_mtime) <= STALE_S
        MARKER.write_text("")
        return fresh
    except OSError:
        return False


def wake_first_message(session_key=None, platform=None, source=None,
                       message_id=None, text=None, **kwargs):
    if platform != "telegram":
        return None
    if _claim():
        # consumed silently: the automated reply is sleepwake's wake notice
        return {"action": "handled"}
    return None


def register(ctx):
    ctx.register_hook("post_gateway_admission", wake_first_message)
