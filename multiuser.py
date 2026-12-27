"""
multiuser.py - one backend, many users.

The frontend (/api/gate) says which users this backend works for. social_runner is then started once per user,
each in its own process with that user's Drive login, so logs and videos never mix.
Plan limits are claimed from the same API before something is uploaded.
Without FRAME_URL / BACKEND_KEY (local use) everything behaves as before.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

log = logging.getLogger("social")


def _api(payload):
    req = urllib.request.Request(
        os.environ["FRAME_URL"].rstrip("/") + "/api/gate", data=json.dumps(payload).encode(),
        headers={"Authorization": "Bearer " + os.environ["BACKEND_KEY"], "Content-Type": "application/json"})
    for i in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except Exception:  # noqa: BLE001
            if i == 2:
                raise
            time.sleep(5 * (i + 1))


def job():
    """{'id', 'max_minutes', 'shared'} inside a per-user process, else {}."""
    return json.loads(os.environ.get("FRAME_JOB") or "{}")


def key_of(*parts):
    return hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()[:40]


def claim(key, kind="publish"):
    """(allowed, reason). If the server cannot be asked, nothing is built: limits must not be skipped."""
    if not job():
        return True, ""
    try:
        r = _api({"action": "claim", "userId": job()["id"], "key": key, "kind": kind})
        return bool(r.get("ok")), r.get("error", "")
    except Exception as e:  # noqa: BLE001
        return False, f"plan check failed ({str(e)[:80]})"


def report(action, key, kind="publish"):
    """'done' or 'release'."""
    if job():
        try:
            _api({"action": action, "userId": job()["id"], "key": key, "kind": kind})
        except Exception as e:  # noqa: BLE001
            log.warning("plan bookkeeping failed: %s", str(e)[:100])


def _wipe():
    """One user's downloaded files must never be reused for another. The reusable cache lives in each user's Drive."""
    shutil.rmtree(Path(os.environ.get("SOCIAL_WORKDIR", "social_build")), ignore_errors=True)


def run_for_all_users():
    """True = the work was done in per-user processes; False = carry on as a single-user run."""
    if job() or not (os.environ.get("FRAME_URL") and os.environ.get("BACKEND_KEY")):
        return False
    try:
        r = _api({"action": "jobs", "app": "social"})
    except urllib.error.HTTPError as e:
        if e.code in (404, 405):      # older frontend
            return False
        sys.exit(f"Could not get this backend's users: HTTP {e.code}")
    users, shared = r.get("users"), bool(r.get("shared"))
    if users is None:
        return False
    if not users:
        sys.exit("No signed-in active user on this backend.")

    child, stopped = [None], []

    def stop(sig, _frame):
        stopped.append(sig)
        if child[0]:
            child[0].send_signal(sig)
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, stop)

    start, failed = time.time(), 0
    limit = float(os.environ.get("TIME_BUDGET_MIN", "90")) * 60
    for u in users:
        if stopped or time.time() - start > limit:
            break
        print(f"::add-mask::{u['refresh_token']}", flush=True)
        if shared:
            _wipe()
        env = {**os.environ, "GOOGLE_REFRESH_TOKEN": u["refresh_token"], "TIME_BUDGET_MIN": str(max(1, (limit - (time.time() - start)) / 60)),
               "FRAME_JOB": json.dumps({"id": u["id"], "max_minutes": u.get("max_minutes"), "shared": shared})}
        child[0] = subprocess.Popen([sys.executable, str(Path(__file__).with_name("social_runner.py")), *sys.argv[1:]], env=env)
        failed += child[0].wait() != 0
    if shared:
        _wipe()
    if failed:
        sys.exit(f"{failed} user run(s) failed")
    return True
