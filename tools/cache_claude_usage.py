"""Read a live Claude -p stream on stdin and store only its last quota observation."""
from pathlib import Path
import json
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pult_usage as usage


def main(stream):
    latest = None
    for line in stream:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and item.get("type") == "rate_limit_event":
            info = item.get("rate_limit_info")
            if isinstance(info, dict) and info.get("unifiedWindows"):
                candidate = info["unifiedWindows"], usage.stamp()
                try:
                    usage.normalize_claude(*candidate)
                except usage.SourceError:
                    continue
                latest = candidate
    if latest is None:
        raise SystemExit("Claude rate_limit_event with quota windows missing")
    try:
        usage.cache_claude_windows(*latest)
    except usage.SourceError as exc:
        raise SystemExit(str(exc)) from None
    print("Claude Pro quota cached")


if __name__ == "__main__":
    main(sys.stdin.buffer)
