"""
run_log.py - keeps one log file per run in the user's Drive: Frame AI/Logs/run-<UTC time>-social.log
The whole file is rewritten every LOG_EVERY_SECONDS (default 120) and once more when the run ends.
The user and the admin read it from the frontend / Control Room. Keys and tokens are masked.
A logging problem must never stop a video, so every Drive error here is only reported and ignored.
"""
from __future__ import annotations

import atexit
import io
import logging
import os
import re
import sys
import threading
from datetime import datetime, timezone

from social_drive import UP

EVERY = float(os.environ.get("LOG_EVERY_SECONDS", "120"))
KEEP = 30                      # older upload logs are moved to the Drive bin
MAX_CHARS = 1_000_000          # only the newest part of a very long run is kept
PATTERNS = re.compile(r"AIza[\w-]{20,}|ya29\.[\w.-]+|1//[\w-]{20,}|gh[pousr]_\w{20,}|github_pat_\w{20,}|GOCSPX-[\w-]+|(?<=Bearer )[\w.-]{16,}|(?<=[?&]key=)[\w-]+")


class RunLog(logging.Handler):
    def __init__(self):
        super().__init__(logging.INFO)
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S"))
        self.text, self.secrets = "", set()
        self.dr, self.folder, self.file_id = None, "", ""
        self.name = f"run-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-social.log"
        self.state, self.done = "RUNNING", threading.Event()
        self.saving = threading.Lock()
        self.wake = threading.Event()      # a new step or an error: save soon, not in 2 minutes
        for k in ("GOOGLE_CLIENT_SECRET", "GOOGLE_REFRESH_TOKEN", "BACKEND_KEY"):
            self.hide(os.environ.get(k))

    def hide(self, *values):
        self.secrets.update(v for v in values if v and len(v) >= 8)

    def clean(self, s):
        for v in list(self.secrets):
            s = s.replace(v, "***")
        return PATTERNS.sub("***", s)

    def emit(self, record):
        try:
            line = self.clean(self.format(record)) + "\n"
        except Exception:  # noqa: BLE001
            return
        self.text = (self.text + line)[-MAX_CHARS:]       # handler lock is held by logging
        if record.levelno >= logging.ERROR or str(record.msg)[:1] in "▶⏳✅❌⚠":
            self.wake.set()

    def start(self, drive, folder):
        """drive must be its own connection: the Google client is not safe to share between threads."""
        self.dr, self.folder = drive, folder
        self.flush_to_drive()
        self._trim()
        threading.Thread(target=self._loop, daemon=True).start()
        atexit.register(self.finish)

    def _loop(self):
        while not self.done.is_set():
            self.wake.wait(EVERY)
            if self.done.wait(10):          # at most one save every 10 seconds
                return
            self.wake.clear()
            self.flush_to_drive()

    def flush_to_drive(self):
        if not self.dr or not self.saving.acquire(timeout=30):
            return
        try:
            head = f"STATUS: {self.state} | saved {datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} UTC\n\n"
            data = (head + self.text).encode("utf-8", "replace")
            if self.file_id:
                self.dr._req("PATCH", f"{UP}/files/{self.file_id}", params={"uploadType": "media"}, data=data,
                             headers={"Content-Type": "text/plain"})
            else:
                self.file_id = self.dr.upload_bytes(data, self.name, self.folder, "text/plain")
        except Exception as e:  # noqa: BLE001
            print(f"run log not saved: {str(e)[:150]}", file=sys.stderr)
        finally:
            self.saving.release()

    def _trim(self):
        try:
            old = sorted((f for f in self.dr.list(self.folder, "social") if f["name"].endswith("-social.log")),
                         key=lambda f: f["name"], reverse=True)[KEEP:]
            for f in old:
                self.dr.delete(f["id"])
        except Exception as e:  # noqa: BLE001
            print(f"old run logs not removed: {str(e)[:150]}", file=sys.stderr)

    def finish(self, state="FINISHED"):
        if self.done.is_set():
            return
        self.done.set()
        self.state = state
        self.wake.set()
        self.flush_to_drive()
