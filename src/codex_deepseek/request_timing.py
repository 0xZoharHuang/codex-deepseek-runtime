"""Record each model request's size and phase times; never affect the request."""
from __future__ import annotations

from contextlib import closing
import json
import logging
from pathlib import Path
import sqlite3
import time

from .platforms import sqlite_filename

SCHEMA = 1
# Milliseconds since the gateway began reading the request.
PHASES = ("received_ms", "sending_ms", "headers_ms", "first_event_ms", "finished_ms")
USAGE = "Usage: runtime requests [COUNT], with COUNT from 1 to 1000"


class RequestTiming:
    def __init__(self):
        self.started = time.monotonic()
        self.value = {"schema": SCHEMA, "request_bytes": None, "upstream_bytes": None, **dict.fromkeys(PHASES)}

    def size(self, name, count):
        self.value[name] = count

    def mark(self, phase):
        """Keep the first time a phase is reached."""
        if self.value[phase] is None:
            self.value[phase] = round((time.monotonic() - self.started) * 1000)

    def save(self, store, receipt):
        self.mark("finished_ms")
        try:
            store.record_timing(receipt, self.value)
        except sqlite3.Error as error:
            logging.getLogger(__name__).warning(
                "Request timing was not saved (%s); the request outcome is unchanged", type(error).__name__)


def recent(path, count):
    """Read only: newest requests first, including those recorded before timing existed."""
    with closing(sqlite3.connect(sqlite_filename(path), timeout=30)) as db:
        db.execute("PRAGMA query_only=ON")
        columns = {row[1] for row in db.execute("PRAGMA table_info(receipts)")}
        timing = "timing" if "timing" in columns else "NULL"
        rows = db.execute(f"SELECT id,started,status,provider,context_key,usage,{timing} FROM receipts "
                          "ORDER BY started DESC,id DESC LIMIT ?", (count,)).fetchall()
    result = []
    for key, started, status, provider, thread, usage, saved in rows:
        usage = json.loads(usage) if usage else {}
        result.append({"request": key, "started": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(started)),
                       "status": status, "provider": provider, "thread": thread,
                       "input_tokens": usage.get("input_tokens"), "output_tokens": usage.get("output_tokens"),
                       "timing": json.loads(saved) if saved else None})
    return result


def command(home, arguments):
    if len(arguments) > 1 or (arguments and not (arguments[0].isascii() and arguments[0].isdigit())):
        raise ValueError(USAGE)
    count = int(arguments[0]) if arguments else 20
    if not 1 <= count <= 1000:
        raise ValueError(USAGE)
    path = Path(home) / "provider-state" / "adapter.sqlite"
    if not path.exists():
        raise ValueError("No adapter state exists for this home yet")
    print(json.dumps(recent(path, count), ensure_ascii=False, indent=2))
    return 0
