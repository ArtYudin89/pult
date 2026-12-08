"""Capture Claude Code subscription windows from the native status line."""
import json
import os
from pathlib import Path
import sys
import time
import uuid

import pult_usage as usage

MAX_AGE = 150
WINDOWS = ("five_hour", "seven_day")


def save_status(path, payload, now=None):
    observed = usage.stamp(now)
    limits = payload.get("rate_limits") or {}
    windows = {}
    for name in WINDOWS:
        row = limits.get(name) or {}
        percent = usage.number(row.get("used_percentage"), 100)
        if percent is None:
            return False
        windows[name] = {"utilization": percent / 100, "resetsAt": row.get("resets_at")}
    try:
        usage.normalize_claude(windows, observed)
    except usage.SourceError:
        return False
    staged = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        staged.write_text(json.dumps({"observed_at": observed, "windows": windows}), encoding="utf-8")
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)
    return True


def observation(path, *, require_native=False, now=None):
    now = time.time() if now is None else now
    try:
        cached = json.loads(path.read_bytes()) if path else None
    except FileNotFoundError:
        cached = None
    if cached is not None:
        item = usage.normalize_claude(cached["windows"], cached["observed_at"])
    elif require_native:
        raise usage.SourceError("Нет нативного замера Claude Code для этой сессии.")
    else:
        item = usage.read_claude(now=now)
    seen = usage.epoch(item.get("source_at"))
    if not item["windows"] or seen is None or not 0 <= now - seen <= MAX_AGE:
        raise usage.SourceError("Нет свежего замера обоих окон Claude Pro.")
    return item


if __name__ == "__main__":
    path = Path(sys.argv[1])
    value = json.load(sys.stdin)
    if isinstance(value, dict) and save_status(path, value):
        print("Pult Claude Pro")
    else:
        print("Pult Claude: quota unavailable")
