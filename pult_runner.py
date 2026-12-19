#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Исполнитель Пульта: забирает заявки «Выполнить» своей модели и запускает по ним сессии Claude Code
или Codex на этом компьютере — там, где лежат файлы. Только стандартная библиотека, Python 3.9+.

    pult_runner.py run                  работать: ждать заявки и запускать сессии (Ctrl+C — выход)
    pult_runner.py check                проверить адрес и ключ, программу claude или codex и папки проектов
    pult_runner.py trust [--yes]        доверить claude папки проектов разом — «Yes, proceed» за каждую
    pult_runner.py autostart on|off     Windows: запуск при входе в систему (ярлык в «Автозагрузке»)
    pult_runner.py statusline ФАЙЛ      служебная: строка состояния сессии сохраняет данные в ФАЙЛ
    pult_runner.py --config ФАЙЛ …      другие настройки, например второго исполнителя — для Codex

Настройки — .local/runner.json рядом с программой (все поля необязательны):
    {"url": "https://…:9447", "token_file": "claude-runner.token",   ключ модели; иначе — из .local/config.json
     "engine": "claude",                 чьи сессии запускать: claude или codex
     "base": "C:\\work",                 от этой папки считается поле «папка» проекта; по умолчанию — папка
                                         над папкой Пульта
     "folders": {"site": "D:\\site"},    своя папка для отдельного проекта
     "claude": "claude", "codex": "codex", "python": "python", "permission_mode": "auto", "poll": 25}

Claude: claude --bg в папке проекта с моделью, усилием и режимом разрешений из заявки; продолжение —
claude --resume <сессия> --bg. Состояние — claude agents --json. Расход недели — из строки состояния самой
сессии (rate_limits.seven_day.used_percentage, только при входе по подписке). Это расход всего аккаунта:
в бюджет запуска попадает и работа человека в то же время. Вышло время, бюджет или потолок недели —
сессия останавливается (claude stop), разговор сохраняется, продолжить можно ответом. Серверы MCP проекта
(.mcp.json в папке и выше), о которых папка не ответила, сессия отклоняет — иначе встала бы на окне о них.

Codex: codex exec --json в папке проекта, продолжение — codex exec resume <сессия>; процесс держит сам
исполнитель, песочница и разрешения — из ~/.codex/config.toml, подтверждений не спрашивает (спросить некого).
Расхода недели у Codex нет — бюджет запуска только по времени. Модель Claude из уровней Пульта Codex не
передаётся — берётся его модель по умолчанию; усилие max — это xhigh. Без «codex» в настройках — codex.exe
из расширения VS Code, иначе codex из PATH. Второй исполнитель на том же компьютере — свой файл настроек со
своим ключом модели: pult_runner.py --config runner-codex.json run.
"""
import argparse
import datetime as dt
import glob
import http.client
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
LOCAL = os.path.join(HERE, ".local")
WORK = os.environ.get("PULT_RUNNER_DIR") or os.path.join(LOCAL, "runner")  # журнал и файлы сессий
VERSION = "2026.12.19"
LOCK_PORTS = {"claude": 47447, "codex": 47448, "gateway": 47454, "multi": 47455}
LOG_NAMES = {"claude": "runner.log", "codex": "runner-codex.log", "gateway": "runner-gateway.log",
             "multi": "runner-all.log"}
LOG_NAME = LOG_NAMES["claude"]
LOG_LOCK = threading.Lock()
GATEWAY_BOOT_LOCK = threading.Lock()
GATEWAY_LAST_BOOT = 0.0
GATEWAY_PROVIDERS = {"antigravity": "antigravity", "codex": "codex", "claude": "claude",
                     "kimi": "kimi", "qwen": "qwen", "droid": "factory", "factory": "factory",
                     "glm-zai": "glm-zai", "workmate": "workmate"}
GATEWAY_DEFAULT_MODES = {"antigravity": "default", "codex": "default", "claude": "default",
                         "factory": "default", "glm-zai": "default", "workmate": "default",
                         "kimi": "auto", "qwen": "auto"}
GATEWAY_ACTIVE = ("starting", "working", "awaiting_permission")
CODEX_EFFORT = {"max": "xhigh"}  # у Codex усилия minimal, low, medium, high, xhigh
CLAUDE_MODEL = re.compile(r"(claude|opus|sonnet|haiku|fable)\b", re.I)
USAGE_FRESH_SEC = 6 * 3600   # расход недели старше этого для проверки потолка перед запуском не годится
START_GRACE_SEC = 60         # столько ждём, пока новая сессия появится в claude agents
CONFIG_LOCK_SEC = 10         # столько ждём, пока Claude Code допишет ~/.claude.json
WATCH_SEC = float(os.environ.get("PULT_RUNNER_TICK") or 10)  # как часто смотреть на идущую сессию
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def log(msg):
    line = f"{dt.datetime.now():%d.%m %H:%M:%S} {msg}"
    with LOG_LOCK:
        print(line, flush=True)  # под pythonw вывода нет — print молча ничего не делает
        try:
            os.makedirs(WORK, exist_ok=True)
            path = os.path.join(WORK, LOG_NAME)
            if os.path.exists(path) and os.path.getsize(path) > 1_000_000:
                os.replace(path, path + ".1")
            with open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


def fwd(path):
    """Путь для команды строки состояния: её выполняет оболочка, и обратная косая черта там — экранирование."""
    return path.replace("\\", "/")


def read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def question_of(text):
    """«ВОПРОС: …» в последних строках ответа — сессия ждёт человека."""
    lines = (text or "").strip().splitlines()
    for i in range(len(lines) - 1, max(-1, len(lines) - 9), -1):
        s = lines[i].strip().lstrip("*_ ")
        if s.upper().startswith("ВОПРОС:"):
            return "\n".join([s[len("ВОПРОС:"):].lstrip("*_ ").strip()] + lines[i + 1:]).strip()
    return ""


def last_text(path):
    """Последний текст модели из журнала сессии (.jsonl Claude Code)."""
    text = ""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("type") != "assistant":
                    continue
                c = (e.get("message") or {}).get("content")
                parts = [c] if isinstance(c, str) else [x.get("text", "") for x in c or []
                                                        if isinstance(x, dict) and x.get("type") == "text"]
                t = "\n".join(p for p in parts if p).strip()
                if t:
                    text = t
    except OSError:
        pass
    return text


def config_path(name):
    """Файл настроек: как указан или, если такого нет, — в .local/."""
    if not name:
        return os.path.join(LOCAL, "runner.json")
    return name if os.path.isabs(name) or os.path.exists(name) else os.path.join(LOCAL, name)


def find_codex():
    from pult_participants import codex_executable

    return codex_executable() or "codex"


def _load_single_cfg(cli, cfg, path, defaults=None):
    merged = dict(defaults or {})
    merged.update(cfg or {})
    engine = merged.get("engine") or "claude"
    if engine not in ("claude", "codex", "gateway"):
        raise SystemExit(f"{path}: engine — claude, codex или gateway, а не {engine!r}")
    try:
        pult = cli.load_config()
    except cli.PultError:
        pult = {"url": "", "token": ""}
    if merged.get("url"):
        pult["url"] = merged["url"].rstrip("/")
    if merged.get("token_file"):
        tf = merged["token_file"] if os.path.isabs(merged["token_file"]) else os.path.join(LOCAL, merged["token_file"])
        with open(tf, encoding="utf-8") as f:
            pult["token"] = f.read().strip()
    if not pult.get("url") or not pult.get("token"):
        raise SystemExit("нет адреса или ключа Пульта: .local/runner.json (url, token_file) или .local/config.json")
    pult["session"] = ""
    out = {"cli": cli, "pult": pult, "engine": engine, "path": path,
           "base": merged.get("base") or os.path.dirname(HERE),
           "folders": merged.get("folders") or {}, "claude": merged.get("claude") or "claude",
           "codex": merged.get("codex") or find_codex(),
           "python": merged.get("python") or "python", "permission_mode": merged.get("permission_mode") or "auto",
           "poll": int(merged.get("poll") or 25)}
    if merged.get("lock_port"):
        out["lock_port"] = int(merged["lock_port"])
    if merged.get("name"):
        out["name"] = str(merged["name"])
    if engine == "gateway":
        provider = str(merged.get("provider") or "").strip().lower()
        if provider not in GATEWAY_PROVIDERS:
            raise SystemExit(f"{path}: для engine=gateway нужен provider из {', '.join(sorted(GATEWAY_PROVIDERS))}")
        out["provider"] = provider
        out["gw_provider"] = GATEWAY_PROVIDERS[provider]
        out["gateway_url"] = str(merged.get("gateway_url") or "http://127.0.0.1:47452").rstrip("/")
        gtf = merged.get("gateway_token_file") or os.path.join(os.path.dirname(HERE), "orchestra-chat", ".local",
                                                               "orch-gateway", "orch-gateway.token")
        out["gateway_token_file"] = gtf if os.path.isabs(gtf) else os.path.join(LOCAL, gtf)
        out["gateway_mode"] = str(merged.get("mode") or GATEWAY_DEFAULT_MODES[out["gw_provider"]])
        out["gateway_autostart"] = merged.get("gateway_autostart") or None
        out["legacy_resume"] = bool(merged.get("legacy_resume", provider in ("claude", "codex")))
    return out


def load_cfg(path=None):
    sys.path.insert(0, HERE)
    import pult as cli  # адрес, ключ и запросы — как у pult.py
    path = config_path(path)
    if not os.path.exists(path) and path != config_path(None):
        raise SystemExit(f"нет файла настроек {path}")
    cfg = read_json(path) or {}
    if isinstance(cfg.get("executors"), list):
        shared = {k: v for k, v in cfg.items() if k not in ("executors", "lock_port", "extra_lock_ports", "log_name")}
        items = [_load_single_cfg(cli, item, path, shared) for item in cfg["executors"] if isinstance(item, dict)
                 and item.get("enabled", True)]
        if not items:
            raise SystemExit(f"{path}: список executors пуст")
        return {"cli": cli, "engine": "multi", "path": path, "executors": items,
                "lock_port": int(cfg.get("lock_port") or LOCK_PORTS["multi"]),
                "extra_lock_ports": [int(p) for p in (cfg.get("extra_lock_ports") or [])],
                "log_name": cfg.get("log_name") or LOG_NAMES["multi"]}
    return _load_single_cfg(cli, cfg, path)


def folder_for(cfg, run):
    f = cfg["folders"].get(run.get("project") or "")
    if not f:
        rel = run.get("project_path") or ""
        f = os.path.join(cfg["base"], rel) if rel else cfg["base"]
    return os.path.normpath(f)


def child_env():
    # метки сессии, из которой запустили исполнителя (при проверке руками), сессиям не передаём
    return {k: v for k, v in os.environ.items()
            if k not in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_ENTRYPOINT", "PULT_SESSION",
                         "CODEX_THREAD_ID", "CODEX_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID",
                         "QWEN_CODE_SESSION_ID", "FACTORY_SESSION_ID")}


def program(cfg, name):
    return cfg[name] if isinstance(cfg[name], list) else [cfg[name]]


def claude(cfg, *args, cwd=None, timeout=120, name="claude"):
    try:
        p = subprocess.run([*program(cfg, name), *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout, creationflags=NO_WINDOW, env=child_env())
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, f"{type(e).__name__}: {e}"
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def agents(cfg):
    """Сессии Claude Code на этом компьютере: {короткий id: запись}; None — список не получен."""
    rc, out = claude(cfg, "agents", "--json", "--all", timeout=60)
    try:
        items = json.loads(out[out.index("["):])
    except ValueError:
        return None
    return {a["id"]: a for a in items if isinstance(a, dict) and a.get("id")}


def git_root(folder):
    d = os.path.abspath(folder)
    while True:
        if os.path.exists(os.path.join(d, ".git")):
            return d
        up = os.path.dirname(d)
        if up == d:
            return None
        d = up


def trusted(folder, claude_json=None):
    """Доверяет ли claude папке. Правило Claude Code 2.1.308: вне git доверие наследуется от любой папки
    выше, а внутри git-репо — только до его корня; так что каждому репо нужно своё «Yes, proceed»."""
    data = read_json(claude_json or os.path.join(os.path.expanduser("~"), ".claude.json")) or {}
    ok = {k.replace("\\", "/").rstrip("/").lower() for k, v in (data.get("projects") or {}).items()
          if isinstance(v, dict) and v.get("hasTrustDialogAccepted")}
    root, d = git_root(folder), os.path.abspath(folder)
    while True:
        if d.replace("\\", "/").rstrip("/").lower() in ok:
            return True
        up = os.path.dirname(d)
        if (root and os.path.normcase(d) == os.path.normcase(root)) or up == d:
            return False
        d = up


# Запись папки в ~/.claude.json, какой её создаёт Claude Code 2.1.308; «Yes, proceed» — она же с доверием
NEW_PROJECT = {"allowedTools": [], "mcpContextUris": [], "mcpServers": {}, "enabledMcpjsonServers": [],
               "disabledMcpjsonServers": [], "hasTrustDialogAccepted": False,
               "hasClaudeMdExternalIncludesApproved": False, "hasClaudeMdExternalIncludesWarningShown": False}


def write_private(path, data):
    """Файл только для владельца: в ~/.claude.json учётная запись и настройки MCP-серверов с ключами."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def trust(folders, claude_json=None):
    """«Yes, proceed» сразу для нескольких папок — так, как это записывает сам Claude Code. На время правки
    берём его блокировку (папка <файл>.lock: занятую он ждёт). Ключ — путь с «/»: и как его видит исполнитель,
    и настоящий путь на диске — по нему сверяет фоновая сессия. Возвращает путь копии файла до правки."""
    path = claude_json or os.path.join(os.path.expanduser("~"), ".claude.json")
    lock, deadline = path + ".lock", time.time() + CONFIG_LOCK_SEC
    while True:
        try:
            os.mkdir(lock)
            break
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(lock) > 10:  # брошенная: так её считает и Claude Code
                    os.rmdir(lock)
            except OSError:
                pass
            if time.time() > deadline:
                raise SystemExit(f"{path} занят другой программой — повторите позже") from None
            time.sleep(0.1)
    try:
        try:
            with open(path, "rb") as f:
                raw = f.read()
            data = json.loads(raw.decode("utf-8"))
        except (OSError, ValueError) as e:
            raise SystemExit(f"{path} не прочитан: {e}") from None
        projects = data.setdefault("projects", {})
        for key in dict.fromkeys(fwd(p).rstrip("/") for f in folders for p in (f, os.path.realpath(f))):
            projects[key] = {**projects.get(key, NEW_PROJECT), "hasTrustDialogAccepted": True}
        backups = os.path.join(os.path.dirname(path), ".claude", "backups")
        os.makedirs(backups, exist_ok=True)
        backup = os.path.join(backups, f"{os.path.basename(path)}.before-trust-{dt.datetime.now():%Y%m%d-%H%M%S}")
        write_private(backup, raw)
        tmp = path + ".trust"
        write_private(tmp, json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8"))  # как пишет Claude Code
        for _ in range(50):
            try:
                os.replace(tmp, path)
                return backup
            except PermissionError:  # Windows: файл на миг открыт другой программой
                time.sleep(0.1)
        os.remove(tmp)
        raise SystemExit(f"{path} держит другая программа — ничего не изменено")
    finally:
        os.rmdir(lock)


def job_state(bg):
    """Запись фоновой службы Claude Code о сессии: там видно, что сессия застряла на окне при запуске."""
    st = read_json(os.path.join(os.path.expanduser("~"), ".claude", "jobs", bg, "state.json"))
    return {k: str(v) for k, v in st.items() if isinstance(v, (str, int, float))} if isinstance(st, dict) else {}


def startup_reason(folder, detail):
    """Почему сессия не дошла до работы — по записи о ней (detail): какое окно при запуске ждёт ответа."""
    head = f"Claude Code не запустился в {folder}: "
    if "MCP" in detail:
        return (head + f"при старте спрашивает, включать ли MCP-серверы проекта ({detail}). Откройте один раз claude "
                "в этой папке, ответьте в окне серверов и выйдите; потом — «Продолжить»")
    return (head + "ждёт подтверждения при старте — обычно доверия к папке" + (f" ({detail})" if detail else "")
            + ". Откройте один раз claude в этой папке или в папке выше, ответьте «Yes, proceed» и выйдите; "
            "потом — «Продолжить»")


def unanswered_mcp(folder):
    """Серверы MCP проекта, о которых папка не ответила, — с ними сессия встаёт на окне «N new MCP servers found
    in this project». Claude Code 2.1.309 берёт .mcp.json и из папок выше, а ответ — только из
    .claude/settings.local.json и settings.json самой папки: ответ папки выше не действует (проверено 01.11)."""
    servers, d = set(), os.path.abspath(folder)
    while True:
        m = read_json(os.path.join(d, ".mcp.json"))
        if isinstance(m, dict) and isinstance(m.get("mcpServers"), dict):
            servers |= set(m["mcpServers"])
        up = os.path.dirname(d)
        if up == d:
            break
        d = up
    for name in ("settings.local.json", "settings.json"):
        s = read_json(os.path.join(folder, ".claude", name))
        if not isinstance(s, dict):
            continue
        if s.get("enableAllProjectMcpServers") is True:
            return []
        servers -= set(s.get("enabledMcpjsonServers") or []) | set(s.get("disabledMcpjsonServers") or [])
    return sorted(servers)


def pid_alive(pid, image=""):
    """Жив ли процесс сессии Codex после перезапуска исполнителя. На Windows сверяем и имя программы:
    номер процесса мог достаться другой."""
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
        return True
    import ctypes
    k = ctypes.windll.kernel32
    h = k.OpenProcess(0x1000 | 0x100000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE
    if not h:
        return False
    try:
        if k.WaitForSingleObject(h, 0) != 0x102:  # не WAIT_TIMEOUT — процесс уже вышел
            return False
        buf, size = ctypes.create_unicode_buffer(1024), ctypes.c_ulong(1024)
        if image and k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value).lower() == os.path.basename(image).lower()
        return True
    finally:
        k.CloseHandle(h)


def kill_tree(pid):
    """Снять процесс вместе с дочерними: Codex запускает команды своими процессами."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, creationflags=NO_WINDOW)
    else:
        try:
            os.killpg(pid, 15)  # SIGTERM группе: процесс запущен в своей
        except OSError:
            pass


def pct(value):
    return f"{value:.1f}".rstrip("0").rstrip(".").replace(".", ",") + "%"


def minutes_since(iso):
    try:
        return max(0.0, (dt.datetime.now().astimezone() - dt.datetime.fromisoformat(iso)).total_seconds() / 60)
    except (TypeError, ValueError):
        return 0.0


class Runner:
    def __init__(self, cfg):
        self.cfg, self.cli = cfg, cfg["cli"]
        self.active = None   # сессия, которая идёт сейчас: по одной за раз
        self.retry_recovery = False
        self.usage = {}      # последний известный расход: week, five, *_resets, at
        self.host = socket.gethostname()

    def api(self, method, path, body=None, timeout=60):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        raw, _ = self.cli.request_raw(self.cfg["pult"], method, path, data,
                                      {"Accept": "application/json", "Content-Type": "application/json"},
                                      timeout=timeout)
        return json.loads(raw.decode("utf-8"))

    def report(self, run_id, **fields):
        try:
            return self.api("POST", f"/api/run/{run_id}/report", fields)
        except self.cli.PultError as e:
            log(f"#{run_id}: отчёт не принят: {e}")
            return {}

    def tick(self, hello=False):
        busy = self.active is not None
        hello = hello or self.retry_recovery
        body = {"host": self.host, "version": VERSION, "busy": busy, "hello": hello,
                "wait": 0 if busy or hello else self.cfg["poll"]}
        body.update({k: self.usage[k] for k in ("week", "five", "week_resets", "five_resets")
                     if self.usage.get(k) is not None})
        if self.usage.get("at"):
            body["usage_at"] = int(self.usage["at"])
        out = self.api("POST", "/api/runner/poll", body, timeout=self.cfg["poll"] + 30)
        self.retry_recovery = False
        for run in out.get("mine") or []:
            if self.active is None:
                self.adopt(run)
        if self.active and self.active["run"]["id"] in (out.get("stop") or []):
            self.stop("остановлена по просьбе человека")
            if self.active:
                time.sleep(WATCH_SEC)
            return
        if out.get("run"):
            try:
                self.start(out["run"])
            except Exception as e:  # заявка не должна повиснуть в «запускается»
                self.active = None
                self.report(out["run"]["id"], status="failed", reason=f"исполнитель: {type(e).__name__}: {e}")
        if self.active:
            self.watch()
            time.sleep(WATCH_SEC)

    def adopt(self, run):
        """После перезапуска исполнителя: сессия, которую он вёл, ещё идёт — следим дальше, иначе — сбой."""
        bg = run.get("bg") or ""
        listing = agents(self.cfg) if bg else {}
        if listing is None:
            self.retry_recovery = True
            return  # Retry recovery when the CLI can confirm whether the process exists.
        alive = bg and not self.active and bg in listing
        if not alive:
            return self.report(run["id"], status="failed", reason="исполнитель перезапускался, сессии уже нет")
        rid = run["id"]
        self.active = {"run": run, "bg": bg, "status_file": os.path.join(WORK, f"run-{rid}.status.json"),
                       "settings_file": os.path.join(WORK, f"run-{rid}.settings.json"),
                       "started": time.time() - minutes_since(run.get("started_at")) * 60,
                       "week_start": run.get("week_start"), "week": None, "session": run.get("session") or "",
                       "transcript": "", "state": "", "worked": True, "beat": 0.0, "missing": 0.0,
                       "folder": run.get("folder") or ""}
        self.active["files"] = (self.active["status_file"], self.active["settings_file"])
        log(f"#{rid} {run['task']}: подхватил сессию {bg} после перезапуска")

    def limits(self, run):
        return f"Пределы запуска: {run['minutes']} мин и {pct(run['budget'])} недельного лимита; дальше сессию остановят."

    def prompt(self, run):
        pult_py = fwd(os.path.join(HERE, "pult.py"))
        limits = self.limits(run)
        if run.get("resume_of") and run.get("session"):
            return f"Ответ от {run['requester']}:\n\n{run['message']}\n\n{limits}"
        return (f"Карточка Пульта {run['task']} «{run['title']}» ({run['area_name']} › {run['project_name']}). "
                f"Тебя запустил исполнитель Пульта по поручению {run['requester']}:\n\n{run['message']}\n\n"
                f"Начни с `python -X utf8 {pult_py} show {run['task']}` — описание и журнал карточки. Работай как "
                f"обычно; в конце, как всегда, запиши итог в Пульт пакетом apply.\n"
                f"Если без ответа человека дальше нельзя — последней строкой напиши «ВОПРОС: …» и закончи ход: "
                f"вопрос уйдёт человеку в Telegram, а его ответ продолжит эту же сессию.\n{limits}")

    def start(self, run):
        rid = run["id"]
        folder = folder_for(self.cfg, run)
        if not os.path.isdir(folder):
            log(f"#{rid} {run['task']}: нет папки {folder}")
            return self.report(rid, status="failed", reason=f"нет папки проекта на этом компьютере: {folder}")
        week = self.usage.get("week")
        fresh = time.time() - self.usage.get("at", 0) < USAGE_FRESH_SEC
        if week is not None and fresh and week >= run["ceiling"]:
            return self.report(rid, status="failed",
                               reason=f"неделя израсходована на {pct(week)} — выше потолка {pct(run['ceiling'])}")
        os.makedirs(WORK, exist_ok=True)
        status_file = os.path.join(WORK, f"run-{rid}.status.json")
        settings_file = os.path.join(WORK, f"run-{rid}.settings.json")
        command = f'{self.cfg["python"]} "{fwd(os.path.abspath(__file__))}" statusline "{fwd(status_file)}"'
        # git-репозиторий фоновая сессия иначе правит в отдельной копии (.claude/worktrees), а не в папке
        settings = {"statusLine": {"type": "command", "command": command}, "worktree": {"bgIsolation": "none"}}
        unanswered = unanswered_mcp(folder)
        if unanswered:  # иначе сессия встанет на окне о серверах, а ответить некому; отклонить — как Esc в нём
            settings["disabledMcpjsonServers"] = unanswered
        with open(settings_file, "w", encoding="utf-8") as f:
            json.dump(settings, f)
        args = ["--bg", "--disallowedTools", "AskUserQuestion", "-n", run["task"],
                "--permission-mode", self.cfg["permission_mode"], "--settings", settings_file]
        if run.get("model"):
            args += ["--model", run["model"]]
        if run.get("effort"):
            args += ["--effort", run["effort"]]
        if run.get("resume_of") and run.get("session"):
            args += ["--resume", run["session"]]
        args.append(self.prompt(run))
        rc, out = claude(self.cfg, *args, cwd=folder)
        m = re.search(r"backgrounded\W+([0-9a-f]{6,})", out)
        if not m:
            tail = " / ".join(out.strip().splitlines()[-3:])[:400]
            log(f"#{rid} {run['task']}: claude не запустил сессию: {tail}")
            return self.report(rid, status="failed", reason=f"claude не запустил сессию: {tail}")
        week0 = week if week is not None and time.time() - self.usage.get("at", 0) < 600 else None
        self.active = {"run": run, "bg": m.group(1), "status_file": status_file, "settings_file": settings_file,
                       "started": time.time(), "week_start": week0, "week": None, "session": run.get("session") or "",
                       "transcript": "", "state": "", "worked": False, "beat": 0.0, "missing": 0.0,
                       "folder": folder, "files": (status_file, settings_file)}
        log(f"#{rid} {run['task']}: запущена сессия {m.group(1)} в {folder}"
            + (f"; серверы MCP без ответа отклонены: {', '.join(unanswered)}" if unanswered else ""))
        fields = {"status": "working", "bg": m.group(1), "folder": folder}
        if week0 is not None:
            fields["week_start"] = week0
        self.report(rid, **fields)

    def text(self):
        a = self.active
        path = a["transcript"]
        if not path and a["session"]:
            hits = glob.glob(os.path.join(os.path.expanduser("~"), ".claude", "projects", "*", a["session"] + ".jsonl"))
            path = hits[0] if hits else ""
        return last_text(path) if path else ""

    def read_status(self):
        """Строка состояния сессии: расход недели, id сессии и её журнал."""
        a, run = self.active, self.active["run"]
        st = read_json(a["status_file"])
        if not st:
            return
        rl = st.get("rate_limits") or {}
        week, five = rl.get("seven_day") or {}, rl.get("five_hour") or {}
        if week.get("used_percentage") is not None:
            a["week"] = float(week["used_percentage"])
            self.usage = {"week": a["week"], "five": five.get("used_percentage"), "at": time.time(),
                          "week_resets": week.get("resets_at"), "five_resets": five.get("resets_at")}
            if a["week_start"] is None:
                a["week_start"] = a["week"]
                self.report(run["id"], week_start=a["week"])
        a["session"] = st.get("session_id") or a["session"]
        a["transcript"] = st.get("transcript_path") or a["transcript"]

    def finish(self, status, **fields):
        a = self.active
        self.read_status()  # строка состояния могла обновиться вместе с последним ответом
        fields.update(status=status, session=a["session"])
        if a["week"] is not None:
            fields["week_now"] = a["week"]
        for k in ("result", "question"):
            if k in fields:
                fields[k] = (fields[k] or "")[-4000 if k == "result" else -2000:]
        self.report(a["run"]["id"], **fields)
        log(f"#{a['run']['id']} {a['run']['task']}: {status}" + (f" — {fields['reason']}" if fields.get("reason") else ""))
        for f in a["files"]:
            try:
                os.remove(f)
            except OSError:
                pass
        self.active = None

    def stop(self, reason, status="stopped"):
        bg = self.active["bg"]
        claude(self.cfg, "stop", bg, timeout=60)
        listing = agents(self.cfg)
        if listing is None or (bg in listing and listing[bg].get("state") not in ("stopped", "failed")):
            return
        self.finish(status, reason=reason, result=self.text())

    def watch(self):
        a, run = self.active, self.active["run"]
        self.read_status()
        listing = agents(self.cfg)
        agent = (listing or {}).get(a["bg"])
        if agent and agent.get("sessionId"):
            a["session"] = agent["sessionId"]
        elapsed = time.time() - a["started"]
        if elapsed > run["minutes"] * 60:
            return self.stop(f"вышло время — {run['minutes']} мин")
        if a["week"] is not None and a["week_start"] is not None and a["week"] - a["week_start"] >= run["budget"]:
            return self.stop(f"исчерпан бюджет — {pct(run['budget'])} недели")
        if a["week"] is not None and a["week"] >= run["ceiling"]:
            return self.stop(f"неделя израсходована на {pct(a['week'])} — потолок {pct(run['ceiling'])}")
        if listing is None:
            return  # claude agents не ответил — посмотрим в следующий раз
        if agent is None:
            a["missing"] = a["missing"] or time.time()
            if time.time() - a["missing"] > START_GRACE_SEC:
                return self.finish("failed", reason="сессии нет в claude agents", result=self.text())
            return
        state = agent.get("state") or ""
        if state == "working" or agent.get("status") == "busy":
            a["worked"] = True
            if a["state"] == "blocked":
                self.report(run["id"], status="working")
        elif state == "blocked":
            if a["state"] != "blocked":
                job = job_state(a["bg"])
                if "startup dialog" in job.get("detail", "") or (not agent.get("waitingFor") and not a["worked"]):
                    return self.stop(startup_reason(a["folder"], job.get("detail", "")), status="failed")
                rc, screen = claude(self.cfg, "logs", a["bg"], timeout=60)
                if "auto mode unavailable" in screen:
                    return self.stop(f"у модели {run['model'] or 'по умолчанию'} нет режима auto — "
                                     f"выберите другую модель", status="failed")
                self.report(run["id"], status="blocked", session=a["session"],
                            question=f"ждёт: {agent.get('waitingFor') or 'ответа на том компьютере'}")
        elif state == "done" and (a["worked"] or elapsed > 45):
            text = self.text()
            claude(self.cfg, "stop", a["bg"], timeout=60)  # процесс больше не нужен, разговор сохраняется
            q = question_of(text)
            return self.finish("asked" if q else "done", question=q, result=text)
        elif state in ("failed", "stopped"):
            return self.finish("failed" if state == "failed" else "stopped",
                               reason=f"claude: сессия {state}", result=self.text())
        a["state"] = state
        if time.time() - a["beat"] > 60:  # раз в минуту — расход недели и сессия для карточки
            a["beat"] = time.time()
            fields = {"session": a["session"]}
            if a["week"] is not None:
                fields["week_now"] = a["week"]
            self.report(run["id"], **fields)

    def run_forever(self):
        log(f"исполнитель {VERSION} ({self.cfg.get('engine', 'claude')}): {self.cfg['pult']['url']}, "
            f"папки от {self.cfg['base']}")
        hello = True
        while True:
            try:
                self.tick(hello)
                hello = False
            except self.cli.PultError as e:
                log(f"Пульт: {e}")
                time.sleep(30)
            except Exception as e:  # исполнитель живёт долго: сбой одного шага не должен его ронять
                log(f"сбой: {type(e).__name__}: {e}")
                time.sleep(30)


class CodexRunner(Runner):
    """Сессии Codex: codex exec в папке проекта. Фонового режима у него нет — процесс держит исполнитель,
    события сессии читает из её вывода (--json), последний ответ — из файла (-o)."""

    def limits(self, run):
        return f"Предел запуска: {run['minutes']} мин; дальше сессию остановят."

    def args(self, run, last_file):
        args = ["exec"]
        if run.get("resume_of") and run.get("session"):
            args += ["resume", run["session"]]
        args += ["--json", "--skip-git-repo-check", "-o", last_file, "-c", 'approval_policy="never"']
        model, effort = run.get("model") or "", run.get("effort") or ""
        if model and not CLAUDE_MODEL.match(model):  # уровни Пульта общие, там может стоять модель Claude
            args += ["-m", model]
        if effort:
            args += ["-c", f'model_reasoning_effort="{CODEX_EFFORT.get(effort, effort)}"']
        return args + ["-"]  # поручение — со стандартного ввода: в командной строке Windows кириллица ломается

    def start(self, run):
        rid = run["id"]
        folder = folder_for(self.cfg, run)
        if not os.path.isdir(folder):
            log(f"#{rid} {run['task']}: нет папки {folder}")
            return self.report(rid, status="failed", reason=f"нет папки проекта на этом компьютере: {folder}")
        os.makedirs(WORK, exist_ok=True)
        a = self.codex_state(run, 0, folder, time.time())
        with open(a["prompt"], "w", encoding="utf-8", newline="") as f:  # без \r\n в поручении
            f.write(self.prompt(run))
        if run.get("model") and CLAUDE_MODEL.match(run["model"]):
            log(f"#{rid} {run['task']}: модель {run['model']} — не для Codex, беру его модель по умолчанию")
        detach = {"creationflags": NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
        try:
            with open(a["prompt"], "rb") as i, open(a["events"], "wb") as o, open(a["err"], "wb") as e:
                proc = subprocess.Popen([*program(self.cfg, "codex"), *self.args(run, a["last"])], cwd=folder,
                                        stdin=i, stdout=o, stderr=e, env=child_env(), **detach)
        except OSError as e:
            log(f"#{rid} {run['task']}: codex не запустился: {e}")
            return self.report(rid, status="failed", reason=f"codex не запустился: {e}")
        a.update(pid=proc.pid, proc=proc, bg=f"codex:{proc.pid}")
        self.active = a
        log(f"#{rid} {run['task']}: запущен codex (процесс {proc.pid}) в {folder}")
        self.report(rid, status="working", bg=a["bg"], folder=folder)

    def codex_state(self, run, pid, folder, started):
        stem = os.path.join(WORK, f"run-{run['id']}")
        a = {"run": run, "bg": f"codex:{pid}", "pid": pid, "proc": None, "folder": folder, "started": started,
             "session": run.get("session") or "", "week": None, "pos": 0, "text": "", "completed": False, "error": "",
             "beat": 0.0, "prompt": stem + ".prompt.txt", "events": stem + ".events.jsonl", "last": stem + ".last.txt",
             "err": stem + ".err.txt"}
        a["files"] = (a["prompt"], a["events"], a["last"], a["err"])
        return a

    def adopt(self, run):
        """После перезапуска исполнителя: процесс codex ещё идёт — следим дальше по номеру процесса."""
        bg = run.get("bg") or ""
        pid = int(bg[6:]) if bg.startswith("codex:") and bg[6:].isdigit() else 0
        if self.active or not pid or not pid_alive(pid, program(self.cfg, "codex")[0]):
            return self.report(run["id"], status="failed", reason="исполнитель перезапускался, сессии уже нет")
        self.active = self.codex_state(run, pid, run.get("folder") or "",
                                       time.time() - minutes_since(run.get("started_at")) * 60)
        log(f"#{run['id']} {run['task']}: подхватил codex (процесс {pid}) после перезапуска")

    def read_status(self):
        """Новые события сессии: id (для продолжения), последний ответ, конец хода, ошибка."""
        a = self.active
        try:
            with open(a["events"], "rb") as f:
                f.seek(a["pos"])
                chunk = f.read()
        except OSError:
            return
        end = chunk.rfind(b"\n") + 1  # недописанную строку — в следующий раз
        a["pos"] += end
        for line in chunk[:end].splitlines():
            try:
                e = json.loads(line.decode("utf-8", "replace"))
            except ValueError:
                continue
            if not isinstance(e, dict):
                continue
            kind, item, err = e.get("type"), e.get("item") or {}, e.get("error")
            if kind == "thread.started" and e.get("thread_id"):
                a["session"] = e["thread_id"]
            elif kind == "item.completed" and item.get("type") == "agent_message":
                a["text"] = item.get("text") or a["text"]
            elif kind == "turn.completed":
                a["completed"] = True
            elif kind in ("turn.failed", "error"):
                a["error"] = str((err.get("message") if isinstance(err, dict) else err) or e.get("message") or kind)

    def text(self):
        try:
            with open(self.active["last"], encoding="utf-8", errors="replace") as f:
                return f.read().strip() or self.active["text"]
        except OSError:
            return self.active["text"]

    def alive(self):
        a = self.active
        if a["proc"] is not None:
            return a["proc"].poll() is None
        return pid_alive(a["pid"], program(self.cfg, "codex")[0])

    def stop(self, reason, status="stopped"):
        a = self.active
        if self.alive():
            kill_tree(a["pid"])
        if a["proc"] is not None:
            try:
                a["proc"].wait(10)
            except subprocess.TimeoutExpired:
                return
        if self.alive():
            return
        self.finish(status, reason=reason, result=self.text())

    def watch(self):
        a, run = self.active, self.active["run"]
        self.read_status()
        if self.alive():
            if time.time() - a["started"] > run["minutes"] * 60:
                return self.stop(f"вышло время — {run['minutes']} мин")
            if time.time() - a["beat"] > 60:  # раз в минуту — id сессии для карточки
                a["beat"] = time.time()
                self.report(run["id"], session=a["session"])
            return
        self.read_status()  # процесс мог дописать события перед выходом
        text = self.text()
        if a["completed"]:
            q = question_of(text)
            return self.finish("asked" if q else "done", question=q, result=text)
        try:
            with open(a["err"], encoding="utf-8", errors="replace") as f:
                err = " / ".join(f.read().strip().splitlines()[-3:])[:400]
        except OSError:
            err = ""
        self.finish("failed", reason=f"codex: {a['error'] or err or 'сессия кончилась без ответа'}", result=text)


class GatewayError(RuntimeError):
    def __init__(self, status, message, network=False):
        super().__init__(message)
        self.status = status
        self.network = network


class GatewayClient:
    """HTTP-клиент локального orch-gateway (127.0.0.1:47452) с Bearer-токеном из файла."""

    def __init__(self, url, token_file, autostart=None):
        parts = urllib.parse.urlsplit(url)
        self.host = parts.hostname or "127.0.0.1"
        self.port = parts.port or (443 if parts.scheme == "https" else 80)
        self.tls = parts.scheme == "https"
        self.token_file = token_file
        self.autostart = autostart
        self._token = ""

    def _read_token(self, force=False):
        if self._token and not force:
            return self._token
        try:
            with open(self.token_file, encoding="utf-8-sig") as f:
                tok = f.read().strip()
        except OSError as e:
            raise GatewayError(0, f"не прочитан токен шлюза ({type(e).__name__})", network=True) from None
        if not tok:
            raise GatewayError(0, "пустой токен шлюза", network=True)
        self._token = tok
        return tok

    def request(self, method, path, body=None, timeout=15, auth=True):
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        for attempt in range(2):
            headers = {"Host": f"{self.host}:{self.port}", "Accept": "application/json"}
            if auth:
                headers["Authorization"] = "Bearer " + self._read_token(force=attempt > 0)
            if payload is not None:
                headers["Content-Type"] = "application/json"
            conn_cls = http.client.HTTPSConnection if self.tls else http.client.HTTPConnection
            conn = conn_cls(self.host, self.port, timeout=timeout)
            try:
                conn.request(method, path, payload, headers)
                resp = conn.getresponse()
                raw = resp.read()
                status = resp.status
            except (OSError, http.client.HTTPException) as e:
                raise GatewayError(0, f"шлюз недоступен: {type(e).__name__}: {e}", network=True) from None
            finally:
                conn.close()
            if status == 401 and auth and attempt == 0:
                self._token = ""
                continue
            try:
                data = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError:
                data = {}
            if not isinstance(data, dict):
                data = {}
            return status, data
        raise GatewayError(401, "шлюз отклонил Bearer-токен")

    def health(self):
        try:
            status, data = self.request("GET", "/api/health", timeout=3, auth=False)
            return status == 200 and data.get("ok") is True and data.get("service") == "orch-gateway"
        except GatewayError:
            return False

    def ensure_running(self):
        global GATEWAY_LAST_BOOT
        if self.health():
            return True
        cfg = self.autostart
        if not isinstance(cfg, dict) or not cfg.get("cwd"):
            return False
        with GATEWAY_BOOT_LOCK:
            if self.health():
                return True
            if time.monotonic() - GATEWAY_LAST_BOOT < 30:
                return False
            GATEWAY_LAST_BOOT = time.monotonic()
            py = cfg.get("python") or sys.executable
            if os.name == "nt" and os.path.basename(py).lower() == "python.exe":
                pyw = os.path.join(os.path.dirname(py), "pythonw.exe")
                if os.path.exists(pyw):
                    py = pyw
            port = str(cfg.get("port") or self.port)
            cmd = [py, "-X", "utf8", "-m", "gateway", "serve", "--port", port]
            if cfg.get("data_dir"):
                cmd += ["--data-dir", str(cfg["data_dir"])]
            env = child_env()
            if cfg.get("pult_dir"):
                env["ORCH_PULT_DIR"] = str(cfg["pult_dir"])
            try:
                subprocess.Popen(cmd, cwd=str(cfg["cwd"]), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, env=env, creationflags=NO_WINDOW)
                log(f"[gateway] запускаю orch-gateway на порту {port}")
            except OSError as e:
                log(f"[gateway] не удалось запустить orch-gateway: {e}")
                return False
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                if self.health():
                    log(f"[gateway] orch-gateway готов на порту {port}")
                    return True
                time.sleep(0.5)
            return False

    def models(self):
        status, data = self.request("GET", "/api/models", timeout=10)
        if status != 200:
            raise GatewayError(status, data.get("error") or f"HTTP {status}")
        return data.get("models") or []

    def create_session(self, payload):
        status, data = self.request("POST", "/api/sessions", payload, timeout=15)
        if status not in (200, 201) or not isinstance(data.get("session"), dict):
            raise GatewayError(status, data.get("error") or f"HTTP {status}")
        return data["session"]

    def get_session(self, sid):
        status, data = self.request("GET", f"/api/sessions/{sid}", timeout=15)
        if status != 200 or not isinstance(data.get("session"), dict):
            raise GatewayError(status, data.get("error") or f"HTTP {status}")
        return data

    def send_message(self, sid, text, idempotency_key):
        return self.request("POST", f"/api/sessions/{sid}/messages",
                            {"text": text, "idempotency_key": idempotency_key, "for_user": True}, timeout=20)

    def interrupt(self, sid):
        return self.request("POST", f"/api/sessions/{sid}/interrupt", {}, timeout=10)


class GatewayRunner(Runner):
    """Исполнитель Пульта поверх локального orch-gateway (Antigravity, Codex, Kimi, Droid, Qwen, Claude).
    Сессия видна в #chat и VS Code, а продолжение через Пульт/Telegram идёт в ту же сессию s_... с idempotency_key."""

    def __init__(self, cfg, gateway_client=None):
        super().__init__(cfg)
        self.provider = cfg["provider"]
        self.gw_provider = cfg["gw_provider"]
        self.mode = cfg["gateway_mode"]
        self.prefix = f"[{cfg.get('name') or self.provider}] "
        self.gw = gateway_client or GatewayClient(cfg["gateway_url"], cfg["gateway_token_file"],
                                                  cfg.get("gateway_autostart"))
        self.catalog_entry = None
        self.catalog_at = 0.0
        self.legacy = None
        if cfg.get("legacy_resume") and self.provider in ("claude", "codex"):
            lcfg = dict(cfg, engine=self.provider)
            self.legacy = CodexRunner(lcfg) if self.provider == "codex" else Runner(lcfg)

    def _log(self, msg):
        log(self.prefix + msg)

    def limits(self, run):
        return f"Предел запуска: {run['minutes']} мин; дальше сессию остановят."

    def refresh_catalog(self, force=False):
        if not force and self.catalog_entry is not None and time.monotonic() - self.catalog_at < 60:
            return self.catalog_entry
        try:
            items = self.gw.models()
        except GatewayError:
            return self.catalog_entry
        for item in items:
            if isinstance(item, dict) and item.get("provider") == self.gw_provider:
                self.catalog_entry = item
                self.catalog_at = time.monotonic()
                return item
        return self.catalog_entry

    def _poll_models(self, cat):
        if not cat:
            return []
        out = []
        for m in (cat.get("models") or [])[:64]:
            if isinstance(m, dict) and m.get("id"):
                entry = {"id": str(m["id"]), "efforts": [str(e) for e in (m.get("efforts") or [])[:10] if e]}
                if m.get("label"):
                    entry["label"] = str(m["label"])[:80]
                out.append(entry)
        return out

    def _state_path(self, rid):
        return os.path.join(WORK, f"run-{rid}.gateway.json")

    def _save_state(self):
        a = self.active
        if not a:
            return
        os.makedirs(WORK, exist_ok=True)
        data = {"run_id": a["run"]["id"], "session_id": a["session"], "idempotency_key": a["idempotency_key"],
                "turn_id": a.get("turn_id") or "", "user_message_id": a["user_message_id"],
                "started": a["started"], "folder": a["folder"], "prompt": a["prompt"],
                "registered": bool(a.get("registered")), "submitted": bool(a["submitted"]),
                "submit_uncertain": bool(a.get("submit_uncertain")),
                "stopping": bool(a.get("stopping")), "stop_reason": a.get("stop_reason") or "",
                "stop_status": a.get("stop_status") or "stopped",
                "pending_finish": a.get("pending_finish")}
        tmp = a["state_file"] + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, a["state_file"])
        except OSError:
            pass

    def _report_checked(self, rid, **fields):
        """Отчёт серверу с явным результатом доставки: (ok, http_status, data)."""
        body = {k: v for k, v in fields.items() if v is not None}
        try:
            out = self.api("POST", f"/api/run/{rid}/report", body, timeout=30)
            return True, 200, out if isinstance(out, dict) else {}
        except self.cli.PultError as e:
            self._log(f"#{rid}: отчёт не принят (HTTP {e.status}): {e}")
            return False, int(e.status or 0), {}
        except Exception as e:
            self._log(f"#{rid}: сбой доставки отчёта: {type(e).__name__}: {e}")
            return False, 0, {}

    def _flush_pending_finish(self):
        a = self.active
        if not a or not a.get("pending_finish"):
            return True
        rid = a["run"]["id"]
        payload = dict(a["pending_finish"])
        ok, st, _ = self._report_checked(rid, **payload)
        if ok or st in (404, 409):
            for p in a.get("files") or ():
                try:
                    os.remove(p)
                except OSError:
                    pass
            self._log(f"#{rid} {a['run']['task']}: {payload['status']}" +
                      (f" — {payload['reason']}" if payload.get("reason") else ""))
            self.active = None
            return True
        return False

    def _finish_checked(self, status, result="", question="", reason=""):
        a = self.active
        if not a:
            return
        a["pending_finish"] = {"status": status, "session": a["session"], "result": result,
                               "question": question, "reason": reason}
        self._save_state()
        self._flush_pending_finish()

    def _check_local_limits(self):
        """Проверка срока и подтверждение остановки локально — работает даже без связи с VDS."""
        if self.active:
            a = self.active
            if a.get("pending_finish"):
                return
            if a.get("stopping"):
                self._drive_stop()
                return
            if time.time() - a["started"] > a["run"]["minutes"] * 60:
                self.stop(f"вышло время — {a['run']['minutes']} мин")
                return
        elif self.legacy and self.legacy.active:
            la = self.legacy.active
            if time.time() - la["started"] > la["run"]["minutes"] * 60:
                self.legacy.stop(f"вышло время — {la['run']['minutes']} мин")

    def _resolve_model_effort(self, run):
        cat = self.refresh_catalog() or {}
        model = (run.get("model") or "").strip()
        effort = (run.get("effort") or "").strip()
        models = cat.get("models") or []
        by_id = {m["id"]: list(m.get("efforts") or ()) for m in models if isinstance(m, dict) and m.get("id")}
        def_model = (cat.get("default_model") or "").strip()
        def_effort = (cat.get("default_effort") or "").strip()
        if not model:
            model = def_model
        elif by_id and model not in by_id:
            self._log(f"#{run['id']} {run['task']}: модель {model} не поддерживается {self.gw_provider}, беру {def_model or 'по умолчанию'}")
            model = def_model if def_model in by_id else next(iter(by_id))
        if model in by_id:
            effs = by_id[model]
            if not effs:
                effort = ""
            elif effort and effort not in effs:
                effort = def_effort if def_effort in effs else effs[0]
            elif not effort and def_effort in effs:
                effort = def_effort
        return model, effort

    def tick(self, hello=False):
        self._check_local_limits()
        if self.active and self.active.get("pending_finish"):
            self._flush_pending_finish()
        legacy_busy = bool(self.legacy and self.legacy.active)
        busy = self.active is not None or legacy_busy
        hello = hello or self.retry_recovery
        gw_ok = self.gw.health() or self.gw.ensure_running()
        cat = self.refresh_catalog() if gw_ok else self.catalog_entry
        unready_reason = ""
        if not gw_ok:
            ready, unready_reason = False, "локальный шлюз orch-gateway недоступен"
        elif cat is None:
            ready, unready_reason = False, f"каталог моделей {self.gw_provider} не получен от шлюза"
        elif not cat.get("available", True):
            ready, unready_reason = False, f"CLI {self.gw_provider} недоступен на ПК"
        elif not cat.get("pult_key", True):
            ready, unready_reason = False, f"у {self.gw_provider} не настроен ключ Пульта"
        else:
            ready = True
        body = {"host": self.host, "version": VERSION, "engine": f"gateway:{self.gw_provider}",
                "busy": busy or not ready, "ready": ready, "hello": hello,
                "wait": 0 if busy or hello else self.cfg["poll"]}
        if unready_reason:
            body["unready_reason"] = unready_reason
        if cat:
            if cat.get("default_model"):
                body["default_model"] = str(cat["default_model"])[:80]
            if cat.get("default_effort"):
                body["default_effort"] = str(cat["default_effort"])[:80]
            models = self._poll_models(cat)
            if models:
                body["models"] = models
        try:
            out = self.api("POST", "/api/runner/poll", body, timeout=self.cfg["poll"] + 30)
        except Exception:
            self.retry_recovery = True
            raise
        self.retry_recovery = False
        stop_ids = set(out.get("stop") or ())
        for run in out.get("mine") or []:
            if self.active is None and not (self.legacy and self.legacy.active):
                self.adopt(run, stop_ids=stop_ids)
        if self.active and self.active["run"]["id"] in stop_ids:
            self.stop("остановлена по просьбе человека")
            if self.active:
                time.sleep(WATCH_SEC)
            return
        if self.legacy and self.legacy.active and self.legacy.active["run"]["id"] in stop_ids:
            self.legacy.stop("остановлена по просьбе человека")
            if self.legacy.active:
                time.sleep(WATCH_SEC)
            return
        if out.get("run"):
            try:
                self.start(out["run"])
            except Exception as e:
                self.active = None
                self._log(f"#{out['run']['id']}: сбой запуска: {type(e).__name__}: {e}")
                self._report_checked(out["run"]["id"], status="failed", reason=f"исполнитель: {type(e).__name__}: {e}")
        if self.active:
            self.watch()
            time.sleep(WATCH_SEC)
        elif self.legacy and self.legacy.active:
            self.legacy.watch()
            time.sleep(WATCH_SEC)

    def start(self, run):
        rid = run["id"]
        folder = folder_for(self.cfg, run)
        if not os.path.isdir(folder):
            self._log(f"#{rid} {run['task']}: нет папки {folder}")
            self._report_checked(rid, status="failed", reason=f"нет папки проекта на этом компьютере: {folder}")
            return
        if (self.legacy and run.get("resume_of") and run.get("session")
                and not str(run["session"]).startswith("s_")):
            self._log(f"#{rid} {run['task']}: продолжаю прежнюю CLI-сессию {run['session']}")
            return self.legacy.start(run)
        if not (self.gw.health() or self.gw.ensure_running()):
            self._report_checked(rid, status="failed", reason="локальный шлюз orch-gateway недоступен")
            return
        cat = self.refresh_catalog(force=True)
        if cat is not None and not cat.get("pult_key", True):
            self._report_checked(rid, status="failed", reason=f"у провайдера {self.gw_provider} не настроен ключ Пульта")
            return
        prompt_text = self.prompt(run)
        sid = ""
        if run.get("resume_of") and str(run.get("session") or "").startswith("s_"):
            cand = str(run["session"])
            detail, last_err = None, None
            for attempt in range(3):
                try:
                    detail = self.gw.get_session(cand)
                    last_err = None
                    break
                except GatewayError as e:
                    last_err = e
                    if (e.network or e.status >= 500) and attempt < 2:
                        time.sleep(0.5 * (attempt + 1))
                        continue
                    break
            if last_err is not None:
                msg = ("шлюз временно недоступен при открытии предыдущей сессии — повторите продолжение"
                       if (last_err.network or last_err.status >= 500)
                       else f"предыдущая сессия шлюза {cand} недоступна ({last_err}) — запустите новую сессию с карточки")
                self._report_checked(rid, status="failed", reason=msg)
                return
            sess_info = detail["session"]
            if sess_info.get("deleted_at") or sess_info.get("provider") != self.gw_provider:
                self._report_checked(rid, status="failed",
                                     reason=f"предыдущая сессия шлюза {cand} удалена или принадлежит другому провайдеру — запустите новую сессию с карточки")
                return
            sid = cand
        if not sid:
            model, effort = self._resolve_model_effort(run)
            title = f"{run['task']} · {run.get('title') or ''}".strip(" ·")[:120]
            payload = {"provider": self.gw_provider, "cwd": folder, "mode": self.mode,
                       "title": title, "task_key": run["task"]}
            if model:
                payload["model"] = model
            if effort:
                payload["effort"] = effort
            try:
                sess = self.gw.create_session(payload)
            except GatewayError as e:
                self._log(f"#{rid} {run['task']}: не удалось создать сессию шлюза: {e}")
                self._report_checked(rid, status="failed", reason=f"шлюз не создал сессию: {e}")
                return
            sid = sess["id"]
        idem_key = f"pult-run-{rid}"
        state_file = self._state_path(rid)
        self.active = {"run": run, "session": sid, "bg": f"gateway:{sid}", "folder": folder,
                       "idempotency_key": idem_key, "turn_id": "", "user_message_id": None,
                       "registered": False, "submitted": False, "submit_uncertain": False,
                       "stopping": False, "stop_reason": "", "stop_status": "stopped",
                       "pending_finish": None, "started": time.time(), "week": None,
                       "state": "", "beat": 0.0, "prompt": prompt_text,
                       "state_file": state_file, "files": (state_file,)}
        self._save_state()
        self._log(f"#{rid} {run['task']}: сессия шлюза {sid} в {folder}")
        if self._register_working():
            self._submit_prompt()

    def _register_working(self):
        a = self.active
        if not a:
            return False
        if a.get("registered"):
            return True
        rid = a["run"]["id"]
        ok, st, out = self._report_checked(rid, status="working", session=a["session"],
                                           bg=a["bg"], folder=a["folder"])
        if not ok:
            if st in (404, 409):
                self._finish_checked("stopped", reason="заявка уже закрыта на сервере")
            return False
        a["registered"] = True
        self._save_state()
        if out.get("stop"):
            self.stop("остановлена по просьбе человека")
            return False
        return True

    def _submit_prompt(self):
        a = self.active
        if not a or a["submitted"] or a.get("stopping") or a.get("pending_finish"):
            return
        if not a.get("registered") and not self._register_working():
            return
        rid, sid = a["run"]["id"], a["session"]
        try:
            status, data = self.gw.send_message(sid, a["prompt"], a["idempotency_key"])
        except GatewayError as e:
            a["submit_uncertain"] = True
            self._save_state()
            self._log(f"#{rid} {a['run']['task']}: повтор отправки (сбой сети к шлюзу): {e}")
            return  # Неопределённый исход POST: повторим с тем же idempotency_key, без отката на CLI.
        if status in (200, 201, 202):
            a["submitted"] = True
            a["submit_uncertain"] = False
            if data.get("turn_id"):
                a["turn_id"] = str(data["turn_id"])
            if data.get("message_id") is not None:
                a["user_message_id"] = data["message_id"]
            self._save_state()
            return
        err = str(data.get("error") or f"HTTP {status}")
        if status == 409 and time.time() - a["started"] < 120:
            self._log(f"#{rid} {a['run']['task']}: шлюз занят ({err}), жду освобождения")
            return
        self._finish_checked("failed", reason=f"шлюз отклонил сообщение: {err}")

    def adopt(self, run, stop_ids=()):
        rid = run["id"]
        state_file = self._state_path(rid)
        saved = read_json(state_file) or {}
        if saved.get("pending_finish"):
            sid = str(saved.get("session_id") or run.get("session") or "")
            self.active = {"run": run, "session": sid, "bg": f"gateway:{sid}" if sid else "",
                           "folder": saved.get("folder") or run.get("folder") or "",
                           "idempotency_key": saved.get("idempotency_key") or f"pult-run-{rid}",
                           "turn_id": saved.get("turn_id") or "",
                           "user_message_id": saved.get("user_message_id"),
                           "registered": True, "submitted": bool(saved.get("submitted")),
                           "submit_uncertain": False, "stopping": bool(saved.get("stopping")),
                           "stop_reason": saved.get("stop_reason") or "",
                           "stop_status": saved.get("stop_status") or "stopped",
                           "pending_finish": saved["pending_finish"],
                           "started": saved.get("started") or time.time(), "week": None,
                           "state": "", "beat": 0.0, "prompt": saved.get("prompt") or "",
                           "state_file": state_file, "files": (state_file,)}
            self._log(f"#{rid} {run['task']}: досылаю неподтверждённый итог после перезапуска")
            self._flush_pending_finish()
            return
        bg = str(run.get("bg") or "")
        sess = str(run.get("session") or "")
        saved_sid = str(saved.get("session_id") or "")
        sid = (saved_sid if saved_sid.startswith("s_") else
               sess if sess.startswith("s_") else
               bg[len("gateway:"):] if bg.startswith("gateway:") else "")
        if not sid:
            if run.get("status") == "started" and not bg and not sess:
                if rid in stop_ids:
                    self._report_checked(rid, status="stopped", reason="остановлена по просьбе человека")
                    return
                self._log(f"#{rid} {run['task']}: восстанавливаю нестартовавшую заявку после потери ответа /poll")
                self.start(run)
                return
            if self.legacy:
                return self.legacy.adopt(run)
            self._report_checked(rid, status="failed", reason="исполнитель перезапускался, сессии уже нет")
            return
        if not (self.gw.health() or self.gw.ensure_running()):
            self.retry_recovery = True
            return
        try:
            self.gw.get_session(sid)
        except GatewayError as e:
            if e.network or e.status >= 500:
                self.retry_recovery = True
                return
            self._report_checked(rid, status="failed", reason=f"сессия шлюза {sid} не найдена после перезапуска")
            return
        started = saved.get("started") or (time.time() - minutes_since(run.get("started_at")) * 60)
        user_msg_id = saved.get("user_message_id")
        registered = bool(saved.get("registered") or (sess.startswith("s_") and bg.startswith("gateway:")))
        self.active = {"run": run, "session": sid, "bg": f"gateway:{sid}",
                       "folder": saved.get("folder") or run.get("folder") or "",
                       "idempotency_key": saved.get("idempotency_key") or f"pult-run-{rid}",
                       "turn_id": saved.get("turn_id") or "", "user_message_id": user_msg_id,
                       "registered": registered,
                       "submitted": bool(saved.get("submitted") and user_msg_id is not None),
                       "submit_uncertain": bool(saved.get("submit_uncertain")),
                       "stopping": bool(saved.get("stopping")),
                       "stop_reason": saved.get("stop_reason") or "",
                       "stop_status": saved.get("stop_status") or "stopped",
                       "pending_finish": None, "started": started, "week": None,
                       "state": "", "beat": 0.0,
                       "prompt": saved.get("prompt") or self.prompt(run),
                       "state_file": state_file, "files": (state_file,)}
        self._log(f"#{rid} {run['task']}: подхватил сессию шлюза {sid} после перезапуска")

    @staticmethod
    def _turn_slice(detail, user_message_id):
        """Ответ ассистента строго в пределах нашего хода (до следующего user-сообщения)."""
        if user_message_id is None:
            return "", False
        floor = int(user_message_id)
        text = ""
        superseded = False
        for msg in detail.get("messages") or []:
            if not isinstance(msg, dict):
                continue
            mid = int(msg.get("id") or 0)
            if mid <= floor:
                continue
            if msg.get("role") == "user":
                superseded = True
                break
            if msg.get("role") == "assistant":
                t = (msg.get("text") or "").strip()
                if t:
                    text = t
        return text, superseded

    @staticmethod
    def _reply_text(detail, user_message_id):
        return GatewayRunner._turn_slice(detail, user_message_id)[0]

    def read_status(self):
        return

    def text(self):
        a = self.active
        if not a:
            return ""
        try:
            detail = self.gw.get_session(a["session"])
        except GatewayError:
            return ""
        return self._reply_text(detail, a["user_message_id"])

    def stop(self, reason, status="stopped"):
        a = self.active
        if not a:
            return
        if not a.get("stopping"):
            a["stopping"] = True
            a["stop_reason"] = reason
            a["stop_status"] = status
            self._save_state()
        self._drive_stop()

    def _drive_stop(self):
        a = self.active
        if not a:
            return
        if a.get("pending_finish"):
            self._flush_pending_finish()
            return
        reason = a.get("stop_reason") or "остановлена по просьбе человека"
        status = a.get("stop_status") or "stopped"
        # Ход гарантированно не отправлялся в шлюз (напр. ждали 409 или не зарегистрировали) — чужой ход не трогаем!
        if not a["submitted"] and not a.get("submit_uncertain"):
            self._finish_checked(status, reason=reason)
            return
        try:
            detail = self.gw.get_session(a["session"])
        except GatewayError as e:
            if e.status == 404:
                self._finish_checked(status, reason=reason)
            else:
                self._log(f"#{a['run']['id']} {a['run']['task']}: остановка не подтверждена (шлюз недоступен: {e}), повторю")
            return
        sess = detail.get("session") or {}
        st = sess.get("status") or ""
        # Если исход POST был неопределённым, проверяем, попал ли наш prompt в шлюз, прежде чем прерывать.
        if not a["submitted"] and a.get("submit_uncertain"):
            users = [m for m in (detail.get("messages") or []) if isinstance(m, dict) and m.get("role") == "user"]
            last_u = users[-1] if users else None
            if last_u and (last_u.get("text") or "").strip() == (a.get("prompt") or "").strip():
                a["user_message_id"] = last_u.get("id")
                a["submitted"] = True
                a["submit_uncertain"] = False
                self._save_state()
            elif st not in GATEWAY_ACTIVE:
                self._finish_checked(status, reason=reason)
                return
            else:
                # Активен другой ход, наш POST не дошёл — чужой ход не прерываем.
                self._finish_checked(status, reason=reason)
                return
        reply, superseded = self._turn_slice(detail, a["user_message_id"])
        if superseded:
            # После нашего хода уже начался другой ход — наш ход завершён, чужой не прерываем!
            self._finish_checked(status, reason=reason, result=reply)
            return
        if st in GATEWAY_ACTIVE:
            try:
                int_status, _ = self.gw.interrupt(a["session"])
                if int_status >= 500:
                    self._log(f"#{a['run']['id']} {a['run']['task']}: шлюз ещё завершает ход (HTTP {int_status}), жду подтверждения")
            except GatewayError as e:
                self._log(f"#{a['run']['id']} {a['run']['task']}: не удалось передать interrupt ({e}), повторю")
            return
        self._finish_checked(status, reason=reason, result=reply)

    def watch(self):
        a, run = self.active, self.active["run"]
        if a.get("pending_finish"):
            self._flush_pending_finish()
            return
        if a.get("stopping"):
            self._drive_stop()
            return
        if time.time() - a["started"] > run["minutes"] * 60:
            return self.stop(f"вышло время — {run['minutes']} мин")
        if not a.get("registered"):
            if not self._register_working():
                return
        if not a["submitted"]:
            self._submit_prompt()
            return
        try:
            detail = self.gw.get_session(a["session"])
        except GatewayError as e:
            if e.network or e.status >= 500:
                return
            if e.status == 404:
                return self._finish_checked("failed", reason="сессия удалена в шлюзе")
            return
        sess = detail.get("session") or {}
        st = sess.get("status") or ""
        reply, superseded = self._turn_slice(detail, a["user_message_id"])
        if superseded:
            # Наш ход уже завершился, и в этом же чате пошёл следующий ход — фиксируем строго наш ответ!
            q = question_of(reply)
            return self._finish_checked("asked" if q else "done", question=q, result=reply)
        if st == "awaiting_permission":
            if a["state"] != "blocked":
                perms = detail.get("pending_permissions") or []
                first = perms[0] if perms and isinstance(perms[0], dict) else {}
                title = first.get("title") or first.get("tool") or first.get("kind") or "действие инструмента"
                ok, _, _ = self._report_checked(run["id"], status="blocked", session=a["session"],
                                                question=f"Ждёт разрешения в чате (#chat): {title}")
                if ok:
                    a["state"] = "blocked"
            return
        if st in ("starting", "working"):
            if a["state"] == "blocked":
                ok, _, _ = self._report_checked(run["id"], status="working", session=a["session"])
                if ok:
                    a["state"] = st
            else:
                a["state"] = st
            if time.time() - a["beat"] > 60:
                a["beat"] = time.time()
                self._report_checked(run["id"], session=a["session"])
            return
        if st == "idle":
            q = question_of(reply)
            return self._finish_checked("asked" if q else "done", question=q, result=reply)
        if st == "stopped":
            return self._finish_checked("stopped", reason=detail.get("last_error") or "сессия остановлена в шлюзе", result=reply)
        if st == "error":
            return self._finish_checked("failed", reason=detail.get("last_error") or "ошибка сессии в шлюзе", result=reply)

    def run_forever(self):
        self._log(f"исполнитель {VERSION} (gateway:{self.gw_provider}): {self.cfg['pult']['url']}, "
                  f"шлюз {self.cfg['gateway_url']}, папки от {self.cfg['base']}")
        hello = True
        while True:
            try:
                self.tick(hello)
                hello = False
            except self.cli.PultError as e:
                self._log(f"Пульт: {e}")
                self._check_local_limits()
                time.sleep(min(30, WATCH_SEC) if self.active else 30)
            except Exception as e:
                self._log(f"сбой: {type(e).__name__}: {e}")
                self._check_local_limits()
                time.sleep(min(30, WATCH_SEC) if self.active else 30)


def build_runner(cfg):
    if cfg["engine"] == "gateway":
        return GatewayRunner(cfg)
    if cfg["engine"] == "codex":
        return CodexRunner(cfg)
    return Runner(cfg)


class MultiRunner:
    """Единый процесс для нескольких исполнителей Пульта: отдельный поток-цикл на каждого участника."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.runners = [build_runner(item) for item in cfg["executors"]]

    def run_forever(self):
        log(f"мульти-исполнитель {VERSION}: {len(self.runners)} исполнителей")
        threads = []
        for idx, r in enumerate(self.runners):
            name = r.cfg.get("name") or r.cfg.get("provider") or r.cfg.get("engine") or f"r{idx}"
            t = threading.Thread(target=r.run_forever, name=f"pult-runner-{name}", daemon=True)
            t.start()
            threads.append(t)
        while any(t.is_alive() for t in threads):
            time.sleep(1)


def cmd_statusline(path):
    """Строка состояния сессии: Claude Code передаёт сюда JSON с rate_limits — исполнитель читает его из файла."""
    data = sys.stdin.buffer.read().decode("utf-8", "replace")
    try:
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            f.write(data)
        os.replace(path + ".tmp", path)
    except OSError:
        pass
    try:
        d = json.loads(data)
        week = ((d.get("rate_limits") or {}).get("seven_day") or {}).get("used_percentage")
        print(f"Пульт · {d.get('session_name') or ''}" + (f" · неделя {week:g}%" if week is not None else ""))
    except (ValueError, TypeError, AttributeError):
        print("Пульт")


def folders_state(cfg, projects, claude_json=None):
    """Проекты без папки на этом компьютере и папки, которым claude не доверяет: {папка: [проекты]};
    у git-репо — его корень, доверие принимается там."""
    missing, untrusted = [], {}
    for p in projects:
        folder = folder_for(cfg, {"project": p["id"], "project_path": p["path"]})
        if not os.path.isdir(folder):
            missing.append(p["id"])
        elif not trusted(folder, claude_json):
            untrusted.setdefault(git_root(folder) or folder, []).append(p["id"])
    return missing, untrusted


def cmd_check(cfg):
    if cfg["engine"] == "multi":
        for i, item in enumerate(cfg["executors"]):
            if i:
                print("---")
            cmd_check(item)
        return
    cli = cfg["cli"]
    me = cli.request(cfg["pult"], "GET", "/api/me")["me"]
    print(f"Пульт: {cfg['pult']['url']} — ключ модели «{me['name']}» ({me['id']})"
          + ("" if me["kind"] == "model" else " — НЕ модель: исполнителю нужен ключ модели"))
    engine = cfg["engine"]
    if engine == "gateway":
        gw = GatewayClient(cfg["gateway_url"], cfg["gateway_token_file"], cfg.get("gateway_autostart"))
        ok = gw.health()
        print(f"шлюз {cfg['gateway_url']}: {'доступен' if ok else 'НЕДОСТУПЕН'} (провайдер {cfg['gw_provider']}, режим {cfg['gateway_mode']})")
        if ok:
            try:
                entry = next((m for m in gw.models() if m.get("provider") == cfg["gw_provider"]), None)
            except GatewayError as e:
                entry = None
                print(f"  /api/models: ошибка — {e}")
            if entry:
                print(f"  доступен: {entry.get('available')}, ключ Пульта: {entry.get('pult_key')}, "
                      f"модель по умолчанию: {entry.get('default_model')} ({entry.get('default_effort') or '-'})")
    else:
        rc, out = claude(cfg, "--version", timeout=60, name=engine)
        print(f"{engine}: {out.strip().splitlines()[-1] if out.strip() else 'не найден'}" + ("" if rc == 0 else f" (код {rc})"))
    print(f"папки проектов — от {cfg['base']}" + ("" if os.path.isdir(cfg["base"]) else " — ТАКОЙ ПАПКИ НЕТ"))
    st = cli.request(cfg["pult"], "GET", "/api/state")
    missing, untrusted = folders_state(cfg, st["projects"])
    print(f"проектов {len(st['projects'])}, папки нет у {len(missing)}" + (f": {', '.join(missing)}" if missing else ""))
    if untrusted and engine == "claude":  # доверие папкам — забота Claude Code; Codex исполнитель запускает без него
        print(f"claude не доверяет {len(untrusted)} папкам — сессии там не запустятся. Доверить разом — "
              f"pult_runner.py trust; или в каждой один раз: claude → «Yes, proceed» → /exit (у git-репо — в его корне):")
        for folder, ids in sorted(untrusted.items()):
            print(f"  {folder}  ← {', '.join(ids)}")
    mcp = {}
    for p in st["projects"] if engine == "claude" else ():
        folder = folder_for(cfg, {"project": p["id"], "project_path": p["path"]})
        names = unanswered_mcp(folder) if os.path.isdir(folder) else []
        if names:
            mcp.setdefault((folder, ", ".join(names)), []).append(p["id"])
    if mcp:
        print(f"у {len(mcp)} папок серверы MCP проекта без ответа — сессия отклоняет их на время работы; "
              f"включить насовсем — claude в папке → в окне серверов отметить нужные → /exit:")
        for (folder, names), ids in sorted(mcp.items()):
            print(f"  {folder}  ← {', '.join(ids)}: {names}")


def cmd_trust(cfg, yes, claude_json=None):
    st = cfg["cli"].request(cfg["pult"], "GET", "/api/state")
    untrusted = folders_state(cfg, st["projects"], claude_json)[1]
    if not untrusted:
        print("claude доверяет всем папкам проектов — делать нечего")
        return
    print(f"claude не доверяет {len(untrusted)} папкам (у git-репо — его корень):")
    for folder, ids in sorted(untrusted.items()):
        print(f"  {folder}  ← {', '.join(ids)}")
    print("Доверить — то же, что «Yes, proceed» в каждой: в доверенной папке Claude Code без вопроса выполняет "
          "команды из её настроек (хуки в .claude/settings.json). Доверяйте только своим папкам.")
    try:
        ok = yes or input("Доверить все? [y/N] ").strip().lower() in ("y", "yes", "д", "да")
    except EOFError:  # без терминала — как «нет»
        ok = False
    if not ok:
        print("ничего не изменено")
        return
    backup = trust(sorted(untrusted), claude_json)
    left = [f for f in sorted(untrusted) if not trusted(f, claude_json)]
    print(f"доверено папок: {len(untrusted) - len(left)}; копия файла до правки — {backup}"
          + (f"; не записалось (файл переписала другая программа — повторите): {', '.join(left)}" if left else ""))


def cmd_autostart(on, config=None):
    if os.name != "nt":
        raise SystemExit("autostart — только для Windows; на Linux и macOS — служба, см. docs/install.md")
    startup = os.path.join(os.environ["APPDATA"], "Microsoft", "Windows", "Start Menu", "Programs", "Startup")
    name = os.path.splitext(os.path.basename(config))[0] if config else ""
    lnk = os.path.join(startup, f"Pult runner ({name}).lnk" if name else "Pult runner.lnk")
    run_args = (f'--config "{os.path.abspath(config_path(config))}" ' if config else "") + "run"
    if not on:
        if os.path.exists(lnk):
            os.remove(lnk)
        print("автозапуск снят")
        return
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    ps1 = os.path.join(WORK, "autostart.ps1")
    os.makedirs(WORK, exist_ok=True)
    with open(ps1, "w", encoding="utf-8-sig") as f:  # PowerShell 5.1 читает кириллицу в пути только с BOM
        f.write(f"$s = (New-Object -ComObject WScript.Shell).CreateShortcut('{lnk}')\n"
                f"$s.TargetPath = '{pyw}'\n$s.Arguments = '-X utf8 \"{os.path.abspath(__file__)}\" {run_args}'\n"
                f"$s.WorkingDirectory = '{HERE}'\n$s.WindowStyle = 7\n$s.Description = 'Исполнитель Пульта'\n$s.Save()\n")
    subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", ps1], check=True,
                   creationflags=NO_WINDOW)
    os.remove(ps1)
    print(f"автозапуск: {lnk}")


def main(argv=None):
    p = argparse.ArgumentParser(prog="pult_runner.py", description="Исполнитель Пульта: сессии ИИ по заявкам")
    p.add_argument("--config", help="файл настроек вместо .local/runner.json (путь или имя в .local/)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    sub.add_parser("check")
    tr = sub.add_parser("trust")
    tr.add_argument("--yes", action="store_true")
    au = sub.add_parser("autostart")
    au.add_argument("state", choices=("on", "off"))
    sl = sub.add_parser("statusline")
    sl.add_argument("file")
    args = p.parse_args(argv)
    if args.cmd == "statusline":
        return cmd_statusline(args.file)
    if args.cmd == "autostart":
        return cmd_autostart(args.state == "on", args.config)
    cfg = load_cfg(args.config)
    if args.cmd == "check":
        return cmd_check(cfg)
    if args.cmd == "trust":
        if cfg["engine"] != "claude":
            raise SystemExit("trust — доверие папкам для claude; исполнителю Codex оно не нужно")
        return cmd_trust(cfg, args.yes)
    global LOG_NAME
    LOG_NAME = cfg.get("log_name") or LOG_NAMES[cfg["engine"]]
    ports = [cfg.get("lock_port") or LOCK_PORTS[cfg["engine"]]] + list(cfg.get("extra_lock_ports") or [])
    locks = []
    try:
        for port in dict.fromkeys(ports):
            sock = socket.socket()
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                for s in locks:
                    s.close()
                raise SystemExit(f"исполнитель {cfg['engine']} уже работает (занят порт {port})") from None
            locks.append(sock)
        (MultiRunner(cfg) if cfg["engine"] == "multi" else build_runner(cfg)).run_forever()
    except KeyboardInterrupt:
        log("остановлен")
    finally:
        for s in locks:
            s.close()


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    sys.exit(main())
