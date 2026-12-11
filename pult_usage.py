"""Subscription observations via official account interfaces, never model prompts.

The only credential file read here is the z.ai Coding Plan key saved by Cline. It and
local server bearer values live only in memory and are never returned, logged or
passed in subprocess arguments.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener, ProxyHandler

from pult_participants import cli_command, codex_executable

AUTO_SECONDS = 300
MANUAL_SECONDS = 60
STALE_SECONDS = 600
COLLECTION_TIMEOUT_SECONDS = 150
PROVIDERS = ("codex", "kimi", "qwen", "factory", "claude", "google", "zai", "workmate")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CLAUDE_RATE_LIMITS = Path(__file__).resolve().parent / ".local" / "claude-rate-limits.json"


def node_executable():
    """PATH first; a process started from a shortcut may miss the machine PATH entries."""
    found = shutil.which("node")
    if found:
        return found
    for root in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
        candidate = os.path.join(root, "nodejs", "node.exe") if root else ""
        if candidate and os.path.isfile(candidate):
            return candidate
    return None


class SourceError(Exception):
    """Only fixed, public error labels may cross the collector boundary."""


def stamp(now=None):
    return datetime.fromtimestamp(time.time() if now is None else now, timezone.utc).isoformat()


def epoch(value):
    try:
        date = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return date.timestamp() if date.tzinfo else None
    except (ValueError, TypeError, AttributeError, OverflowError):
        return None


def number(value, maximum=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return value if value >= 0 and (maximum is None or value <= maximum) else None


def reset_stamp(value):
    if isinstance(value, str):
        return value if epoch(value) is not None else None
    value = number(value)
    try:
        return stamp(value) if value is not None else None
    except (OverflowError, OSError, ValueError):
        return None


def window(ident, label, raw, keys, unit="percent", minutes=None):
    raw_dict = raw if isinstance(raw, dict) else {}
    value = number(raw_dict.get(keys[0]), 1 if unit == "ratio" else 100)
    maximum = 1 if unit == "ratio" else 100
    remaining = None if value is None else float(Decimal(str(maximum)) - Decimal(str(value)))
    # Preserve decimal source precision without rounding small balances to zero.
    # A nonzero usage below float precision must not invent an exact full balance.
    if value is not None and value > 0 and remaining == maximum:
        remaining = math.nextafter(float(maximum), 0.0)
    return {"id": ident, "label": label, "window_minutes": minutes,
            "raw_presence": "present" if isinstance(raw, dict) else "unknown",
            "used": {"value": value, "unit": unit, "basis": "source"} if value is not None else None,
            "remaining": {"value": remaining,
                          "unit": unit, "basis": "derived"} if value is not None else None,
            "reset_at": reset_stamp(raw_dict.get(keys[1]))}


def unknown(provider):
    reasons = {
        "codex": ("unavailable", "Ожидается чтение официального Codex app-server."),
        "kimi": ("unavailable", "Ожидается чтение официального Kimi usage."),
        "qwen": ("unavailable", "Ожидается чтение недельного Agent-лимита из отдельного веб-входа Qwen."),
        "factory": ("unavailable", "Ожидается чтение родного экрана Standard Usage /limits официального Factory Droid."),
        "claude": ("unavailable", "Ожидается свежий замер Claude Code rate_limit_event из сессии по подписке."),
        "google": ("unavailable", "Ожидается чтение квоты официального клиента Antigravity (Language Server)."),
        "zai": ("unavailable", "Ожидается ключ GLM Coding Plan в ~/.cline/data/secrets.json для чтения квоты z.ai."),
        "workmate": ("unavailable", "Ожидается API-ключ 1С:Напарника (WORKMATE_API_KEY, WORKMATE_API_KEY_FILE или ~/.workmate/api_key.txt) для чтения /public/v1/budget."),
    }
    status, reason = reasons[provider]
    return {"provider": provider, "account_label": None, "model": None, "effort": None,
            "metadata_source": None, "status": status, "stale": False,
            "fetched_at": None, "source_at": None, "attempted_at": None,
            "source_kind": None, "source_detail": None, "error": None,
            "note": reason, "windows": [], "credits": None, "session_usage": None}


def normalize_codex(result, fetched_at=None):
    if not isinstance(result, dict):
        raise SourceError("Некорректный ответ Codex account/rateLimits/read.")
    buckets = result.get("rateLimitsByLimitId")
    if not isinstance(buckets, dict) or not buckets:
        primary = result.get("rateLimits")
        buckets = {"codex": primary} if isinstance(primary, dict) else {}
    if not buckets or len(buckets) > 20:
        raise SourceError("В ответе Codex нет корректных окон лимита.")
    item = unknown("codex")
    item.update(status="ok", fetched_at=fetched_at or stamp(), source_kind="codex_app_server",
                source_detail="account/rateLimits/read", note="Остаток вычислен из процента использования.")
    credits = []
    for bucket_id, bucket in buckets.items():
        if not isinstance(bucket, dict):
            raise SourceError("Некорректный формат окна Codex.")
        # These are metered limit names, not account identifiers.
        bucket_id = str(bucket_id)[:80]
        for slot in ("primary", "secondary"):
            raw = bucket.get(slot)
            duration = number(raw.get("windowDurationMins")) if isinstance(raw, dict) else None
            item["windows"].append(window(bucket_id + ":" + slot, bucket_id + " · " + slot, raw,
                                          ("usedPercent", "resetsAt"), minutes=duration))
        raw = bucket.get("credits")
        if isinstance(raw, dict):
            balance = raw.get("balance")
            try:
                numeric = float(balance) if isinstance(balance, (str, int, float)) and not isinstance(balance, bool) else None
            except ValueError:
                numeric = None
            credits.append({"label": bucket_id, "unit": "credits",
                            "balance": number(numeric),
                            "has_credits": raw.get("hasCredits") if isinstance(raw.get("hasCredits"), bool) else None,
                            "unlimited": raw.get("unlimited") if isinstance(raw.get("unlimited"), bool) else None})
    item["credits"] = credits or None
    known = [w["remaining"] for w in item["windows"] if w["remaining"] is not None]
    if any(m["value"] == 0 for m in known):
        item["status"] = "exhausted"
    return item


def claude_subscription_environment():
    return {key: value for key, value in os.environ.items()
            if not key.upper().startswith(("ANTHROPIC_", "CLAUDE_")) and key.upper() != "CLAUDECODE"}


def claude_subscription_command():
    command = cli_command("cc")
    if not command:
        raise SourceError("Установленный Claude Code CLI не найден.")
    return command


def claude_pro_identity():
    try:
        result = subprocess.run([*claude_subscription_command(), "auth", "status"], env=claude_subscription_environment(), capture_output=True, check=True,
                                timeout=10, creationflags=NO_WINDOW)
        profile = json.loads(result.stdout)
        email, org = profile.get("email"), profile.get("orgId")
        if (profile.get("loggedIn") is not True or profile.get("authMethod") != "claude.ai"
                or profile.get("subscriptionType") != "pro" or not isinstance(email, str) or not email):
            raise ValueError("Claude Code Pro authorization required")
        return hashlib.sha256(json.dumps([email, org]).encode("utf-8")).hexdigest()
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        raise SourceError("Вход Claude Code по подписке Pro не подтверждён.") from None


def normalize_claude(windows, observed_at):
    observed = epoch(observed_at)
    if observed is None or not isinstance(windows, dict):
        raise SourceError("Некорректный замер окон Claude Code.")
    item = unknown("claude")
    item.update(status="ok", account_label="Claude Pro", fetched_at=observed_at, source_at=observed_at,
                source_kind="claude_cli_rate_limit_event", source_detail="rate_limit_info.unifiedWindows",
                note="Последний замер из claude -p. Сборщик не вызывает модель.")
    for key, label, minutes in (("five_hour", "5 часов", 300), ("seven_day", "Неделя", 10080)):
        row = window(key, label, windows.get(key), ("utilization", "resetsAt"), unit="ratio", minutes=minutes)
        if row["used"] is None or (epoch(row["reset_at"]) or 0) <= observed:
            raise SourceError("Замер Claude Code должен содержать оба действующих окна.")
        item["windows"].append(row)
    if any(row["remaining"]["value"] == 0 for row in item["windows"]):
        item["status"] = "exhausted"
    return item


def cache_claude_windows(windows, observed_at, path=CLAUDE_RATE_LIMITS):
    normalize_claude(windows, observed_at)
    value = {"identity": claude_pro_identity(), "observed_at": observed_at,
             "windows": {key: {field: windows[key][field] for field in ("utilization", "resetsAt")}
                         for key in ("five_hour", "seven_day")}}
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            staged = Path(stream.name)
            json.dump(value, stream, allow_nan=False)
        os.replace(staged, path)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def read_claude(path=CLAUDE_RATE_LIMITS, *, now=None):
    try:
        observation = json.loads(Path(path).read_bytes())
    except FileNotFoundError:
        return unknown("claude")
    if not isinstance(observation, dict):
        raise SourceError("Файл замера Claude Code имеет неверный формат.")
    item = normalize_claude(observation.get("windows"), observation.get("observed_at"))
    now = time.time() if now is None else now
    if now < epoch(item["source_at"]) or now >= min(epoch(w["reset_at"]) for w in item["windows"]):
        return unknown("claude")
    if observation.get("identity") != claude_pro_identity():
        return unknown("claude")
    return item


USAGE_LINE = re.compile(r"^Current (session|week|month)(?: \(([^)]*)\))?:\s*(\d+(?:\.\d+)?)% used"
                        r"(?:\s*·\s*resets\s+(.+?))?\s*$", re.IGNORECASE)
RESET_TEXT = re.compile(r"^(?:(?P<mon>[A-Za-z]{3,9})\.?\s+(?P<day>\d{1,2}),?\s*)?(?:at\s+)?"
                        r"(?:(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>am|pm))?\s*(?:\((?P<tz>[^)]+)\))?$",
                        re.IGNORECASE)
MONTHS = {name: number for number, name in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}


def claude_reset(text, now):
    """'Dec 7, 10:59pm (Europe/Moscow)' -> ISO; /usage omits the year, so take the nearest future date."""
    match = RESET_TEXT.match(text.strip())
    if not match or not (match["mon"] or match["h"]):
        return None
    try:
        from zoneinfo import ZoneInfo
        zone = ZoneInfo(match["tz"]) if match["tz"] else None
    except Exception:  # unknown zone or no tz database: Claude Code prints the local zone
        zone = None
    current = datetime.fromtimestamp(now, zone) if zone else datetime.fromtimestamp(now).astimezone()
    hour = int(match["h"] or 0) % 12 + (12 if (match["ap"] or "").lower() == "pm" else 0)
    try:
        if match["mon"]:
            month = MONTHS[match["mon"][:3].lower()]
            moment = current.replace(month=month, day=int(match["day"]), hour=hour,
                                     minute=int(match["m"] or 0), second=0, microsecond=0)
            if moment.timestamp() < now - 2 * 86400:
                moment = moment.replace(year=moment.year + 1)
        else:
            moment = current.replace(hour=hour, minute=int(match["m"] or 0), second=0, microsecond=0)
            if moment.timestamp() < now - 60:
                moment += timedelta(days=1)
    except (KeyError, ValueError):
        return None
    return moment.astimezone(timezone.utc).isoformat()


def normalize_claude_usage(text, fetched_at=None, *, now=None):
    """Windows from the local `claude -p /usage` report (no model request, no tokens)."""
    now = time.time() if now is None else now
    item = unknown("claude")
    item.update(status="ok", account_label="Claude Code (подписка)", fetched_at=fetched_at or stamp(now),
                source_kind="claude_cli_usage_command", source_detail="claude -p /usage",
                note="Локальная команда /usage Claude Code: запрос к модели не выполняется.")
    seen = set()
    for line in (text or "").splitlines():
        match = USAGE_LINE.match(line.strip())
        if not match:
            continue
        scope, qualifier, used, reset = match.groups()
        scope = scope.lower()
        qualifier = (qualifier or "").strip()
        if scope == "session":
            ident, label, minutes = "five_hour", "5 часов", 300
        elif scope == "week":
            ident, label, minutes = "seven_day", "Неделя", 10080
        else:
            ident, label, minutes = "month", "Месяц", None
        if qualifier and qualifier.lower() not in ("all models", "all"):
            name = re.sub(r"\s+only$", "", qualifier, flags=re.IGNORECASE).strip()
            ident += "_" + re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:40]
            label += " · " + name[:40]
        if ident in seen:
            continue
        seen.add(ident)
        row = window(ident, label, {"used": float(used), "reset": claude_reset(reset, now) if reset else None},
                     ("used", "reset"), minutes=minutes)
        if reset and row["reset_at"] is None:
            row["reset_text"] = reset.strip()[:80]
        item["windows"].append(row)
    if "five_hour" not in seen:
        raise SourceError("Claude Code /usage не вернул окна подписки: вход не по подписке или изменился формат отчёта.")
    if any(w["remaining"] is not None and w["remaining"]["value"] == 0 for w in item["windows"]):
        item["status"] = "exhausted"
    return item


def claude_usage_command():
    # Hooks, MCP servers and a saved transcript are not needed for a local report.
    return [*claude_subscription_command(), "-p", "/usage", "--no-session-persistence", "--strict-mcp-config",
            "--settings", json.dumps({"disableAllHooks": True})]


def read_claude_usage(command=None, *, now=None):
    try:
        result = subprocess.run(command or claude_usage_command(), env=claude_subscription_environment(), cwd=tempfile.gettempdir(),
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=45,
                                creationflags=NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        raise SourceError("Claude Code /usage не запустился или не ответил за 45 с.") from None
    if result.returncode:
        raise SourceError(f"Claude Code /usage завершился с кодом {result.returncode}.")
    return normalize_claude_usage(result.stdout.decode("utf-8", "replace"), now=now)


def read_claude_live(command=None, *, now=None):
    """Fresh /usage report first; the last stream rate_limit_event cache only as a fallback."""
    try:
        return read_claude_usage(command, now=now)
    except SourceError as exc:
        try:
            cached = read_claude(now=now)
        except SourceError:
            cached = None
        if cached and cached["status"] != "unavailable":
            return cached
        raise exc


def normalize_kimi(response, fetched_at=None):
    data = response.get("data") if isinstance(response, dict) else None
    if not isinstance(data, dict) or response.get("code") != 0 or data.get("kind") != "ok" or not isinstance(data.get("quota"), dict):
        raise SourceError("Официальный Kimi usage не вернул данные квоты.")
    quota = data["quota"].get("usages")
    if not isinstance(quota, dict):
        raise SourceError("В ответе Kimi отсутствует объект окон usages.")
    item = unknown("kimi")
    item.update(status="ok", fetched_at=fetched_at or stamp(), source_kind="kimi_official_usage",
                source_detail="official local /api/v1/oauth/usage → /usages",
                note="Окна раздельны. Денежные поля parser могут иметь defaults; их наличие не подтверждено.")
    for key, label, duration in (("limit5h", "5 часов", 300), ("limit7d", "7 дней", 10080),
                                  ("monthTotal", "Месяц · всего", None), ("monthCode", "Месяц · код", None)):
        item["windows"].append(window(key, label, quota.get(key), ("usedRatio", "resetAt"), "ratio", duration))
    known = [w["remaining"] for w in item["windows"] if w["remaining"] is not None]
    if not known:
        raise SourceError("В ответе Kimi отсутствуют числовые окна квоты.")
    if any(m["value"] == 0 for m in known):
        item["status"] = "exhausted"
    return item


def normalize_rollout(event):
    """Explicit historical import, never a fresh account read or task attribution."""
    payload = event.get("payload", {})
    raw = payload.get("rate_limits")
    if not isinstance(raw, dict):
        raise SourceError("Исторический журнал не содержит снимка лимитов.")
    converted = {"limitId": raw.get("limit_id")}
    for key in ("primary", "secondary"):
        v = raw.get(key)
        converted[key] = {"usedPercent": v.get("used_percent"), "windowDurationMins": v.get("window_minutes"),
                          "resetsAt": v.get("resets_at")} if isinstance(v, dict) else None
    item = normalize_codex({"rateLimits": converted}, event.get("timestamp"))
    item.update(source_kind="historical_rollout", source_detail="token_count.rate_limits",
                source_at=event.get("timestamp"), status="stale", stale=True,
                note="Исторический снимок; токены этого журнала не приписаны текущей задаче.")
    return item


def qwen_exhaustion(evidence, fetched_at=None):
    """Normalize an actual 402 observation; never fabricate a live observation."""
    if not isinstance(evidence, dict) or evidence.get("status") != 402 or evidence.get("code") != "insufficient_quota":
        raise SourceError("Нет подтверждения исчерпания Qwen.")
    quota = evidence.get("quota") or {}
    item = unknown("qwen")
    item.update(status="exhausted", fetched_at=fetched_at or stamp(), source_kind="qwen_http_402",
                source_detail="HTTP 402 insufficient_quota", note="Источник подтвердил исчерпание; числовой остаток не возвращён.")
    item["windows"] = [{"id": "quota", "label": "Подписка", "window_minutes": None,
                        "raw_presence": "exhaustion only", "used": None, "remaining": None,
                        "reset_at": reset_stamp(quota.get("reset_at"))}]
    return item


def _stop(proc, graceful=False):
    if proc.stdin:
        try:
            proc.stdin.close()
        except OSError:
            pass
    if graceful and proc.poll() is None:
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2)


def _reader(proc):
    lines = queue.Queue(maxsize=64)
    def pump():
        try:
            # Only the reader closes stdout. A descendant can keep the pipe open
            # after its parent exits, blocking close() from any other thread.
            with proc.stdout as stdout:
                for line in stdout:
                    if len(line) > 2_000_000:
                        break
                    try:
                        lines.put_nowait(line)
                    except queue.Full:
                        break
        except (OSError, UnicodeError):
            pass
        finally:
            try:
                lines.put_nowait(None)
            except queue.Full:
                pass
    threading.Thread(target=pump, daemon=True).start()
    return lines


def read_codex(command=None):
    binary = command or [codex_executable() or "codex"]
    proc = subprocess.Popen([*binary, "app-server", "--listen", "stdio://"], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                            creationflags=NO_WINDOW)
    lines = _reader(proc)
    def send(body):
        proc.stdin.write(json.dumps(body) + "\n")
        proc.stdin.flush()
    def receive(ident):
        until = time.monotonic() + 20
        while time.monotonic() < until:
            line = lines.get(timeout=max(.01, until - time.monotonic()))
            if line is None:
                raise SourceError("Codex завершился до ответа account/rateLimits/read.")
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if value.get("id") == ident:
                if "error" in value:
                    raise SourceError("Codex account/rateLimits/read вернул ошибку.")
                return value.get("result")
        raise SourceError("Истёк срок ожидания Codex account/rateLimits/read.")
    try:
        send({"method": "initialize", "id": 1, "params": {"clientInfo": {"name": "pult_usage", "version": "1"}}})
        receive(1)
        send({"method": "initialized", "params": {}})
        send({"method": "account/rateLimits/read", "id": 2})
        return normalize_codex(receive(2))
    finally:
        _stop(proc, graceful=True)


def kimi_command():
    # On Windows use the official JS entry directly, avoiding .cmd shell wrappers.
    main = Path(os.environ.get("APPDATA", "")) / "npm/node_modules/@moonshot-ai/kimi-code/dist/main.mjs"
    node = node_executable()
    if os.name == "nt" and main.is_file() and node:
        return [node, str(main)]
    binary = shutil.which("kimi")
    if not binary or Path(binary).suffix.lower() in (".cmd", ".bat", ".ps1"):
        raise SourceError("Официальный Kimi executable недоступен для безопасного запуска.")
    return [binary]


def read_kimi(command=None):
    proc = subprocess.Popen([*(command or kimi_command()), "web", "--port", "0", "--no-open"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            text=True, encoding="utf-8", creationflags=NO_WINDOW)
    lines, origin, bearer = _reader(proc), None, None
    opener = build_opener(ProxyHandler({}))  # only the newly-created loopback server
    def request(path, method="GET", timeout=20):
        req = Request(origin + path, method=method, headers={"Authorization": "Bearer " + bearer, "Accept": "application/json"})
        with opener.open(req, timeout=timeout) as answer:
            raw = answer.read(1_000_001)
        if len(raw) > 1_000_000:
            raise SourceError("Слишком большой ответ Kimi usage.")
        return json.loads(raw) if raw else None
    try:
        until = time.monotonic() + 15
        while time.monotonic() < until and not (origin and bearer):
            try:
                line = lines.get(timeout=max(.01, until - time.monotonic()))
            except queue.Empty:
                break
            if line is None:
                raise SourceError("Kimi завершился до готовности локального usage.")
            match = re.search(r"http://127\.0\.0\.1:(\d+)/?#token=([^\s\x1b]+)", line)
            if match:
                origin, bearer = "http://127.0.0.1:" + match[1], match[2]
        if not (origin and bearer):
            raise SourceError("Kimi не сообщил готовность loopback usage.")
        for delay in (0, 3, 10):
            if delay:
                time.sleep(delay)
            response = request("/api/v1/oauth/usage")
            data = response.get("data") if isinstance(response, dict) else None
            if not isinstance(data, dict) or data.get("kind") != "error":
                return normalize_kimi(response)
        message = str(data.get("message") or "причина не указана")
        if data.get("status") is not None:
            message = f"HTTP {data['status']}: {message}"
        message = re.sub(r'''(?i)https?://[^\s<>"']*#token=[^\s<>"']*''', "<…>", message)
        message = re.sub(r"[A-Za-z0-9_-]{24,}", "<…>", message.replace(bearer, "<…>"))
        raise SourceError(f"Официальный Kimi usage вернул ошибку: {message[:200]}")
    finally:
        if origin and bearer:
            try:
                request("/api/v1/shutdown", "POST", timeout=2)
            except Exception:
                pass
        _stop(proc, graceful=True)


def read_qwen():
    from pult_qwen_usage import read_qwen as read_web, QwenReadError, LOCAL
    try:
        # A completed one-time login owns the exact entitlement source; without
        # it the paired extension's visible-page observation is the only reader.
        if (LOCAL / "qwen-web-state.json").exists():
            return read_web(profile=LOCAL / "qwen-web-profile")
        return read_web()
    except QwenReadError as exc:
        raise SourceError(str(exc)) from None


def normalize_factory(payload):
    if not isinstance(payload, dict) or payload.get("version") != 1 or payload.get("source_mode") != "standard" or payload.get("model_turns") != 0:
        raise SourceError("Некорректный ответ родного экрана Factory /limits.")
    fetched = payload.get("fetched_at")
    rows = payload.get("windows")
    if epoch(fetched) is None or not isinstance(rows, list) or len(rows) != 3:
        raise SourceError("В Factory /limits отсутствуют время чтения или три окна.")
    item = unknown("factory")
    item.update(status="ok", fetched_at=fetched, source_kind="factory_native_limits",
                source_detail="Official Factory Droid /limits · Standard Usage",
                account_label="Factory · Standard Usage",
                note="Округлённые проценты с родного экрана; остаток приблизительно вычислен. Даже 100% на экране не доказывают исчерпание. Сброс показан на момент чтения, точное время неизвестно.")
    labels = {"5-hour": ("five_hour", "5 часов", 300), "Weekly": ("weekly", "Неделя", 10080),
              "Monthly": ("monthly", "Месяц", None)}
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or row.get("label") not in labels or row["label"] in seen:
            raise SourceError("Некорректные или повторные окна Factory /limits.")
        seen.add(row["label"])
        used, reset = number(row.get("used_percent"), 100), row.get("reset_text")
        if used is None or (reset is not None and (not isinstance(reset, str) or len(reset) > 200)):
            raise SourceError("Некорректные значения Factory /limits.")
        ident, label, minutes = labels[row["label"]]
        value = window(ident, label, {"used": used}, ("used", "reset"), minutes=minutes)
        value["reset_text"] = reset
        item["windows"].append(value)
    # Native display percentages are rounded. They are observations, not a
    # machine-readable exhausted flag; 100% may still leave a small balance.
    return item


def read_factory():
    node = node_executable()
    if not node:
        raise SourceError("Factory: Node executable недоступен для чтения родного терминала.")
    try:
        result = subprocess.run([node, str(Path(__file__).with_name("pult_factory_usage.cjs"))],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True, encoding="utf-8", timeout=42, creationflags=NO_WINDOW)
        payload = json.loads(result.stdout) if len(result.stdout) <= 20000 else None
    except (ValueError, OSError, subprocess.TimeoutExpired):
        raise SourceError("Factory: родной экран /limits недоступен.") from None
    if result.returncode or not isinstance(payload, dict):
        raise SourceError("Factory: родной экран /limits недоступен; проверьте официальный клиент и существующий прокси.")
    return normalize_factory(payload)


ZAI_QUOTA_URL = "https://api.z.ai/api/monitor/usage/quota/limit"
ZAI_SECRETS = Path.home() / ".cline" / "data" / "secrets.json"
# (unit, number) as reported by quota/limit: unit 3 = hours, unit 6 = weeks.
ZAI_WINDOWS = ((3, 5, "five_hour", "5 часов", 300), (6, 1, "weekly", "Неделя", 10080))


def zai_reset(value):
    value = number(value)
    if value is None:
        return None
    # The service reports epoch milliseconds; plain seconds are accepted too.
    return reset_stamp(value / 1000 if value >= 1e11 else value)


def normalize_zai(payload, fetched_at=None):
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict) or not isinstance(data.get("limits"), list):
        code = payload.get("code") if isinstance(payload, dict) else None
        if type(code) is int and code != 200:
            raise SourceError("z.ai: quota/limit вернул код " + str(code) + ".")
        raise SourceError("z.ai: некорректный ответ quota/limit.")
    if payload.get("code") != 200 or payload.get("success") is not True or len(data["limits"]) > 20:
        raise SourceError("z.ai: некорректный ответ quota/limit.")
    found = {}
    for row in data["limits"]:
        if not isinstance(row, dict) or type(row.get("unit")) is not int or type(row.get("number")) is not int:
            continue
        key = (row["unit"], row["number"])
        if key in found:
            raise SourceError("z.ai: повторное окно квоты в quota/limit.")
        found[key] = row
    level = data.get("level")
    item = unknown("zai")
    item.update(status="ok", fetched_at=fetched_at or stamp(), source_kind="zai_quota_limit",
                source_detail="api.z.ai/api/monitor/usage/quota/limit",
                account_label="z.ai GLM Coding · " + level.capitalize()
                if isinstance(level, str) and re.fullmatch("[a-z]{1,20}", level) else "z.ai GLM Coding Plan",
                note="Целый процент использования из quota/limit z.ai; остаток вычислен. Сброс 5 ч неизвестен, пока окно не начато.")
    for unit, count, ident, label, minutes in ZAI_WINDOWS:
        row = found.get((unit, count))
        raw = {"percentage": row.get("percentage"), "reset": zai_reset(row.get("nextResetTime"))} if row else None
        item["windows"].append(window(ident, label, raw, ("percentage", "reset"), minutes=minutes))
    known = [w["remaining"] for w in item["windows"] if w["remaining"] is not None]
    if not known:
        raise SourceError("z.ai: в quota/limit нет окон 5 часов и недели.")
    if any(m["value"] == 0 for m in known):
        item["status"] = "exhausted"
    return item


def zai_key(path):
    try:
        raw = json.loads(Path(path).read_bytes())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise SourceError("z.ai: файл ключа Cline не читается.") from None
    key = raw.get("openAiApiKey") if isinstance(raw, dict) else None
    if not isinstance(key, str) or not key.strip():
        return None
    key = key.strip()
    if len(key) > 4096 or not key.isprintable() or " " in key:
        raise SourceError("z.ai: ключ в файле Cline имеет неверный формат.")
    return key


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def read_zai(secrets_path=None, timeout=15):
    """The key stays in memory: never in errors, records, logs or subprocess arguments."""
    key = zai_key(ZAI_SECRETS if secrets_path is None else secrets_path)
    if key is None:
        return unknown("zai")
    request = Request(ZAI_QUOTA_URL, headers={"Authorization": "Bearer " + key, "Accept": "application/json"})
    try:
        with build_opener(_NoRedirect()).open(request, timeout=timeout) as response:
            body = response.read(200_001)
    except HTTPError as exc:
        code = exc.code if type(exc.code) is int else 0
        raise SourceError("z.ai: quota/limit вернул HTTP " + str(code) + ".") from None
    except (URLError, OSError, ValueError):
        raise SourceError("z.ai: quota/limit недоступен (сеть, TLS или таймаут).") from None
    finally:
        del key, request
    if len(body) > 200_000:
        raise SourceError("z.ai: слишком большой ответ quota/limit.")
    try:
        payload = json.loads(body)
    except ValueError:
        raise SourceError("z.ai: ответ quota/limit не является JSON.") from None
    return normalize_zai(payload)


WORKMATE_BUDGET_URL = "https://code.1c.ai/public/v1/budget"
WORKMATE_KEY_FILES = (
    Path.home() / ".workmate" / "api_key.txt",
    Path(__file__).resolve().parent.parent / "1с" / "workmate" / "key.txt",
)
WORKMATE_WINDOWS = (
    ("sliding_5h", "five_hour", "5 часов", 300),
    ("weekly", "weekly", "Неделя", 10080),
)


def normalize_workmate(payload, fetched_at=None):
    limits = payload.get("limits") if isinstance(payload, dict) else None
    if not isinstance(limits, dict):
        raise SourceError("1С:Напарник: некорректный ответ /public/v1/budget.")
    item = unknown("workmate")
    item.update(status="ok", fetched_at=fetched_at or stamp(), source_kind="workmate_public_budget",
                source_detail="code.1c.ai/public/v1/budget",
                account_label="1С:Напарник · API",
                note="Процент использования из /public/v1/budget; остаток вычислен. Сброс 5 ч равен null, пока окно не начато.")
    for src_key, ident, label, minutes in WORKMATE_WINDOWS:
        row = limits.get(src_key)
        raw = row if isinstance(row, dict) else None
        item["windows"].append(window(ident, label, raw, ("used_percent", "resets_at"), minutes=minutes))
    known = [w["remaining"] for w in item["windows"] if w["remaining"] is not None]
    if not known:
        raise SourceError("1С:Напарник: в /public/v1/budget нет окон 5 часов и недели.")
    if any(m["value"] == 0 for m in known):
        item["status"] = "exhausted"
    return item


def workmate_key(path=None, environ=None):
    env = os.environ if environ is None else environ
    if path is None:
        env_key = str(env.get("WORKMATE_API_KEY") or "").strip()
        if env_key:
            if len(env_key) > 4096 or not env_key.isprintable() or any(ch.isspace() for ch in env_key):
                raise SourceError("1С:Напарник: ключ в WORKMATE_API_KEY имеет неверный формат.")
            return env_key
        configured = str(env.get("WORKMATE_API_KEY_FILE") or "").strip()
        if configured:
            path = Path(configured)
        else:
            path = next((p for p in WORKMATE_KEY_FILES if p.is_file()), WORKMATE_KEY_FILES[0])
    try:
        key = Path(path).read_text(encoding="utf-8-sig").strip()
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise SourceError("1С:Напарник: файл ключа не читается.") from None
    if not key:
        return None
    if len(key) > 4096 or not key.isprintable() or any(ch.isspace() for ch in key):
        raise SourceError("1С:Напарник: ключ в файле имеет неверный формат.")
    return key


def read_workmate(key_path=None, timeout=15):
    """The key stays in memory: never in errors, records, logs or subprocess arguments."""
    key = workmate_key(key_path)
    if key is None:
        return unknown("workmate")
    base = str(os.environ.get("WORKMATE_API_BASE_URL") or "").strip().rstrip("/")
    url = (base + "/budget") if base else WORKMATE_BUDGET_URL
    request = Request(url, headers={"Authorization": "Bearer " + key, "Accept": "application/json"})
    try:
        with build_opener(_NoRedirect()).open(request, timeout=timeout) as response:
            body = response.read(200_001)
    except HTTPError as exc:
        code = exc.code if type(exc.code) is int else 0
        raise SourceError("1С:Напарник: /public/v1/budget вернул HTTP " + str(code) + ".") from None
    except (URLError, OSError, ValueError):
        raise SourceError("1С:Напарник: /public/v1/budget недоступен (сеть, TLS или таймаут).") from None
    finally:
        del key, request
    if len(body) > 200_000:
        raise SourceError("1С:Напарник: слишком большой ответ /public/v1/budget.")
    try:
        payload = json.loads(body)
    except ValueError:
        raise SourceError("1С:Напарник: ответ /public/v1/budget не является JSON.") from None
    return normalize_workmate(payload)


GOOGLE_LS_PATH = "/exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary"
GOOGLE_WINDOW_MINUTES = {"five_hour": 300, "daily": 1440, "weekly": 10080, "monthly": 43200}


def normalize_google(response, fetched_at=None):
    groups = response.get("groups") if isinstance(response, dict) else None
    if not isinstance(groups, list) or not groups:
        raise SourceError("В ответе Antigravity нет групп квоты.")
    item = unknown("google")
    item.update(status="ok", fetched_at=fetched_at or stamp(), source_kind="antigravity_ls_quota",
                source_detail="RetrieveUserQuotaSummary · Antigravity Language Server",
                account_label="Antigravity · официальный клиент",
                note="Группы моделей с раздельными лимитами; остаток — точная доля источника. Локальное чтение официального клиента, без модельных запросов.")
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get("buckets"), list):
            raise SourceError("Некорректная группа квоты Antigravity.")
        for bucket in group["buckets"]:
            if not isinstance(bucket, dict) or bucket.get("disabled") is True:
                continue
            remaining = number(bucket.get("remainingFraction"), 1)
            ident = str(bucket.get("bucketId") or "")[:80]
            if remaining is None or not ident:
                continue
            used = float(Decimal("1") - Decimal(str(remaining)))
            if remaining > 0 and used == 1:
                used = math.nextafter(1.0, 0.0)
            reset = bucket.get("resetTime")
            item["windows"].append({
                "id": ident,
                "label": (str(group.get("displayName") or "Antigravity") + " · " +
                          str(bucket.get("displayName") or bucket.get("window") or "лимит"))[:200],
                "window_minutes": GOOGLE_WINDOW_MINUTES.get(bucket.get("window")),
                "raw_presence": "present",
                "remaining": {"value": remaining, "unit": "ratio", "basis": "source"},
                "used": {"value": used, "unit": "ratio", "basis": "derived"},
                "reset_at": reset if isinstance(reset, str) and epoch(reset) is not None else None})
    known = [w["remaining"] for w in item["windows"]]
    if not known:
        raise SourceError("В ответе Antigravity отсутствуют числовые окна квоты.")
    if any(m["value"] == 0 for m in known):
        item["status"] = "exhausted"
    return item


def google_ls_endpoints():
    """IDE child environment first, then the official client's own hub discovery files."""
    address = os.environ.get("ANTIGRAVITY_LS_ADDRESS")
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
    if address and token:
        return [(address, token)]
    root = Path(os.path.expanduser("~")) / ".gemini" / "antigravity" / "daemon"
    endpoints = []
    for path in sorted(root.glob("hub_*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        port, csrf = data.get("httpPort"), data.get("csrfToken")
        if isinstance(port, int) and not isinstance(port, bool) and isinstance(csrf, str) and csrf:
            endpoints.append(("localhost:" + str(port), csrf))
    return endpoints


def read_google():
    endpoints = google_ls_endpoints()
    if not endpoints:
        raise SourceError("Google/Antigravity: Language Server не обнаружен (нет окружения IDE и файлов hub_*.json).")
    opener = build_opener(ProxyHandler({}))
    for address, token in endpoints:
        request = Request("http://" + address + GOOGLE_LS_PATH, data=b"{}", method="POST",
                          headers={"Content-Type": "application/json", "x-codeium-csrf-token": token})
        try:
            with opener.open(request, timeout=8) as response:
                body = response.read(100000)
            payload = json.loads(body.decode("utf-8"))
        except (HTTPError, URLError, OSError, ValueError):
            continue
        inner = payload.get("response") if isinstance(payload, dict) else None
        if isinstance(inner, dict):
            return normalize_google(inner)
    raise SourceError("Google/Antigravity: Language Server не ответил на запрос квоты.") from None


class UsageCollector:
    """Nonblocking, single-flight adapter reads; caller persists the safe snapshot."""
    def __init__(self, adapters=None, clock=time.time, auto_seconds=AUTO_SECONDS, stale_seconds=STALE_SECONDS):
        self.adapters = adapters if adapters is not None else {
            "codex": read_codex, "kimi": read_kimi, "qwen": read_qwen, "factory": read_factory,
            "claude": read_claude_live, "google": read_google, "zai": read_zai, "workmate": read_workmate,
        }
        self.clock = clock
        self.auto_seconds = auto_seconds
        self.stale_seconds = stale_seconds
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="pult-usage")
        self.pending = {}
        self.timed_out = {}
        self.last_attempt = None
        self.records = {}

    def restore(self, snapshot):
        if self.records or not isinstance(snapshot, dict):
            return
        self.records = {x["provider"]: deepcopy(x) for x in snapshot.get("providers", [])
                        if isinstance(x, dict) and x.get("provider") in PROVIDERS}
        self.last_attempt = epoch(snapshot.get("attempted_at"))

    def start(self, manual=False):
        now = self.clock()
        minimum = MANUAL_SECONDS if manual else self.auto_seconds
        if self.pending:
            return "Сбор уже выполняется."
        if self.last_attempt is not None and now - self.last_attempt < minimum:
            return "Повторное чтение доступно через " + str(math.ceil(minimum - (now - self.last_attempt))) + " с."
        self.last_attempt = now
        self.timed_out = {p: future for p, future in self.timed_out.items() if not future.done()}
        self.pending = {p: self.pool.submit(fn) for p, fn in self.adapters.items() if p not in self.timed_out}
        for provider in self.timed_out:
            self.record_error(provider, "Предыдущее чтение источника ещё не завершилось.")
        return "Чтение лимитов начато."

    def record_error(self, provider, message):
        item = deepcopy(self.records.get(provider) or unknown(provider))
        item.update(status="error", error=message, attempted_at=stamp(self.last_attempt),
                    stale=bool(item.get("fetched_at")))
        self.records[provider] = item

    def snapshot(self, agents=()):
        now = self.clock()
        for provider, future in list(self.pending.items()):
            if not future.done():
                if now - self.last_attempt >= COLLECTION_TIMEOUT_SECONDS:
                    if not future.cancel():
                        self.timed_out[provider] = future
                    self.record_error(provider, "Источник не ответил за отведённое время сбора.")
                    del self.pending[provider]
                continue
            try:
                item = future.result()
                item["attempted_at"] = stamp(self.last_attempt)
                self.records[provider] = item
            except Exception as exc:
                message = str(exc) if isinstance(exc, SourceError) else (
                    "Источник недоступен (HTTP " + str(exc.code) + ")." if isinstance(exc, HTTPError)
                    else "Источник недоступен: timeout, транспорт или некорректный ответ.")
                self.record_error(provider, message)
            del self.pending[provider]
        values = []
        for provider in PROVIDERS:
            item = deepcopy(self.records.get(provider) or unknown(provider))
            fetched = epoch(item.get("source_at") or item.get("fetched_at"))
            item["stale"] = bool(item.get("stale") or (fetched is not None and now - fetched > self.stale_seconds))
            if item["stale"] and item["status"] == "ok":
                item["status"] = "stale"
            aliases = {"droid": "factory", "cc": "claude", "antigravity": "google", "gemini": "google",
                       "glm": "zai", "glm-zai": "zai", "naparnik": "workmate", "1c-workmate": "workmate"}
            runtime = [a for a in agents if aliases.get(a.get("provider", "").lower(), a.get("provider", "").lower()) == provider]
            if runtime:
                item.update(model=", ".join(dict.fromkeys(a.get("model") or "unknown" for a in runtime)),
                            effort=", ".join(dict.fromkeys(a.get("effort") or "default" for a in runtime)),
                            metadata_source="orchestra configuration")
            values.append(item)
        return {"version": 1, "providers": values, "collecting": bool(self.pending),
                "attempted_at": stamp(self.last_attempt) if self.last_attempt is not None else None,
                "auto_seconds": self.auto_seconds, "manual_seconds": MANUAL_SECONDS, "stale_seconds": self.stale_seconds,
                "task_usage_note": "Расход задачи не измерен: подписка общая, возможна параллельная работа."}

    def close(self):
        self.pool.shutdown(wait=False, cancel_futures=True)
