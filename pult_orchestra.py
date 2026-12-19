#!/usr/bin/env python3
"""Persistent Pult coordinator. Models plan the work; this process transports and records it.

python -X utf8 pult_orchestra.py --config runner-orchestra.json check|run
Agents use event/worker/tell with UTF-8 JSON files; no model calls are used for polling.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import time
import uuid

import pult_runner as runner
import pult_budget as budget
import pult_usage as usage
import pult_global_usage as global_usage
import pult_handoff as handoff
import pult_participants as participants
import pult_quota_handoff as quota_handoff
from pult_environment import child_environment
from pult_orchestra_acp import AcpSession

VERSION = "orchestra-8"
KINDS = {"proposal", "objection", "decision", "ack", "summary", "tool", "message", "question",
         "progress", "review", "checkpoint", "paused", "done"}
UUID = re.compile(r"^[a-f0-9-]{36}$")
SECRET = re.compile(r"(?i)(?:sk-[a-z0-9_-]{16,}|gh[pousr]_[a-z0-9]{20,}|\b\d{8,12}:[a-z0-9_-]{30,}|"
                    r"bearer\s+[a-z0-9._~-]{12,}|(?:token|api[_-]?key|password)\s*[=:]\s*[^\s,;]{8,})")
GATE = re.compile(r"(?im)(do you trust|trust (?:this|the) (?:folder|directory)|would you like to (?:run|allow)|"
                  r"allow (?:once|always|this|execution)|approve (?:this|once)|permission required|"
                  r"requires? (?:your )?approval|\[y/n\]|yes, (?:proceed|allow)|sign in to|log in to)")
BUSY = re.compile(r"(?im)(esc to interrupt|ctrl.?c to interrupt|esc to cancel|working\s*\(|thinking\s*\("
                  r"|^\s*[🌑🌒🌓🌔🌕🌖🌗🌘]\s*·)")
PRIVATE_VALUES = set()


def clean(text):
    text = SECRET.sub("[REDACTED]", str(text))
    for secret in PRIVATE_VALUES:
        text = text.replace(secret, "[REDACTED]")
    return text


def read(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return default


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp-" + uuid.uuid4().hex)
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, path)


def screen_state(text):
    tail = "\n".join(text.splitlines()[-24:])
    if GATE.search(tail):
        return "permission"
    # A slash-command palette also contains a prompt marker, but is not a free
    # message input. Preserve human navigation instead of pasting a worker task.
    if any(re.match(r"^[›❯>]\s*/\S*\s*$", re.sub(r"^[\s│┃┆║╭╰╮╯─┌└┐┘]+", "", line).rstrip(" │┃║"))
           for line in tail.splitlines()):
        return "attention"
    if BUSY.search(tail):
        return "working"
    if any(re.match(r"^[›❯>]", re.sub(r"^[\s│┃┆║╭╰╮╯─┌└┐┘]+", "", line))
           for line in tail.splitlines()[-12:]):
        return "ready"
    return "observing"


def input_state(agent):
    if agent.get('transport') == 'acp':
        return agent.get('acp_phase', 'starting')
    return screen_state(agent['terminal'])


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class SendError(RuntimeError):
    def __init__(self, reason, safe_retry=False):
        self.reason = reason
        self.safe_retry = safe_retry
        super().__init__('Reeves send was not confirmed: ' + reason)


def inside(path, root):
    p, root = Path(path).resolve(), Path(root).resolve()
    if p != root and root not in p.parents:
        raise ValueError("path is outside the assigned workspace")
    return p


class Reeves:
    def __init__(self, cfg):
        self.cmd = cfg.get("reeves") or [shutil.which("node") or "node", str(
            Path.home() / "AppData/Roaming/npm/node_modules/reevesagents/dist/cli.js")]
        self.codex = cfg.get("codex") or participants.cli_command("codex") or runner.find_codex()
        self.guarded_winmux = cfg.get("guarded_winmux") if os.name == "nt" else None
        self.reeves_registry = cfg.get("reeves_registry")

    def environment(self):
        env = runner.child_env()
        executable = Path(self.codex[0] if isinstance(self.codex, list) else self.codex)
        # Explorer's login environment does not include the VS Code extension's
        # private bin directory. Reeves discovers providers by name in PATH.
        if executable.is_absolute() and executable.is_file():
            env["PATH"] = str(executable.parent) + os.pathsep + env.get("PATH", "")
        native = [command for client in ('cc','kimi','qwen','droid','gemini','antigravity')
                  if (command := participants.cli_command(client))]
        env = child_environment(env, executables=[self.codex, self.cmd, *native])
        if self.guarded_winmux:
            env["REEVES_WINMUX_ENTRY"] = self.guarded_winmux
            # The provisioned Windows PTY renders with xterm-headless.
            env["TERM"] = "xterm-256color"
        if self.reeves_registry:
            env["REEVES_REGISTRY"] = self.reeves_registry
        return env

    def call(self, *args, data=True, env=None):
        p = subprocess.run([*self.cmd, *map(str, args)], capture_output=True, text=True,
                           encoding="utf-8", timeout=35, env=self.environment() if env is None else env,
                           **({"creationflags": runner.NO_WINDOW} if os.name == "nt" else {}))
        if p.returncode:
            raise RuntimeError(clean((p.stderr or p.stdout)[-1200:]))
        return json.loads(p.stdout) if data else p.stdout

    def agents(self, run_id=None):
        try:
            return self.call("agents", *([run_id] if run_id else []), "--json")
        except RuntimeError as exc:
            if not run_id or 'run not found:' not in str(exc):
                raise
            # Native stop archives and removes the active group immediately.
            # Only a positive 'ended' history record confirms that disappearance.
            records = self.call('history', '--json')
            if any(x.get('id') == run_id and x.get('status') == 'ended' and x.get('ended_at') for x in records):
                return []
            raise

    def peek(self, ident):
        value = self.call("peek", ident, "--lines", "120", "--json")
        return clean("\n".join(value.get("lines", [])))

    def native_control(self, item, key=None, sha=None):
        if not self.guarded_winmux:
            raise RuntimeError("Защищённая отправка клавиш недоступна в этом сеансе.")
        request = {
            "group": item.get("tmux_session"), "pane": item.get("tmux_pane_id"),
            "window": item.get("tmux_window_id"), "pid": item.get("pane_pid"),
        }
        command = "pult-native-screen"
        if key is not None:
            request.update(key=key, sha=sha)
            command = "pult-native-key"
        result = subprocess.run(
            [shutil.which("node") or "node", self.guarded_winmux, command],
            input=json.dumps(request), capture_output=True, text=True, encoding="utf-8",
            timeout=10, env=self.environment(), creationflags=runner.NO_WINDOW,
        )
        if result.returncode == 78:
            raise RuntimeError("Экран изменился. Проверьте новый снимок и подтвердите действие заново.")
        if result.returncode:
            raise RuntimeError("Защищённая отправка клавиш недоступна в этом сеансе.")
        if key is None:
            value = json.loads(result.stdout)
            if (not isinstance(value, dict) or not isinstance(value.get("view"), str)
                    or not re.fullmatch(r"[0-9a-f]{64}", str(value.get("sha", "")))):
                raise ValueError("Некорректный снимок терминала.")
            return value

    def screen(self, item):
        terminal = self.peek(item["id"])[-16000:]
        if screen_state(terminal) not in ("permission", "attention"):
            return terminal, ""
        try:
            observed = self.native_control(item)
        except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired):
            return terminal, ""
        terminal = clean(observed["view"])[-16000:]
        receipt = observed["sha"] if screen_state(terminal) in ("permission", "attention") else ""
        return terminal, receipt

    def native_key(self, run_id, ident, key, sha):
        item = next((row for row in self.agents(run_id) if row["id"] == ident and not row.get("ended_at")), None)
        if not item:
            raise RuntimeError("Участник завершён.")
        self.native_control(item, key, sha)

    def spawn(self, profile, folder, name, run_id=None):
        args = ["spawn", f"{profile['provider']}:{profile.get('role', 'worker')}:{profile['model']}",
                "--cwd", str(folder), "--name", name, "--json"]
        if run_id:
            args += ["--run", run_id]
        if profile.get("effort"):
            args += ["--effort", profile["effort"]]
        extra = profile.get("extra_args", [])
        if extra:
            if any(re.search(r"\s", str(x)) for x in extra):
                raise ValueError("Reeves 2.2.0 extra_args must be separate space-free flags")
            args += ["--extra-args", " ".join(extra)]
        if profile['provider'] == 'cc':
            # A subscription reading must describe the login actually running the task.
            env = {k: v for k, v in self.environment().items()
                   if not k.upper().startswith(('ANTHROPIC_', 'CLAUDE_')) and k.upper() != 'CLAUDECODE'}
            return self.call(*args, env=env)
        # No --skip or implicit authorization of native prompts.
        return self.call(*args)

    def supports(self, provider):
        return provider in ('codex', 'hermes', 'kimi', 'cc')

    def send(self, ident, text, provider=None):
        if len(self.cmd) != 2:
            raise RuntimeError('Guarded send requires the configured node + Reeves CLI pair.')
        helper = Path(__file__).with_name('pult_reeves_send.cjs')
        result = subprocess.run([self.cmd[0], str(helper), self.cmd[1]],
                                input=json.dumps({'agent': ident, 'text': text, 'provider': provider}, ensure_ascii=False),
                                capture_output=True, text=True, encoding='utf-8', timeout=35,
                                env=self.environment(),
                                **({'creationflags': runner.NO_WINDOW} if os.name == 'nt' else {}))
        if result.returncode:
            raise RuntimeError('Reeves guarded send failed; no automatic replay was attempted.')
        sent = json.loads(result.stdout)
        if sent.get('sent') is not True:
            raise SendError(clean(sent.get('reason', 'unconfirmed')), sent.get('phase') == 'before_paste')
        return sent

    def stop(self, run_id):
        self.call("stop", run_id, "--yes", data=False)


class OrchestraRunner(runner.Runner):
    def __init__(self, cfg, transport=None, usage_factory=None):
        super().__init__(cfg)
        self.transport = transport or Reeves(cfg)
        self.acp_sessions = {}
        self.root = Path(cfg["work"])
        self.root.mkdir(parents=True, exist_ok=True)
        self.usage_factory = usage_factory or usage.UsageCollector
        self.usage_collector = None
        self.usage_run = None
        self.page_usage = None
        self.page_usage_request = None
        self._usage_skip_until = 0.0
        page_cfg = cfg.get('global_usage')
        if page_cfg is True or isinstance(page_cfg, dict) and page_cfg.get('enabled', True):
            options = page_cfg if isinstance(page_cfg, dict) else {}
            self.page_usage = global_usage.PageCollector(self.usage_factory,
                lambda value: save(self.root / 'global-usage.json', value),
                saved=read(self.root / 'global-usage.json', {}), pool_refs=options.get('pool_refs'))
        self.qwen_bridge = None
        if cfg.get('qwen_visible_bridge'):
            try:
                # An independently owned receiver may already serve the extension.
                with socket.create_connection(('127.0.0.1', 47450), timeout=.2):
                    pass
            except OSError:
                import pult_qwen_bridge
                try:self.qwen_bridge = pult_qwen_bridge.start()
                except OSError:print('Qwen: локальный приёмник47450 недоступен; запуск Qwen требует свежего источника.',flush=True)

    def remote(self, **body):
        return self.api("POST", f"/api/run/{self.active['run']['id']}/orchestra", body)

    def update_usage(self, *, auto=False, manual=False, final=False):
        """One collector per run; only its public snapshot enters durable state."""
        a = self.active
        run_id = a['run']['id']
        if self.usage_collector is None or self.usage_run != run_id:
            if self.usage_collector is not None:
                self.usage_collector.close()
            self.usage_collector = self.usage_factory()
            self.usage_run = run_id
            self.usage_collector.restore(a.get('usage'))
        collector = self.usage_collector
        message = None
        if not final and (auto or manual):
            message = collector.start(manual=manual)
        a['usage'] = collector.snapshot(a['agents'].values())
        if final:
            collector.close()
            self.usage_collector = None
            self.usage_run = None
            a['usage']['collecting'] = False
        return message if manual else a['usage']

    def persist(self):
        a = self.active
        value = {k: v for k, v in a.items() if k != "events"}
        save(Path(a["dir"]) / "coordinator.json", value)
        save(self.root / "active.json", {"run": a["run"]["id"], "dir": a["dir"]})

    def event(self, kind, text, agent="coordinator"):
        a = self.active
        a["seq"] += 1
        a["events"].append({"source": "coordinator", "seq": a["seq"], "kind": kind,
                            "agent": agent, "text": clean(text)[:16000]})
        # Persist the outbox before upload, so retries are idempotent across a restart.
        save(Path(a["dir"]) / "pending-events.json", a["events"])

    def authorization_for(self, run):
        """Local operator grants are bound to a task, requester and exact run IDs."""
        grant = self.cfg.get('task_authorizations', {}).get(run['task'], {})
        if (not grant.get('authorization') or not grant.get('source') or
                grant.get('requester') != run.get('requested_by') or
                run['id'] not in grant.get('run_ids', [])):
            return {}
        return dict(grant)

    def time_policy_for(self, run, grant, use_operator=True):
        """Resolve time only; native permissions and budget remain separate."""
        if run.get('handoff'):
            carried = run['handoff']['budget']
            if carried['no_deadline']:
                return {'mode': 'no_deadline', 'origin': 'handoff', 'authorization': f"handoff #{run['handoff']['id']}"}
            return {'mode': 'selected_minutes', 'minutes': run['minutes'], 'expires_at': carried['deadline']}
        if grant.get('no_deadline') is True:
            return {'mode': 'no_deadline', 'origin': 'task_authorization',
                    'authorization': grant.get('authorization', ''), 'source': grant.get('source', '')}
        policy = self.cfg.get('time_policy', {}) if use_operator else {}
        if (isinstance(policy, dict) and policy.get('mode') == 'no_deadline' and
                isinstance(policy.get('requester'), str) and policy['requester'] and
                policy['requester'] == run.get('requested_by') and
                all(isinstance(policy.get(k), str) and policy[k].strip() for k in ('authorization', 'source'))):
            return {k: policy[k] for k in ('mode', 'requester', 'authorization', 'source')} | {'origin': 'operator'}
        return {'mode': 'selected_minutes', 'minutes': run['minutes']}

    def deadline_seconds(self):
        policy = self.active.get('time_policy')
        if policy is None:
            policy = self.time_policy_for(self.active['run'], self.active.get('authorization', {}), use_operator=False)
        if policy['mode'] == 'no_deadline':
            return None
        if policy.get('expires_at') is not None:
            return policy['expires_at'] - self.active['started']
        return policy['minutes'] * 60

    def agent_limit(self):
        return max(1, min(6, int(self.active.get('authorization', {}).get('max_agents', self.cfg['max_agents']))))

    def authorized_profile(self, profile):
        profile = dict(profile)
        provider = profile['provider']
        if provider not in self.active.get('authorization', {}).get('unattended_providers', []):
            return profile
        args = list(profile.get('extra_args', []))
        if provider == 'codex':
            # Preserve the native workspace sandbox and installed guards. "never"
            # fails closed for unavailable access instead of opening a human prompt.
            for flag in ('--ask-for-approval', '-a'):
                while flag in args:
                    pos = args.index(flag)
                    del args[pos:pos + 2]
            args += ['--ask-for-approval', 'never']
        elif provider == 'droid':
            args += ['--auto', 'high']
        elif provider == 'kimi':
            # Kimi 2.6: --yolo still asks for risky actions. --auto is its native
            # Never Ask mode; installed guards and the exact task grant remain.
            args = [arg for arg in args if arg not in ('--yolo', '-y', '--auto')]
            args += ['--auto']
        else:
            raise ValueError('Нет проверенного unattended-профиля для ' + provider)
        profile['extra_args'] = args
        return profile

    def defer_final(self, error):
        """Release only a positively stopped group; keep a durable delivery outbox."""
        a = self.active
        if (a['reeves_run'] or a['agents']) and not a.get('group_stopped'):
            raise RuntimeError('Нельзя отложить отчёт до подтверждённой остановки группы.')
        path = self.root / 'deferred-reports' / f"run-{a['run']['id']}.json"
        previous = read(path, {})
        attempts = previous.get('attempts', 0) + 1
        record = {'run': a['run']['id'], 'dir': a['dir'], 'attempts': attempts,
                  'retry_at': time.time() + min(3600, 60 * 2 ** min(attempts - 1, 6)),
                  'error': clean(str(error))[:1000], 'status': 'pending'}
        a['report_delivery'] = record
        self.event('error', 'Группа подтверждённо завершена; финальный отчёт недоступен. '
                   'Он сохранён для повторной доставки: ' + record['error'])
        self.persist()
        save(path, record)  # Audit and state must exist before releasing the active pointer.
        save(self.root / 'active.json', {})
        self.active = None

    def retry_deferred(self):
        if self.active:
            return
        for path in sorted((self.root / 'deferred-reports').glob('run-*.json')):
            record = read(path)
            if record.get('status') != 'pending' or record['retry_at'] > time.time():
                continue
            state = read(Path(record['dir']) / 'coordinator.json')
            if not state or not state.get('final') or (state['reeves_run'] and not state.get('group_stopped')):
                raise RuntimeError('Повреждён outbox финального отчёта: ' + str(path))
            self.active = state
            state['events'] = read(Path(record['dir']) / 'pending-events.json', [])
            try:
                self.deliver_final()
                record.update(status='delivered', delivered_at=time.time())
                save(path, record)
            except (self.cli.PultError, RuntimeError) as exc:
                self.defer_final(exc)
            return  # One attempt per poll; no model request, key press or hot retry loop.

    def stop_for_budget(self, error):
        self.active["quota_stop"] = {"code": error.code, "provider": error.provider}
        return self.stop(str(error))

    def prepare_quota_handoff(self, state):
        if self.cfg.get("auto_quota_handoff") is not True or self.cfg.get("handoff_enabled") is not True:
            return
        stop = state.get("quota_stop", {})
        release = state.get("writer_release") or {}
        run = state["run"]
        grant = self.authorization_for(run).get("quota_handoff")
        if (not grant or stop.get("code") != "provider_exhausted"
                or state["final"]["status"] != "stopped" or not state.get("group_stopped")):
            return
        directory = self.root / "quota-handoffs"
        queue = directory / f"run-{run['id']}.json"
        if queue.exists():
            return
        try:
            control = self.api("GET", "/api/control-center", timeout=8)
            target = quota_handoff.target_from_control(
                control.get("participants", []), grant, run["project"], time.time())
            if not target:
                return
            now = time.time()
            body = quota_handoff.proposal(run, grant, {**stop, "observation": state.get("budget_share")},
                                          release, target, now=now)
        except (self.cli.PultError, budget.BudgetError, KeyError, ValueError) as exc:
            runner.log(f"#{run['id']}: безопасная смена по квоте ожидает проверки ({type(exc).__name__}).")
            return
        if body:
            directory.mkdir(parents=True, exist_ok=True)
            scope = {key: run[key] for key in ("task", "id", "requested_by")}
            save(queue, {"status": "pending", "body": body, "scope": scope, "grant": grant,
                         "expires_at": min(now + 180, release.get("deadline") or now + 180)})

    def send_quota_handoff(self):
        if self.cfg.get("auto_quota_handoff") is not True or self.cfg.get("handoff_enabled") is not True:
            return
        for path in sorted((self.root / "quota-handoffs").glob("run-*.json")):
            record = read(path)
            if record.get("status") != "pending":
                continue
            if time.time() >= record["expires_at"]:
                record["status"] = "expired"
            elif self.authorization_for(record["scope"]).get("quota_handoff") != record["grant"]:
                record["status"] = "revoked"
            else:
                try:
                    receipt = self.api("POST", "/api/control/handoffs", record["body"], timeout=8)
                except self.cli.PultError as exc:
                    if exc.status in (0, 502, 503, 504):
                        return
                    record.update(status="rejected", http_status=exc.status)
                else:
                    if not receipt.get("id") or receipt.get("operation_id") != record["body"]["operation_id"]:
                        return  # A lost or incomplete response retains the exact operation ID.
                    record.update(status="submitted", handoff_id=receipt["id"])
            save(path, record)
            return  # At most one asynchronous transfer per poll.

    def participant_report(self, registry):
        receipts_path = self.cfg.get('participant_receipts')
        if receipts_path:
            try:
                receipts = read(Path(receipts_path), {})
                if isinstance(receipts, dict):
                    return participants.doctor(registry, receipts=receipts)
            except (OSError, ValueError, TypeError, AttributeError):
                pass
        return participants.doctor(registry)

    def tick(self, hello=False):
        self.retry_deferred()
        if not self.active:
            self.send_quota_handoff()
        if self.active and self.active.get("final"):
            self.finish(**self.active["final"])
        limit = self.deadline_seconds() if self.active else None
        if self.active and limit is not None and time.time() - self.active["started"] > limit:
            # The local time budget is enforced even when the Pult server is unreachable.
            self.stop("Истёк предел времени заявки; состояние сохранено.")
        if self.active and not self.active.get('final'):
            try:
                self.check_budget()
            except budget.BudgetError as exc:
                self.stop_for_budget(exc)
        body = {"host": self.host, "version": VERSION, "engine": "orchestra", "busy": bool(self.active),
                "default_model": self.cfg["leader"]["model"], "default_effort": self.cfg["leader"].get("effort", ""),
                "hello": hello, "wait": 0 if self.active or hello else self.cfg["poll"]}
        if self.cfg.get('handoff_enabled') is True:
            body['handoff_protocol'] = handoff.PROTOCOL
            body["leader_owner_protocol"] = 1
        if self.page_usage and time.monotonic() >= self._usage_skip_until:
            body['usage_enabled'] = True
            observation = self.page_usage.tick(self.page_usage_request)
            if observation:
                body['global_usage'] = observation
                if observation['snapshot'].get('collecting'):
                    body['wait'] = min(body['wait'], 1)
        if self.cfg.get('participant_registry'):
            # Projection uses static discovery and any explicitly configured scoped receipts.
            if not getattr(self, '_registry_projection_at', 0) or time.time() - self._registry_projection_at > 300:
                registry = participants.Registry(self.cfg['participant_registry'])
                self._registry_projection = participants.public_projection(self.participant_report(registry))
                self._registry_projection_at = time.time()
            body['participants'] = self._registry_projection
        try:
            out = self.api("POST", "/api/runner/poll", body, timeout=self.cfg["poll"] + 30)
        except self.cli.PultError as exc:
            if exc.status == 400 and 'global_usage' in body and 'usage:' in str(exc).lower():
                runner.log(f"global_usage отклонён сервером ({exc}); повторяю опрос без usage (пауза 10 мин)")
                self._usage_skip_until = time.monotonic() + 600
                self.page_usage_request = None
                rejected = body.pop('global_usage', None)
                body.pop('usage_enabled', None)
                st = getattr(self.page_usage, 'state', None)
                if isinstance(st, dict) and isinstance(rejected, dict) and isinstance(rejected.get('sequence'), int):
                    st['acked'] = max(int(st.get('acked') or 0), rejected['sequence'])
                    st['terminal'] = False
                    if hasattr(self.page_usage, 'persist'):
                        self.page_usage.persist(st)
                body['wait'] = 0 if self.active or hello else self.cfg['poll']
                out = self.api("POST", "/api/runner/poll", body, timeout=self.cfg["poll"] + 30)
            else:
                raise
        if self.page_usage and body.get('usage_enabled') is True:
            self.page_usage.context(out.get('usage_context'), out.get('usage_ack'), out.get('usage_restore'))
            self.page_usage_request = out.get('usage_request')
        for old in out.get("mine", []):
            self.adopt(old, allow_unused_claim=old["id"] not in out.get("stop", ()))
        if self.cfg.get('handoff_enabled') is True:
            self.verify_handoff_offers(out.get('handoff_offers', []))
            self.verify_handoff_offers(out.get('handoff_source_offers', []), source=True)
        if self.active and self.active["run"]["id"] in out.get("stop", []):
            self.stop("Остановлено человеком; сохранённые материалы остались в папке запуска.")
        if out.get("run"):
            self.start(out["run"])
        if self.active:
            self.watch()
            time.sleep(1 if self.active and self.active.get("phase") == "permission" else self.cfg.get("watch", 5))
        elif out.get('handoff_offers') or out.get('handoff_source_offers'):
            time.sleep(min(5, self.cfg['poll']))

    def adopt(self, run, *, allow_unused_claim=False):
        if self.active:
            return
        deferred = read(self.root / 'deferred-reports' / f"run-{run['id']}.json", {})
        if deferred.get('status') == 'pending':
            return  # Delivery is retried separately; never misreport a missing active pointer.
        pointer = read(self.root / "active.json", {})
        folder = pointer.get("dir", "") if pointer.get("run") == run["id"] else ""
        state = read(Path(folder) / "coordinator.json") if folder else None
        if not state or state["run"]["id"] != run["id"]:
            # The server can claim a run just before a disconnected idle poll.
            # start() creates this directory before contacting Reeves.
            if (allow_unused_claim and not pointer and run.get("status") == "started"
                    and not (run.get("session") or run.get("bg") or run.get("handoff"))):
                workspace = Path(runner.folder_for(self.cfg, run)).resolve() / ".orchestra" / f"pult-{run['id']}"
                if not workspace.exists():
                    return self.start(run)
            self.report(run["id"], status="failed", reason="Не найдено сохранённое состояние координатора.")
            return
        self.active = state
        self.active["events"] = read(Path(folder) / "pending-events.json", [])
        self.active['seq'] = max([self.active.get('seq', 0)] +
                                 [e['seq'] for e in self.active['events'] if e.get('source') == 'coordinator'])
        if self.active.get('final'):
            return self.finish(**self.active['final'])
        if 'time_policy' not in self.active:
            # Older work keeps its saved grant/minutes, never today's operator default.
            self.active['time_policy'] = self.time_policy_for(
                self.active['run'], self.active.get('authorization', {}), use_operator=False)
        self.persist()
        self.active['authorization'] = self.authorization_for(run)
        if self.active['reeves_run']:
            self.allow_lifetime()
        # Commands claimed before the crash are ambiguous: never press keys twice.
        self.event("recovery", "Координатор восстановлен. Неподтверждённые команды не повторяются автоматически.")
        old = self.api("GET", f"/api/run/{run['id']}/orchestra")
        uncertain = [{"id": c["id"], "status": "failed", "result": "Координатор перезапускался во время передачи. "
                      "Результат неизвестен: проверьте экран перед повтором."} for c in old.get("controls", []) if c["status"] == "claimed"]
        if uncertain:
            self.remote(updates=uncertain)

    def handoff_material(self, transfer, *, source=False):
        mapping = self.cfg["folders"].get(transfer['project'])
        if source:
            mapping = transfer['source_workspace'] or mapping
        if not mapping or not Path(mapping).is_absolute():
            raise ValueError('Для проекта не настроена абсолютная папка на принимающем хосте.')
        folder = Path(mapping).resolve(strict=True)
        raw, _ = self.cli.request_raw(
            self.cfg['pult'], 'GET', f"/api/file/{transfer['file_id']}?dl=1", timeout=30,
        )
        if len(raw) != transfer['size'] or handoff.sha256(raw) != transfer['sha256']:
            raise ValueError('Размер или SHA-256 скачанного пакета не совпал.')
        data = handoff.read_package(raw)
        if any(data[key] != transfer[key] for key in ('project', 'revision')) or data['source_run'] != transfer['from_run']:
            raise ValueError('Скачанный пакет не совпадает с принятой заявкой.')
        handoff.verify_workspace(folder, data)
        return folder, raw

    def verify_handoff_offers(self, offers, *, source=False):
        cache_attr = '_handoff_source_checks' if source else '_handoff_checks'
        cache = getattr(self, cache_attr, {})
        latest = {}
        endpoint = 'source-ready' if source else 'ready'
        for offer in offers:
            seen = cache.get(offer['id'])
            if seen and time.monotonic() - seen < 25:
                latest[offer['id']] = seen
                continue
            proof = {k: offer[k] for k in ('sha256', 'revision')}
            proof['host'] = self.host
            try:
                self.handoff_material(offer, source=source)
                if not source and offer.get('target_profile'):
                    registry = participants.Registry(self.cfg.get('participant_registry'))
                    profile = self.handoff_target_profile(registry, offer)
                    quota = budget.read_share(self.cfg, profile['provider'])
                    budget.observe_share(None, quota, 100, offer['target_ceiling'])
                    proof['target_profile'] = offer['target_profile']
                    proof['quota_ready'] = True
                    proof['quota_ceiling'] = offer['target_ceiling']
            except (ValueError, OSError, subprocess.SubprocessError, self.cli.PultError, budget.BudgetError) as exc:
                proof['error'] = clean(str(exc))[:300] if isinstance(exc, ValueError) else (
                    'Материалы или рабочая папка получателя недоступны.')
            try:
                self.api('POST', f"/api/control/handoffs/{offer['id']}/{endpoint}", proof)
            except self.cli.PultError as exc:
                if exc.status not in (403, 404, 409):
                    raise
            latest[offer['id']] = time.monotonic()
        setattr(self, cache_attr, latest)

    def handoff_target_profile(self, registry, transfer):
        target = transfer['target_profile']
        if self.cfg.get('enforce_weekly_budget') is not True or self.cfg.get('budget_policy') != 'weekly_share_v1':
            raise ValueError('Получатель передачи по квоте должен проверять общий бюджет.')
        profile = participants.resolve_profile(registry, target, configured=self.cfg['leader'])
        effective = {key: profile.get(key) or '' for key in ('participant_id', 'provider', 'model', 'effort')}
        if effective != target or not self.supports(profile['provider']):
            raise ValueError('Закреплённый профиль получателя не поддержан на этом runner.')
        current = next((row for row in self.participant_report(registry)['participants']
                        if row['participant_id'] == effective['participant_id']), None)
        if (not current or current['availability'] != 'enabled'
                or not {'*', transfer['project']}.intersection(current['projects'])
                or any(current['components'][name]['status'] != 'verified' for name in quota_handoff.REQUIRED)):
            raise ValueError('Готовность закреплённого профиля больше не подтверждена.')
        return profile

    def start(self, run):
        folder = Path(runner.folder_for(self.cfg, run)).resolve()
        material = None
        if run.get('handoff'):
            transfer = run['handoff']
            if self.cfg.get('handoff_enabled') is not True or transfer['to_host'] != self.host:
                return self.report(run['id'], status='failed', reason='Этот runner не принимает заявку передачи.')
            try:
                folder, material = self.handoff_material(transfer)
            except (ValueError, OSError, subprocess.SubprocessError, self.cli.PultError):
                return self.report(run['id'], status='failed',
                                   reason='Перед запуском не подтверждены материалы или ревизия передачи.')
            deadline = transfer['budget']['deadline']
            if deadline is not None and deadline <= time.time():
                return self.report(run['id'], status='failed', reason='Срок исходной цепочки истёк до запуска.')
        if not folder.is_dir():
            return self.report(run["id"], status="failed", reason="Нет папки проекта на этом ПК.")
        work = folder / ".orchestra" / f"pult-{run['id']}"
        work.mkdir(parents=True, exist_ok=False)
        self.active = {"run": run, "dir": str(work), "project": str(folder), "started": time.time(),
                       "reeves_run": "", "leader": "", "agents": {}, "phase": "starting", "seq": 0,
                       "events": [], "requests": [], "consumed": [], "pending": [], "questions": [],
                       "acks": {}, "reviews": {}, "decision_sha": "", "positions": {}, "checkpoint": "",
                       "last_snapshot": 0, "checkpoint_requested": False, "pause_requested": False,
                       "authorization": self.authorization_for(run)}
        self.active['time_policy'] = self.time_policy_for(run, self.active['authorization'])
        self.persist()
        try:
            registry = participants.Registry(self.cfg.get('participant_registry'))
            transfer = run.get('handoff') or {}
            if transfer.get('target_profile'):
                if self.active['authorization'].get('unmetered_providers'):
                    raise ValueError('В передаче по квоте нельзя пропускать учёт расхода.')
                leader = self.handoff_target_profile(registry, transfer)
            elif self.claude_acceptance(run):
                leader = participants.resolve_profile(registry, run, participant='claude')
            else:
                leader = participants.resolve_profile(registry, run, configured=self.cfg['leader'])
            allowed = self.cfg.get('allowed_leader_models')
            if allowed is not None and leader['model'] not in allowed:
                raise ValueError('Модель ведущего не входит в настроенный разрешённый список.')
            leader['role'] = 'leader'
        except (ValueError, OSError) as exc:
            return self.finish('failed', 'Профиль ведущего: ' + clean(str(exc)))
        prior = ""
        if material is not None:
            (work / 'continuation.json').write_bytes(material)
        elif run.get("resume_of"):
            prior = str(folder / ".orchestra" / f"pult-{run['resume_of']}")
        brief = self.brief(run, work, prior)
        (work / "brief.md").write_text(brief, encoding="utf-8")
        try:
            self.launch(leader, "Прочитай полностью " + (work / "brief.md").as_posix() +
                        ". Найди свой ID в manifest.json. Начни согласованную задачу из этой карточки.")
        except Exception as exc:
            self.event("error", f"Запуск ведущего: {exc}")
            return self.finish("failed", clean(str(exc))[:480])
        group = self.active['reeves_run'] or self.active['leader']
        self.report(run["id"], status="working", bg=group, session=group, folder=str(folder))
        self.persist()

    def brief(self, run, work, prior=""):
        helper = Path(__file__).resolve().as_posix()
        payload = {"text": "..."}
        return (f"# Пульт {run['task']}: {run['title']}\n\n{run['message']}\n\n"
                f"Ты временный ведущий оркестра. Рабочая папка: {work.as_posix()}. "
                f"Прочитай C:/claude_sandbox/claude-setup/orchestra/COMMON.md, CLAUDE.md проекта и "
                f"карточку: python -X utf8 {Path(runner.HERE, 'pult.py').as_posix()} show {run['task']} --journal 5.\n"
                f"Работай только по этой задаче. Сводки рассуждений, реальные вызовы и сообщения доступны человеку "
                f"в разделе «Оркестр» карточки. Полные скрытые рассуждения не требуются. "
                f"Координатор берёт сообщения и вопросы без модельных запросов для опроса.\n\n"
                f"До реализации: сформулируй критерии готовности, выбери полезных участников и получи независимые "
                f"предложения. Всего максимум {self.agent_limit()} участника. Общие правила/навыки/нужная память "
                f"доступны всем; один писатель на файл; проверяющему назначай чтение, правки возвращай исполнителю. "
                f"Не меняй общие настройки, хуки, память или права доступа. Не запускай агентов иными способами; "
                f"используй worker ниже. Не включай платные API/доплаты и не меняй назначенный координатором "
                f"режим разрешений, не коммить и не пушь без поручения. {self.authorization_note()}\n\n"
                f"Свой ID и ID коллег смотри в manifest.json. Для события запиши UTF-8 JSON {json.dumps(payload)} "
                f"в файл внутри рабочей папки и вызови:\n"
                f"python -X utf8 {helper} event --workspace {work.as_posix()} --agent СВОЙ_ID "
                f"--kind proposal --file ФАЙЛ.json\n"
                f"Виды: proposal, objection, decision, ack, summary, tool, message, question, progress, review, "
                f"checkpoint, paused, done. Для decision/ack/review/done добавляй --decision ПУТЬ_К_РЕШЕНИЮ; "
                f"SHA вычислит инструмент. Не переписывай принятое решение, создай новую версию. "
                f"Для review в JSON нужен verdict accept или changes_requested. Каждый пишет свои события сам. "
                f"Перед итогом нужны собственные ACK двух участников на один актуальный SHA и независимый review accept. "
                f"Молчание, лимит, остановка и отказ не являются согласием.\n\n"
                f"Новый участник: JSON с полями provider ({'/'.join(self.cfg['workers'])}), role (research/implement/review) и text "
                f"(точное поручение, область записи, критерии). Команда:\n"
                f"python -X utf8 {helper} worker --workspace {work.as_posix()} --agent СВОЙ_ID --file ФАЙЛ.json\n"
                f"Координатор сам запускает участника и передаёт поручение после готовности, сохраняя нативные "
                f"разрешения. Не опрашивай его в цикле; закончи ход — ответ или готовность придёт сообщением. "
                f"Для сообщения коллеге запиши JSON с to и text и используй ту же команду с tell вместо worker.\n\n"
                f"Обычный вопрос Артёму: событие question, затем закончи ход. Ответ придёт сюда и в общий журнал. "
                f"По запросу паузы сохрани progress.md, затем событие paused и закончи ход. По запросу "
                f"контрольной точки сохрани progress.md, решения/ACK/открытые вопросы, отправь checkpoint. Итог — событие done "
                f"с конкретным результатом и ссылками на проверки. Не объявляй готовность по одному плану. "
                f"{self.budget_note()}\n"
                + (f"\nПередача подтверждена получателем. Перед первым действием прочитай "
                   f"{(work / 'continuation.json').as_posix()}, подтверди решение и веди работу "
                   f"в пределах назначения из пакета.\n" if run.get('handoff') else "")
                + (f"\nПродолжение: сначала прочитай {prior}/progress.md, решение и ACK. Ответ человека: {run['message']}. "
                   f"Заново явно подтверди актуальную версию и роль. Старые несохранённые действия не считаются завершёнными.\n" if prior else ""))

    def claude_acceptance(self, run):
        local = self.cfg.get('claude_acceptance') or {}
        return (bool(local.get('task')) and bool(local.get('requester'))
                and run.get('task') == local['task'] and run.get('requested_by') == local['requester']
                and run.get('model') == 'claude-sonnet-5-5' and run.get('effort') == 'low')

    def claude_quota_path(self):
        return Path(self.root).resolve() / f"claude-quota-{self.active['run']['id']}.json"

    def claude_profile(self, profile):
        a = self.active
        if (not self.claude_acceptance(a['run']) or profile['model'] != 'claude-sonnet-5-5'
                or any(agent['provider'] == 'cc' for agent in a['agents'].values())
                or a['run'].get('budget', 100) > 5
                or self.cfg.get('budget_policy') != 'weekly_share_v1'
                or not self.cfg.get('enforce_weekly_budget')
                or 'cc' in a.get('authorization', {}).get('unmetered_providers', [])):
            raise ValueError('Claude доступен только для согласованной приёмки с учётом квоты.')
        if not runner.trusted(a['project']):
            raise ValueError('Claude требует подтверждения доверия к папке самим владельцем.')
        if profile.get('extra_args'):
            raise ValueError('Для Claude используются только параметры координатора.')
        python = Path(sys.executable).resolve()
        if python.name.lower() == 'pythonw.exe':
            python = python.with_name('python.exe')
        meter = Path(__file__).with_name('pult_claude_meter.py').resolve()
        status = self.claude_quota_path()
        settings = status.with_name(status.stem + '.settings.json')
        command = f'"{python.as_posix()}" "{meter.as_posix()}" "{status.as_posix()}"'
        save(settings, {'statusLine': {'type': 'command', 'command': command},
                        'disabledMcpjsonServers': runner.unanswered_mcp(a['project'])})
        return dict(profile, extra_args=['--settings=' + settings.as_posix()])

    def supports(self, provider):
        return (provider == 'antigravity' or not hasattr(self.transport, 'supports')
                or self.transport.supports(provider))

    def launch_acp(self, ident, profile):
        if profile.get('extra_args'):
            raise ValueError('Для Antigravity используются настройки координатора через ACP.')
        command = participants.cli_command('antigravity')
        if not command:
            raise ValueError('Antigravity ACP: не найден установленный CLI agy.')
        env = child_environment(runner.child_env(), executables=[command, sys.executable])
        env = {key: value for key, value in env.items()
               if not key.upper().startswith(('CLAUDE_', 'CODEX_', 'PULT_'))
               and key.upper() not in ('CLAUDECODE', 'ANTIGRAVITY_CONVERSATION_ID')}
        env['PULT_CONFIG'] = str(Path(runner.LOCAL) / 'config-antigravity.json')
        limit = self.deadline_seconds()
        timeout = None if limit is None else self.active['started'] + limit - time.time()
        if timeout is not None and timeout <= 0:
            raise ValueError('Antigravity ACP: истёк предел времени заявки.')
        self.acp_sessions[ident] = AcpSession(command, self.active['project'], env,
                                              model=profile['model'], effort=profile.get('effort'),
                                              review=profile['role'] == 'review', timeout=timeout)

    def launch(self, profile, task):
        if not self.supports(profile['provider']):
            raise ValueError('Нет проверенного адаптера доставки для ' + profile['provider'])
        a = self.active
        profile = self.authorized_profile(profile)
        if profile['provider'] == 'cc':
            profile = self.claude_profile(profile)
            self.check_budget(['cc', 'codex'], force=True)
        else:
            self.check_budget([profile['provider']])
        acp = profile['provider'] == 'antigravity'
        active_acp = sum(item.get('transport') == 'acp' and not item.get('ended')
                         for item in a['agents'].values())
        alive = []
        if a['reeves_run'] or not acp:
            alive = [x for x in self.transport.agents() if not x.get('ended_at')]
            if not acp and any(x['id'] not in a['agents'] for x in alive):
                raise ValueError('В Reeves уже работают посторонние агенты.')
        if active_acp + len(alive) >= self.agent_limit():
            raise ValueError("Достигнут общий предел участников.")
        if acp:
            ident = str(uuid.uuid4())
        else:
            self.allow_agent_limit()
            if not a['reeves_run']:
                self.allow_lifetime()
            result = self.transport.spawn(profile, a["project"], f"{a['run']['task']}-{a['run']['id']}", a["reeves_run"] or None)
            if a["reeves_run"] and result["run"]["id"] != a["reeves_run"]:
                raise RuntimeError("Reeves returned a different run; no commands were sent")
            a["reeves_run"] = result["run"]["id"]
            ident = result["agents"][0]["id"]
        a["agents"][ident] = {"id": ident, "provider": profile["provider"], "model": profile["model"],
                               "participant_id": profile.get('participant_id'), "profile_sources": profile.get('profile_sources', {}),
                               "effort": profile.get("effort", ""), "role": profile["role"], "task": task[:12000],
                               "summary": "", "status": "starting", "terminal": "", "screen_sha": "",
                               "submitted": False, "born": time.time(), "ended": False}
        if acp:
            a['agents'][ident].update(transport='acp', acp_review=profile['role'] == 'review')
        if profile["role"] == "leader":
            a["leader"] = ident
        self.persist()
        self.manifest()
        if acp:
            try:
                self.launch_acp(ident, profile)
            except (ValueError, OSError, RuntimeError) as exc:
                a['agents'][ident].update(ended=True, status='failed', delivery_error=clean(str(exc)))
                self.persist()
                raise
        self.event("agent", f"Начат запуск {profile['provider']} · {profile['model']} · {profile.get('effort', '')} · {profile['role']}", ident)
        return ident

    def authorization_note(self):
        grant = self.active.get('authorization', {})
        if not grant:
            return ''
        return (f"Явное поручение: {grant['authorization']}; источник: {grant['source']}. "
                'Разрешённую обратимую работу и обычные решения интерфейса выполняй самостоятельно. '
                'Не спрашивай повторно уже предоставленное разрешение. Реальная внешняя зависимость '
                '(личный вход, исчерпанная подписка, недоступные данные или отказ защиты) требует '
                'конкретного события question с доказательствами. Хуки, защиту секретов и sandbox '
                'не отключай; не обходи отказ защиты. Покупки, платные API и доплаты запрещены.')

    def allow_agent_limit(self):
        a = self.active
        required = self.agent_limit()
        if required <= self.cfg['max_agents']:
            return
        current = self.transport.call('config', '--json')['max_agents']
        if current >= required:
            return
        if any(x['id'] not in a['agents'] and not x.get('ended_at') for x in self.transport.agents()):
            raise RuntimeError('Нельзя повышать предел при посторонних активных агентах.')
        a['agent_limit_lease'] = {'before': current, 'set': required}
        self.persist()
        self.transport.call('config', 'max_agents', required, data=False)
        if self.transport.call('config', '--json')['max_agents'] != required:
            raise RuntimeError('Не удалось согласовать число участников Reeves.')

    def restore_agent_limit(self):
        lease = self.active.get('agent_limit_lease')
        if not lease:
            return
        current = self.transport.call('config', '--json')['max_agents']
        if current == lease['set']:
            if any(not x.get('ended_at') for x in self.transport.agents()):
                return
            self.transport.call('config', 'max_agents', lease['before'], data=False)
        self.active.pop('agent_limit_lease', None)
        self.persist()

    def allow_lifetime(self):
        """Lease the global reaper ceiling only while owning an exclusive group."""
        a = self.active
        current = self.transport.call('config', '--json')['max_lifetime_ms']
        limit = self.deadline_seconds()
        if limit is None:
            born = min([a['started']] + [x['born'] for x in a['agents'].values()])
            # Reeves measures the age of each process, so lease against its original
            # birth time, not merely the time since the latest coordinator restart.
            required = (int(max(0, time.time() - born) / 600) + 3) * 600000
        else:
            required = int(limit * 1000) + 120000
        if current and current < required:
            if any(x['id'] not in a['agents'] and not x.get('ended_at') for x in self.transport.agents()):
                raise RuntimeError('Предел Reeves нельзя менять при посторонних активных агентах.')
            lease = a.setdefault('lifetime', {'before': current, 'set': current})
            if current != lease['set']:
                raise RuntimeError('Предел Reeves изменён другим процессом; требуется согласование.')
            lease['set'] = required
            self.persist()  # Recover the lease even if config succeeds before a crash.
            self.transport.call('config', 'max_lifetime_ms', required, data=False)
            if self.transport.call('config', '--json')['max_lifetime_ms'] != required:
                raise RuntimeError('Не удалось согласовать предел Reeves со временем заявки.')
        a['lifetime_checked_at'] = time.time()

    def restore_lifetime(self):
        a = self.active
        lease = a.get('lifetime')
        if not lease:
            return
        current = self.transport.call('config', '--json')['max_lifetime_ms']
        if current == lease['set']:
            if any(not x.get('ended_at') for x in self.transport.agents()):
                self.event('error', 'Предел Reeves не восстановлен: появились посторонние активные агенты. Их настройки и процессы сохранены.')
                return
            self.transport.call('config', 'max_lifetime_ms', lease['before'], data=False)
        # A setting changed by someone else is deliberately preserved.
        a.pop('lifetime', None)
        self.persist()

    def check_budget(self, providers=None, *, force=False, claude_native=False):
        if not self.cfg.get('enforce_weekly_budget'):
            return  # Draft policy is enabled only after an explicit policy decision.
        a = self.active
        unmetered = set(a.get('authorization', {}).get('unmetered_providers', []))
        if self.cfg.get('budget_policy') == 'weekly_share_v1':
            if a['run'].get('budget') is None:
                raise budget.BudgetError('У старой заявки не сохранён бюджет; создайте новую с выбранными пределами.')
            previous = a.get('budget_share')
            known = {x['provider'] for x in (previous or {}).get('windows',{}).values()}
            if not previous and any(x['provider'] not in unmetered for x in a['agents'].values()):
                raise budget.BudgetError('Нет исходного замера общего бюджета; нужна новая заявка, расход не сброшен.')
            required = known | set(providers if providers is not None else (x['provider'] for x in a['agents'].values()))
            required = known | (required - unmetered)  # Never remove an existing meter or baseline.
            if not required:
                return  # Explicit subscription exception; absence of a reading is not zero spend.
            if not force and previous and required == known and time.time()-previous['checked_at'] < 60:
                return
            samples = {}
            for provider in sorted(required):
                cfg = self.cfg
                if provider == 'cc':
                    cfg = dict(cfg, claude_quota_file=self.claude_quota_path(),
                               claude_require_native=claude_native)
                samples.update(budget.read_share(cfg, provider))
            try:
                if 'cc' in required:
                    anchors = self.cfg['claude_acceptance']['budget_baseline']
                    for row in samples.values():
                        if row['provider'] == 'cc':
                            minutes = row['window_minutes']
                            base = anchors[str(int(minutes))]
                            if row['reset'] != base['reset'] or row['used'] < base['percent']:
                                raise budget.BudgetError('Окно исходного замера Claude Pro изменилось.', code='source_changed')
                            if row['used'] - base['percent'] >= (25 if minutes == 300 else 5):
                                raise budget.BudgetError('Достигнут бюджет приёмки Claude Pro.', code='source_ceiling')
                ceiling = min(a['run']['ceiling'], 86) if 'cc' in required else a['run']['ceiling']
                a['budget_share'] = budget.observe_share(previous, samples, a['run']['budget'], ceiling)
            except budget.BudgetError as exc:
                # Preserve the failing boundary as well as the last accepted
                # baseline. A later successful read cannot reconstruct a
                # transient source correction, and must not erase this evidence.
                a['budget_failed_observation'] = {'at': time.time(), 'error': clean(str(exc)),
                                                   'samples': samples}
                if getattr(exc,'observation',None):a['budget_share'] = exc.observation
                self.persist()
                raise
            self.persist()
            return
        accounts = a.setdefault('budgets', {})
        if a['run'].get('budget') is None:
            raise budget.BudgetError('У старой заявки не сохранён бюджет; создайте новую с выбранными пределами.')
        for provider in providers if providers is not None else list(accounts):
            if provider in unmetered:
                continue
            previous = accounts.get(provider)
            if previous and time.time()-previous['checked_at'] < 60:
                continue
            try:
                sample = budget.read_week(self.cfg, provider)
                accounts[provider] = budget.observe(previous, sample, a['run']['budget'], a['run']['ceiling'])
            except budget.BudgetError as exc:
                raise budget.BudgetError(provider+': '+str(exc)) from None
        self.persist()

    def budget_note(self):
        a = self.active
        grant = a.get('authorization', {})
        policy = a.get('time_policy') or self.time_policy_for(a['run'], grant, use_operator=False)
        unlimited = self.deadline_seconds() is None
        time_note = 'без фиксированного срока' if unlimited else f"{policy['minutes']} мин"
        exception = (' Без фиксированного срока по поручению ' + policy['authorization'] + '.'
                     if unlimited else '')
        if grant.get('unmetered_providers'):
            exception += (' Для ' + ', '.join(grant['unmetered_providers']) +
                          ' отдельно разрешена подписка без автоматического замера; расход неизвестен. '
                          'Платные API, доплаты и покупки запрещены.')
        if not self.cfg.get('enforce_weekly_budget'):
            return (f"Время: {time_note}. Заданный бюджет: {a['run'].get('budget')}% недели. "
                    'Процент сохранён в заявке; способ контроля разных окон подписок ещё согласуется. '
                    'Автоматическая остановка по проценту пока не действует.' + exception)
        if self.cfg.get('budget_policy') == 'weekly_share_v1':
            state = a.get('budget_share') or {}
            cap = a['run'].get('budget')
            if cap is None:return f"Бюджет старой заявки не сохранён; время {time_note}. Контроль не может начать новый замер задним числом." + exception
            amount = f"{state['spent']:g} из {cap:g}% условной недели" if state else 'измерение ещё отсутствует'
            parts = [f"Общий бюджет: {amount}; время {time_note}."]
            for sample in state.get('windows',{}).values():
                if sample.get('native_budget') is not None:
                    parts.append(f"{sample['provider']} · {sample['label']}: окно {sample['window_minutes']/1440:g} дн.; "
                                 f"расход {sample['native_spent']:.4g} п.п., эквивалент {sample['weekly_spent']:.4g}% недели.")
            parts.append('Общий фонд суммирует аккаунты; вложенные окна одного ресурса не дублируются. '
                         'Месяц Kimi вычисляется по календарному месяцу перед датой сброса. '
                         'Короткие окна ограничивают доступность отдельно. Проверка раз в минуту; '
                         'учитывается наблюдаемый прирост всего аккаунта, включая другие чаты, а не денежная стоимость задачи.')
            return ' '.join(parts) + exception
        parts = [f"Пределы: время {time_note}; {a['run'].get('budget')}% недели каждого аккаунта отдельно."]
        for provider, account in a.get('budgets', {}).items():
            for window in account['windows'].values():
                parts.append(f"{provider}: расход с начала {window['spent']:g}% недели, всего {window['used']:g}%. "
                             f"Проверено {time.strftime('%H:%M:%S', time.localtime(account['checked_at']))}.")
        parts.append('Проверка раз в минуту без модельных запросов; учитывается параллельный расход аккаунта.')
        return ' '.join(parts) + exception

    def manifest(self):
        a = self.active
        save(Path(a["dir"]) / "manifest.json", {"pult_run": a["run"]["id"], "task": a["run"]["task"],
             "project": a["project"], "reeves_run": a["reeves_run"], "leader": a["leader"],
             "agents": {k: {x: v.get(x) for x in ("id", "provider", "model", "role")} for k, v in a["agents"].items()}})

    def leader_candidates(self):
        bindings = self.cfg.get('leader_actor_ids', {})
        mapped = {
            ident: bindings.get(item.get('participant_id') or item['provider'])
            for ident, item in self.active['agents'].items() if not item.get('ended') and not item.get('acp_review')
        }
        return {ident: actor for ident, actor in mapped.items()
                if isinstance(actor, str) and actor and list(mapped.values()).count(actor) == 1}

    def apply_leader_change(self, change):
        a = self.active
        ident = change['id']
        if a.get('applied_leader_change') == ident:
            self.manifest()
            return self.remote(leader_report={'id': ident, 'status': 'applied'})
        old, new = change['from_agent'], change['to_agent']
        managed = change.get("owner_managed")
        member = a["agents"].get(new) or {}
        eligible = (member.get("submitted") and not member.get("ended") if managed
                    else self.leader_candidates().get(new) == change["to_executor"])
        if a["leader"] != old or a["decision_sha"] != change["decision_sha"] or not eligible or member.get('acp_review'):
            return self.remote(leader_report={'id': ident, 'status': 'cancelled'})
        try:
            if managed:
                raw = handoff.canonical(change["package"]).encode("utf-8")
                if handoff.sha256(raw) != change["sha256"] or len(raw) != change["size"]:
                    raise ValueError("Leader package digest changed")
                handoff.verify_workspace(self.cfg["folders"][change["project"]], handoff.read_package(raw))
            else:
                _, raw = self.handoff_material(change)
        except (KeyError, ValueError, OSError, subprocess.SubprocessError, self.cli.PultError):
            return self.remote(leader_report={'id': ident, 'status': 'cancelled'})
        material = Path(a['dir']) / f'leader-continuation-{ident}.json'
        material.write_bytes(raw)
        a['agents'][old]['role'] = a['agents'][old].get('previous_role', 'research')
        a['agents'][new]['previous_role'] = a['agents'][new]['role']
        a['agents'][new]['role'] = 'leader'
        a['leader'] = new
        a['applied_leader_change'] = ident
        self.queue(old, 'Передача роли подтверждена. Новых участников и действий от лица ведущего больше не назначай.')
        self.queue(new, 'Ты принял роль временного ведущего. Прочитай материалы ' + material.as_posix() +
                   '. Существующая область записи каждого участника продолжает действовать.')
        self.persist()
        self.manifest()
        self.event('leader', f'Смена ведущего #{ident}: {old} → {new}', new)
        return self.remote(leader_report={'id': ident, 'status': 'applied'})

    def owner_leader_change(self, change):
        a = self.active
        ident = change["id"]
        if change["status"] == "accepted":
            return self.apply_leader_change(change)
        old, new = change["from_agent"], change["to_agent"]
        if (a["leader"] != old or a["decision_sha"] != change["decision_sha"]
                or a["agents"].get(new, {}).get('acp_review')
                or not all(x in a["agents"] and not a["agents"][x].get("ended") for x in (old, new))):
            return self.remote(leader_report={"id": ident, "status": "cancelled"})
        state = a.get("owner_leader")
        if not state or state["change"]["id"] != ident:
            state = a["owner_leader"] = {"change": change, "stage": ""}
        state["change"] = change
        stage = change["status"]
        work = Path(a["dir"])
        marker = "LEADER-CHECKPOINT " + change["operation_id"]
        if stage == "preparing":
            if not state.get("checkpoint"):
                if state["stage"] != stage:
                    self.queue(old, f"Owner requests lead transfer. Save current progress and emit a checkpoint "
                               f"with text starting '{marker}' followed by a newline and progress. "
                               "Pass --decision with the current unchanged decision file. Keep current role until confirmed.")
                    state["stage"] = stage
                    self.persist()
                return
            if "package" not in state:
                try:
                    state["package"] = self.owner_leader_package(change, state["checkpoint"])
                except (KeyError, OSError, ValueError, subprocess.SubprocessError):
                    return self.remote(leader_report={"id": ident, "status": "cancelled"})
                self.persist()
            return self.api("POST", f"/api/control/leader-changes/{ident}/material", {"package": state["package"]})
        if stage == "waiting_accept":
            if state.get("ack") == change["sha256"]:
                return self.api("POST", f"/api/control/leader-changes/{ident}", {"sha256": state["ack"]})
            if state["stage"] != stage:
                raw = handoff.canonical(change["package"]).encode("utf-8")
                if handoff.sha256(raw) != change["sha256"]:
                    return self.remote(leader_report={"id": ident, "status": "cancelled"})
                name = f"leader-continuation-{ident}"
                (work / (name + ".json")).write_bytes(raw)
                (work / (name + "-decision.md")).write_bytes(change["package"]["decision"]["text"].encode("utf-8"))
                self.queue(new, f"Owner selected you as temporary lead. Read {name}.json, verify its SHA256, "
                           f"then emit your own ack event with exact text 'LEADER-ACK {ident} {change['sha256']}' "
                           f"and --decision {name}-decision.md. Keep your current role until confirmed.")
                state["stage"] = stage
                self.persist()

    def owner_leader_package(self, change, checkpoint):
        a = self.active
        folder = self.cfg["folders"][change["project"]]
        revision = subprocess.check_output(["git", "-C", folder, "rev-parse", "--verify", "HEAD"],
                                           timeout=20, stderr=subprocess.DEVNULL).decode("ascii").strip()
        work = Path(a["dir"]).resolve()
        decision = inside(str(work / checkpoint["path"]), work).read_bytes()
        if handoff.sha256(decision) != change["decision_sha"]:
            raise ValueError("Decision changed")
        package = {"schema_version": 1, "source_run": a["run"]["id"], "project": change["project"],
                   "revision": revision, "assignment": "Continue the existing run as temporary lead.",
                   "original_request": a["run"]["message"], "clarifications": [], "excluded": [],
                   "progress": checkpoint["progress"],
                   "decision": {"version": "current", "sha256": change["decision_sha"], "text": decision.decode("utf-8")},
                   "objections": [], "acks": [f"{agent}: {digest}" for agent, digest in a["acks"].items()],
                   "checks": [f"{agent}: {result['verdict']} {result['sha']}" for agent, result in a["reviews"].items()],
                   "paths": [], "open_questions": [q["text"] for q in a["questions"]],
                   "next_action": "Continue within the current members' responsibilities and original budget."}
        handoff.read_package(handoff.canonical(package).encode("utf-8"))
        handoff.verify_workspace(folder, package)
        return package

    def queue(self, agent, text, source="coordinator"):
        if agent in self.active["agents"]:
            self.active["pending"].append({"id": uuid.uuid4().hex, "agent": agent,
                                          "text": clean(text)[:12000], "source": source})

    def review_package(self):
        a = self.active
        if not a.get('decision_path') or not a['decision_sha']:
            return None
        work = Path(a['dir'])
        try:
            path = inside(work / a['decision_path'], work)
            if path.stat().st_size <= 100000 and hashlib.sha256(path.read_bytes()).hexdigest() == a['decision_sha']:
                return {'path': a['decision_path'], 'sha': a['decision_sha']}
        except (OSError, ValueError):
            pass
        return None

    def send_agent(self, agent, text):
        ident = agent['id']
        if agent.get('transport') != 'acp':
            return self.transport.send(ident, text, provider=agent['provider'])
        if not agent['submitted']:
            text += f'\n\nТвой ID в manifest.json: {ident}.'
        if agent.get('acp_review'):
            package = self.review_package()
            agent['acp_review_package'] = package
            text += ('\n\nТы в режиме plan. Исходники и файлы событий не редактируй. '
                     'Координатор записывает собственный ACK и review из твоего JSON-ответа.')
            if package:
                path = (Path(self.active['dir']) / package['path']).as_posix()
                text += (f' Прочитай точный пакет решения {path} с SHA-256 {package["sha"]}. '
                         'Если пакет прочитан и проверен, верни одним JSON-объектом без разметки '
                         'поля decision_sha (SHA-256 этого пакета), ack (true), verdict '
                         '(accept или changes_requested), text (вывод и доказательства). '
                         'Если пакет недоступен, опиши причину обычным текстом.')
            else:
                text += ' Подтверждённого пакета решения пока нет. Ответь обычным текстом без ACK и verdict.'
        self.acp_sessions[ident].submit(text)
        agent['acp_phase'] = 'working'

    def record_acp_review(self, agent, text):
        package = agent.pop('acp_review_package', None)
        if not package or package != self.review_package():
            return False
        block = re.search(r'^```json[ \t]*\r?\n(.*?)\r?\n```\s*\Z', text, re.M | re.S)
        try:
            proof = json.loads(block[1] if block else text)
        except ValueError:
            return False
        if (not isinstance(proof, dict) or proof.get('decision_sha') != package['sha']
                or proof.get('ack') is not True or proof.get('verdict') not in ('accept', 'changes_requested')
                or not isinstance(proof.get('text'), str) or not proof['text'].strip()):
            return False
        work = Path(self.active['dir'])
        record = {'text': clean(proof['text'])[:12000], 'decision_sha': package['sha'],
                  'verdict': proof['verdict'], 'to': ''}
        append_agent_event(work, agent['id'], dict(record, kind='ack', verdict=''))
        append_agent_event(work, agent['id'], dict(record, kind='review'))
        self.collect()
        return True

    def observe_acp(self, agent):
        ident = agent['id']
        session = self.acp_sessions.get(ident)
        phase, output, detail, notices = (session.observe() if session else (
            'failed', '', 'Antigravity ACP: сеанс утрачен при перезапуске координатора.', []))
        state = '\n'.join(part for part in (clean(output), detail) if part)[-16000:]
        if state != agent['terminal']:
            agent['terminal'] = state
            if state:
                self.event('terminal', state, ident)
        for kind, text in notices:
            if kind == 'turn':
                self.event('message', 'Antigravity ACP: stopReason=' + text, ident)
                recorded = (text == 'end_turn' and agent.get('acp_review')
                            and self.record_acp_review(agent, output))
                if text == 'end_turn' and not recorded and output.strip() and agent['role'] != 'leader':
                    self.queue(self.active['leader'], f'Ответ {ident}:\n' + output, ident)
            elif kind != 'error' or phase != 'failed':
                self.event(kind, text, ident)
        agent['acp_phase'] = phase
        return phase, detail

    def watch_acp(self, agent):
        phase, detail = self.observe_acp(agent)
        ident = agent['id']
        if phase in ('failed', 'stopped'):
            if not agent['ended']:
                error = detail or 'Antigravity ACP: сеанс завершился до окончания заявки.'
                agent.update(ended=True, status='failed', delivery_error=error)
                self.event('error', error, ident)
                self.active['pending'] = [row for row in self.active['pending'] if row['agent'] != ident]
                if ident != self.active['leader']:
                    self.queue(self.active['leader'], f'Участник {ident}: {error}', ident)
            return
        if phase == 'ready' and not agent['submitted']:
            if self.deliver(agent, agent['task'], agent.setdefault('initial_delivery', {})):
                agent['submitted'] = True
                phase = 'working'
                self.event('task', 'Поручение передано клиенту Antigravity ACP.', ident)
            elif agent.get('delivery_error'):
                phase = 'attention'
        if agent['status'] not in ('asked', 'paused', 'checkpoint', 'done', 'review_required'):
            agent['status'] = phase

    def deliver(self, agent, text, delivery):
        """Persist each dispatch independently; only a proven pre-paste refusal may retry."""
        status = delivery.get('status')
        if status == 'delivered':
            return True
        if status == 'sending':
            delivery.update(status='blocked', error='interrupted_send')
            agent.update(status='attention', delivery_error='Результат прерванной отправки неизвестен; автоматического повтора нет.')
            self.persist()
        if delivery.get('status') == 'blocked' or delivery.get('retry_at', 0) > time.time():
            return False
        if agent['provider'] == 'cc':
            try:
                self.check_budget(force=True, claude_native=agent['submitted'])
            except budget.BudgetError as exc:
                delivery.update(status='blocked', error='claude_quota_unverified')
                agent.update(status='attention', delivery_error=clean(str(exc)))
                self.event('error', agent['delivery_error'], agent['id'])
                self.persist()
                return False
        previous_error = delivery.get('error')
        delivery.update(status='sending', attempted_at=time.time(), attempts=delivery.get('attempts', 0) + 1)
        self.persist()  # A crash from this point must not replay a possibly pasted instruction.
        try:
            self.send_agent(agent, text)
        except (RuntimeError, subprocess.SubprocessError, OSError, ValueError) as exc:
            safe = (isinstance(exc, SendError) and exc.safe_retry
                    and (agent['provider'] != 'cc' or delivery['attempts'] < 3))
            reason = exc.reason if isinstance(exc, SendError) else 'unconfirmed'
            delivery.update(status='retry' if safe else 'blocked', error=reason,
                            retry_at=time.time() + 30 if safe else 0)
            if safe and reason in ('busy', 'recent_busy', 'pane_changed'):
                # Normal native work is a delivery wait, not a permission question.
                agent.pop('delivery_error', None)
                agent['status'] = 'working'
                self.persist()
                return False
            agent.update(status='attention', delivery_error='Доставка: ' + reason +
                         ('; отказ до вставки, повтор не ранее 30 секунд.' if safe else
                          '; результат неизвестен, автоматического повтора нет.'))
            self.persist()
            if reason != previous_error:
                self.event('error', agent['delivery_error'], agent['id'])
            return False
        delivery.update(status='delivered', delivered_at=time.time())
        delivery.pop('error', None)
        delivery.pop('retry_at', None)
        agent.pop('delivery_error', None)
        agent.update(terminal='', status='working')
        self.persist()  # Commit success before the next recipient can fail.
        return True

    def collect(self):
        a = self.active
        for ident in a["agents"]:
            path = Path(a["dir"]) / "events" / (ident + ".jsonl")
            if not path.is_file():
                continue
            raw = path.read_bytes()
            offset = a["positions"].get(ident, 0)
            end = raw.rfind(b"\n") + 1
            for line in raw[offset:end].splitlines():
                try:
                    e = json.loads(line)
                    self.accept_event(ident, e)
                except (ValueError, KeyError) as exc:
                    self.event("error", f"Не принято событие {ident}: {exc}")
            a["positions"][ident] = end

    def accept_event(self, ident, e):
        a = self.active
        kind, text = e["kind"], clean(e["text"])[:16000]
        self.event(kind, text, ident)
        peer = a["agents"][ident]
        if kind in ("summary", "progress", "proposal", "review"):
            peer["summary"] = text[:4000]
        if kind in ('progress', 'checkpoint', 'decision', 'review', 'tool'):
            a['last_progress_at'] = time.time()
        sha = e.get("decision_sha", "")
        state = a.get("owner_leader")
        if state and sha == state["change"]["decision_sha"]:
            change = state["change"]
            marker = "LEADER-CHECKPOINT " + change["operation_id"] + "\n"
            if (kind == "checkpoint" and ident == change["from_agent"] and state["stage"] == "preparing"
                    and text.startswith(marker) and text[len(marker):].strip() and e.get("decision_path")):
                state["checkpoint"] = {"path": e["decision_path"], "progress": text[len(marker):]}
            if (kind == "ack" and ident == change["to_agent"] and state["stage"] == "waiting_accept"
                    and text == f"LEADER-ACK {change['id']} {change['sha256']}"):
                state["ack"] = change["sha256"]
        if kind == "decision" and ident == a["leader"]:
            a["decision_sha"] = sha
            a["decision_path"] = e.get("decision_path")
        elif kind == "ack" and sha:
            a["acks"][ident] = sha
        elif kind == "review":
            a["reviews"][ident] = {"sha": sha, "verdict": e.get("verdict", "")}
            if ident != a["leader"]:
                if a["agents"][a["leader"]]["provider"] in ("codex", "cc"):
                    # The exact Unicode review is already in this append-only file.
                    # Send a small ASCII reference through the Windows composer.
                    notice = f"Read review event {e['seq']} in events/{ident}.jsonl in this run folder."
                else:
                    notice = f"Проверка {ident}: {e.get('verdict', '')}\n{text}"
                self.queue(a["leader"], notice, ident)
        elif kind == "question":
            qid = ident + ":" + str(e["seq"])
            a["questions"].append({"id": qid, "agent": ident, "text": text[:2000]})
            peer["status"] = "asked"
        elif kind == "message":
            self.queue(e.get("to", ""), f"Сообщение {ident}:\n{text}", ident)
        elif kind in ("paused", "checkpoint"):
            peer["status"] = kind
            if kind == "checkpoint":
                a["checkpoint"] = text[:2000]
        elif kind == "done":
            peer["status"] = "done"
            if ident == a["leader"]:
                accepted = [k for k, value in a["acks"].items() if value == sha and sha]
                reviewed = any(k != ident and v == {"sha": sha, "verdict": "accept"} for k, v in a["reviews"].items())
                if sha == a["decision_sha"] and ident in accepted and len(accepted) >= 2 and reviewed and not a["questions"]:
                    a["completed"] = text
                else:
                    self.queue(ident, "Итог пока не принят: нужны актуальная decision, два собственных ACK на один SHA, "
                               "независимый review accept и ответы на открытые вопросы.")
                    peer["status"] = "review_required"
            else:
                self.queue(a["leader"], f"Участник {ident} закончил свою часть:\n{text}", ident)

    def requests(self):
        a = self.active
        for path in sorted((Path(a["dir"]) / "requests").glob("*.json")):
            if path.stem in a["consumed"]:
                continue
            req = read(path)
            source = req.get("agent", "")
            try:
                if source not in a["agents"]:
                    raise ValueError("unknown sender")
                if req["kind"] == "worker":
                    if source != a["leader"]:
                        raise ValueError("only the current leader assigns workers")
                    spec = req["body"]
                    if self.claude_acceptance(a['run']) and (spec['provider'] != 'codex' or len(a['agents']) != 1):
                        raise ValueError('Для приёмки Claude выделен один проверяющий Codex.')
                    profile = participants.resolve_profile(
                        participants.Registry(self.cfg.get('participant_registry')), spec,
                        configured=self.cfg['workers'][spec['provider']])
                    role = spec.get("role", "research")
                    if role not in ("research", "implement", "review"):
                        raise ValueError("invalid worker role")
                    profile["role"] = role
                    brief_path = (Path(a["dir"]) / "brief.md").as_posix()
                    text = (f"Ты участник оркестра Пульта {a['run']['task']}, роль {role}. "
                            f"Прочитай полностью {brief_path} для общего поручения, правил и протокола событий; "
                            "инструкции ведущему относятся к ведущему. Твой ID и ведущий — в manifest.json. "
                            "Не создавай новых участников и не выдавай чужое согласие за своё. "
                            + ("Только чтение, собственные записи событий и локальные проверки без изменения исходников. "
                               if role == "review" else "Один писатель на файл; соблюдай назначенную область. ") +
                            "Твоё отдельное поручение:\n" + spec["text"])
                    if self.claude_acceptance(a['run']):
                        assignment = Path(a['dir']) / 'worker-brief.md'
                        assignment.write_text(text, encoding='utf-8')
                        text = f"Read the review assignment in {assignment.as_posix()}."
                    ident = self.launch(profile, text)
                    if a['agents'][source]['provider'] != 'cc':
                        self.queue(source, f"Создан участник {ident} ({spec['provider']}, {role}). "
                                   "Задание будет передано после готовности; не опрашивай его циклом.")
                elif req["kind"] == "tell":
                    target = req["body"]["to"]
                    if target not in a["agents"]:
                        raise ValueError("recipient is not in this run")
                    self.event("message", req["body"]["text"], source)
                    self.queue(target, f"Сообщение {source}:\n{req['body']['text']}", source)
                else:
                    raise ValueError("unknown request")
            except (KeyError, ValueError, RuntimeError, OSError) as exc:
                self.event("error", f"Запрос {path.stem}: {exc}", source)
                self.queue(source, f"Запрос {path.stem} отклонён: {exc}. Нужна другая конкретная подзадача/состав.")
            a["consumed"].append(path.stem)

    def controls(self, controls):
        a = self.active
        for c in controls:
            if c['kind'] == 'usage_refresh':
                # Account reads do not need an agent, terminal input or a model turn.
                self.remote(updates=[{'id': c['id'], 'status': 'claimed'}])
                try:
                    message = self.update_usage(manual=True)
                    self.event('control', 'usage_refresh: '+message)
                    self.persist()
                    self.remote(updates=[{'id': c['id'], 'status': 'delivered', 'result': message}])
                except Exception:
                    self.remote(updates=[{'id': c['id'], 'status': 'failed',
                                         'result': 'Не удалось начать чтение лимитов.'}])
                continue
            ident = c["agent"] or a["leader"]
            agent = a["agents"].get(ident)
            if not agent or agent.get("ended"):
                self.remote(updates=[{"id": c["id"], "status": "failed", "result": "Участник завершён или не входит в группу."}])
                continue
            kind = c["kind"]
            if kind == "message" and input_state(agent) != "ready":
                continue
            claim = self.remote(updates=[{"id": c["id"], "status": "claimed"}])
            if kind == "key" and c["id"] not in claim.get("key_claims", ()):
                continue
            try:
                if kind == "key":
                    if agent.get('transport') == 'acp':
                        raise ValueError('У Antigravity ACP нет терминала для клавиш.')
                    self.transport.native_key(a["reeves_run"], ident, c["key"], c["screen_sha"])
                elif kind == "interrupt":
                    if agent.get('transport') == 'acp':
                        self.acp_sessions[ident].interrupt()
                    else:
                        self.transport.call("interrupt", ident, data=False)
                elif kind == "message":
                    if agent['provider'] == 'cc':
                        self.check_budget(force=True, claude_native=True)
                    self.send_agent(agent, "Уточнение / ответ Артёма:\n" + c["text"])
                    agent.update(terminal="", status="working")
                    # Inform every participant; the shared journal preserves the original instruction.
                    for other in a["agents"]:
                        if other != ident:
                            self.queue(other, "Уточнение Артёма для всей задачи:\n" + c["text"], "human")
                    a["questions"] = [q for q in a["questions"] if q["agent"] != ident]
                elif kind in ("pause", "resume", "checkpoint"):
                    text = {"pause": "Сохрани progress.md, решения и проверки; отправь paused и закончи ход. "
                                     "Пауза будет подтверждена после ответов всех участников.",
                            "resume": "Пауза снята Артёмом. Прочитай сохранённое состояние и продолжи свою часть.",
                            "checkpoint": "Сохрани progress.md, решения, ACK, проверки и открытые вопросы; отправь checkpoint."}[kind]
                    for other in a["agents"]:
                        if not a["agents"][other].get("ended"):
                            self.queue(other, text, "human")
                    if kind in ("pause", "resume"):
                        a["pause_requested"] = kind == "pause"
                self.event("control", f"{kind}: {c['text']}", ident)
                self.remote(updates=[{"id": c["id"], "status": "delivered", "result": "Передано"}])
            except Exception as exc:
                self.remote(updates=[{"id": c["id"], "status": "failed", "result": clean(str(exc))[:1000]}])

    def watch(self):
        a = self.active
        if a.get("final"):
            return self.finish(**a["final"])
        if a['reeves_run'] and time.time() - a.get('lifetime_checked_at', 0) >= 60:
            self.allow_lifetime()
        try:
            self.check_budget()
        except budget.BudgetError as exc:
            return self.stop_for_budget(exc)
        # Native permission input should not wait behind terminal scans and worker work.
        # The following scan publishes the screen produced by this key in the same turn.
        if a.get("phase") == "permission":
            self.controls(self.remote().get("controls", []))
        listing = {x["id"]: x for x in self.transport.agents(a["reeves_run"])} if a["reeves_run"] else {}
        for ident, agent in a["agents"].items():
            if agent.get('transport') == 'acp':
                continue
            item = listing.get(ident)
            agent["ended"] = not item or bool(item.get("ended_at"))
            if agent["ended"]:
                if agent["status"] not in ("done", "failed", "stopped"):
                    agent["status"] = "ended"
                continue
            try:
                terminal, sha = self.transport.screen(item)
            except RuntimeError as exc:
                terminal = 'Native terminal unavailable: ' + clean(str(exc))[:1000]
                sha = ""
            if terminal != agent["terminal"] or sha != agent["screen_sha"]:
                agent.update(terminal=terminal, screen_sha=sha)
                self.event("terminal", terminal, ident)
            else:
                agent["terminal"] = terminal
            state = screen_state(terminal)
            if state == "observing" and time.time() - agent["born"] > 90:
                state = "attention"
            if state == "ready" and not agent["submitted"]:
                delivery = agent.setdefault('initial_delivery', {})
                if self.deliver(agent, agent['task'], delivery):
                    agent['submitted'] = True
                    self.persist()
                    state = 'working'
                    self.event("task", "Поручение передано после готовности нативного ввода.", ident)
                elif agent.get('delivery_error'):
                    state = 'attention'
            elif agent.get('delivery_error') and state == 'ready':
                state = 'attention'
            if agent["status"] not in ("asked", "paused", "checkpoint", "done", "review_required") or state == "permission":
                agent["status"] = state
        self.collect()
        for agent in a['agents'].values():
            if agent.get('transport') == 'acp' and not agent['ended']:
                self.watch_acp(agent)
        limit = self.deadline_seconds()
        if limit is not None and time.time() - a['started'] >= limit:
            return self.stop('Истёк предел времени заявки; состояние сохранено.')
        # A surviving worker is not a surviving coordinator. Collect the leader's
        # final durable events first, then stop our group rather than waiting for
        # an idle worker until the whole time allowance expires.
        leader = a['agents'][a['leader']]
        if leader.get('ended'):
            if a.get('completed'):
                return self.finish('done', result=a['completed'])
            return self.finish('asked' if a['questions'] else 'failed', leader.get('delivery_error') or
                               'Процесс ведущего завершился без подтверждённого итога; работа остановлена.',
                               question='\n'.join(q['text'] for q in a['questions']))
        if not a['pause_requested']:
            self.requests()
        blocked_agents = set()
        for msg in list(a["pending"]):
            delivery = msg.setdefault('delivery', {})
            if delivery.get('status') == 'delivered':
                a['pending'].remove(msg)
                self.persist()
                continue
            target = a["agents"].get(msg["agent"])
            if (msg['agent'] not in blocked_agents and target and not target.get("ended")
                    and target["submitted"] and input_state(target) == "ready"):
                if self.deliver(target, msg['text'], delivery):
                    a['pending'].remove(msg)
                    self.persist()
                    self.event("message", msg["text"], msg["source"])
                else:
                    blocked_agents.add(msg['agent'])
            else:
                blocked_agents.add(msg['agent'])
        elapsed = time.time() - a["started"]
        if limit is not None and elapsed > max(1, limit - 120) and not a["checkpoint_requested"]:
            self.queue(a["leader"], "До предела заявки осталось не более двух минут. Сохрани progress.md и отправь checkpoint.")
            a["checkpoint_requested"] = True
        if limit is None and time.time() - a.get('checkpoint_queued_at', a['started']) >= 900:
            if not any(x['source'] == 'checkpoint' for x in a['pending']):
                self.queue(a['leader'], 'Плановое сохранение: обнови progress.md фактами, проверками и точным следующим '
                           'действием, отправь checkpoint. Срок поручения не истёк.', 'checkpoint')
                a['checkpoint_queued_at'] = time.time()
        active = [v for v in a["agents"].values() if not v.get("ended")]
        a["phase"] = ("paused" if a["pause_requested"] and active and all(x["status"] in ("paused", "done") for x in active)
                      else "pausing" if a["pause_requested"] else "awaiting_answer" if a["questions"]
                      else "permission" if any(x["status"] in ("permission", "attention") for x in active) else "working")
        grant = a.get('authorization', {})
        waiting = (a['phase'] if a['phase'] in ('permission', 'awaiting_answer') else
                   'idle' if active and all(x['submitted'] and input_state(x) == 'ready' for x in active)
                   and not a['pending'] else '')
        if waiting and (grant or limit is None) and not a.get('completed') and not a['pause_requested']:
            # Terminal redraws do not count as progress or reset an unanswered gate.
            if a.get('wait_kind') != waiting:
                a.update(wait_kind=waiting, wait_started=time.time())
            wait_seconds = max(60, int(grant.get('wait_seconds', 600)))
            if time.time() - a['wait_started'] >= wait_seconds:
                detail = ('\n'.join(q['text'] for q in a['questions']) if a['questions'] else
                          '\n'.join(x['provider'] + ': ' + x['terminal'][-1200:] for x in active))
                return self.finish('asked', 'Работа ожидает внешнее действие; очередь освобождена без повторного запуска.',
                                   question=clean(detail)[:2000] or 'Нет следующего действия в сохранённом состоянии.')
        else:
            a.pop('wait_kind', None)
            a.pop('wait_started', None)
        snapshot = {k: a.get(k) for k in ("phase", "reeves_run", "leader", "questions", "checkpoint")}
        if self.cfg.get('handoff_enabled') is True:
            snapshot['decision_sha'] = a['decision_sha']
            snapshot['leader_candidates'] = self.leader_candidates()
        snapshot["agents"] = [{k: v.get(k, "") for k in ("id", "provider", "model", "effort", "role", "task",
                                                       "summary", "status", "ended", "terminal", "screen_sha")} for v in a["agents"].values()]
        for item in snapshot['agents']:
            agent = a['agents'][item['id']]
            item['profile_sources'] = agent.get('profile_sources', {})
            item['participant_id'] = agent.get('participant_id')
            error = agent.get('delivery_error')
            item['delivery'] = 'blocked' if error else 'confirmed' if agent.get('submitted') else 'waiting'
            if error:
                item['summary'] = (item['summary'] + '\n' + error).strip()[-4000:]
        snapshot["budget_note"] = self.budget_note()
        snapshot['usage'] = self.update_usage(auto=True)
        self.persist()
        sent = a["events"][:30]
        out = self.remote(snapshot=snapshot, events=sent)
        a["events"] = a["events"][len(sent):]
        save(Path(a["dir"]) / "pending-events.json", a["events"])
        self.controls(out.get("controls", []))
        if out.get("stop"):
            return self.stop("Остановлено человеком; материалы сохранены.")
        if out.get('leader_change') and self.cfg.get('handoff_enabled') is True:
            change = out["leader_change"]
            if change.get("owner_managed"):
                try:
                    self.owner_leader_change(change)
                except self.cli.PultError as exc:
                    if exc.status != 409:
                        raise
                    self.remote(leader_report={"id": change["id"], "status": "cancelled"})
            else:
                self.apply_leader_change(change)
        if a.get("completed"):
            return self.finish("done", result=a["completed"])
        if (limit is not None and elapsed > limit) or not active:
            reason = "Истёк предел времени заявки." if active else "Все процессы завершились; итог не подтверждён."
            return self.finish("asked" if a["questions"] else "stopped", reason,
                               question="\n".join(q["text"] for q in a["questions"]))

    def stop(self, reason, status="stopped"):
        self.finish(status, reason)

    def finish(self, status, reason="", result="", question=""):
        a = self.active
        self.update_usage(final=True)
        if not result:
            parts = ['Подтверждённого итога задачи нет.' if status != 'done' else 'Работа завершена.']
            if a.get('checkpoint'):
                parts += ['Сохранённое состояние:\n'+a['checkpoint']]
            else:
                summaries = [v.get('provider', '')+': '+v['summary'] for v in a['agents'].values() if v.get('summary')]
                if summaries:
                    parts += ['Последние сообщения участников:\n'+'\n'.join(summaries)]
            if question:
                parts += ['Нужен ответ:\n'+question]
            parts += ['Материалы: '+str(a['dir'])]
            result = '\n\n'.join(parts)[-4000:]
        first = not a.get("final")
        a["final"] = {"status": status, "reason": reason, "result": result, "question": question}
        if first:
            self.event("finish", f"{status}: {reason}\n{result}")
        self.persist()
        if (a['reeves_run'] or a['agents']) and not a.get('group_stopped'):
            try:
                for ident, session in list(self.acp_sessions.items()):
                    session.close()
                    agent = a['agents'][ident]
                    _, output, detail, notices = session.observe()
                    if output or detail:
                        agent['terminal'] = '\n'.join(part for part in (clean(output), detail) if part)[-16000:]
                    for kind, text in notices:
                        self.event('message' if kind == 'turn' else kind,
                                   'Antigravity ACP: stopReason=' + text if kind == 'turn' else text, ident)
                    del self.acp_sessions[ident]
                if a["reeves_run"]:
                    if any(not x.get("ended_at") for x in self.transport.agents(a["reeves_run"])):
                        self.transport.stop(a["reeves_run"])
                    if any(not x.get('ended_at') for x in self.transport.agents(a['reeves_run'])):
                        raise RuntimeError('Процессы группы ещё не завершены.')
                for agent in a['agents'].values():
                    agent['ended'] = True
                    if agent['status'] not in ('done', 'failed', 'ended', 'stopped'):
                        agent['status'] = 'stopped' if status == 'stopped' else 'ended'
                a["group_stopped"] = True
                self.persist()
            except RuntimeError as exc:
                # A failed stop is not success: retain active ownership and retry monitoring.
                error = 'Не подтверждена остановка своей группы: '+str(exc)
                if a.get('stop_error') != error:
                    a['stop_error'] = error
                    self.event('error', error)
                a['phase'] = 'stopping'
                self.persist()
                while a['events']:
                    chunk = a['events'][:30]
                    self.remote(events=chunk)
                    a['events'] = a['events'][len(chunk):]
                    save(Path(a['dir'])/'pending-events.json', a['events'])
                self.remote(snapshot={'phase':'stopping', 'summary':error,
                    'agents':list(a['agents'].values()), 'questions':a['questions'], 'checkpoint':a['checkpoint'],
                    'usage':a['usage']})
                return
        self.restore_lifetime()
        self.restore_agent_limit()
        if self.cfg.get('handoff_enabled') is True and not a.get('writer_release'):
            limit = self.deadline_seconds()
            release = {'safe': True, 'spent': None, 'deadline': a['started'] + limit if limit is not None else None,
                       'no_deadline': limit is None, 'host': self.host,
                       'decision_sha': a['decision_sha'] or None}
            if not a['agents']:
                release['spent'] = 0
            elif self.cfg.get('enforce_weekly_budget') and self.cfg.get('budget_policy') == 'weekly_share_v1':
                try:
                    self.check_budget(force=True)
                    if (a.get('budget_share') and
                            not any(x['provider'] in a.get('authorization', {}).get('unmetered_providers', [])
                                    for x in a['agents'].values())):
                        release['spent'] = a['budget_share']['spent']
                except budget.BudgetError as exc:
                    if getattr(exc, 'observation', None) is not None:
                        release['spent'] = exc.observation['spent']
            a['writer_release'] = release
            self.persist()
        try:
            self.deliver_final()
        except self.cli.PultError as exc:
            if exc.status not in (403, 404):
                raise
            self.defer_final(exc)

    def deliver_final(self):
        a = self.active
        status, reason, result, question = (a['final'][k] for k in ('status', 'reason', 'result', 'question'))
        remote = self.api("GET", f"/api/run/{a['run']['id']}/orchestra")
        current = remote["run"]
        if current["status"] in ("done", "asked", "failed", "stopped"):
            # A lost response or an operator terminal report must not trap the queue.
            if (status == current["status"] == "stopped" and current.get("reason") == reason[:500]
                    and a.get("quota_stop") and remote.get("snapshot", {}).get("quota_stop") == a["quota_stop"]):
                self.prepare_quota_handoff(a)
            a['report_delivery'] = {'status': 'observed_terminal', 'remote_status': current['status'],
                                    'at': time.time(), 'local_status': status}
            save(Path(a['dir']) / 'coordinator.json', {k: v for k, v in a.items() if k != 'events'})
            save(self.root / "active.json", {})
            self.active = None
            return
        while a["events"]:
            chunk = a["events"][:30]
            self.remote(events=chunk)
            a["events"] = a["events"][len(chunk):]
            save(Path(a["dir"]) / "pending-events.json", a["events"])
        a['phase'] = status
        self.persist()
        snapshot = {"phase": status, "reeves_run": a["reeves_run"], "leader": a["leader"],
                    "agents": list(a["agents"].values()), "questions": a["questions"], "checkpoint": a["checkpoint"],
                    "budget_note": self.budget_note(), "usage": a['usage']}
        if a.get('writer_release'):
            snapshot['decision_sha'] = a['writer_release']['decision_sha']
        if a.get("quota_stop"):
            snapshot["quota_stop"] = a["quota_stop"]
        self.remote(snapshot=snapshot)
        # Do not clear durable ownership until the terminal report has been accepted.
        report = {"status": status, "reason": reason[:500], "result": result[-4000:], "question": question[-2000:]}
        if a.get('writer_release'):
            report['writer_release'] = a['writer_release']
        answer = self.api("POST", f"/api/run/{a['run']['id']}/report", report)
        if not answer.get("ok"):
            raise RuntimeError("Финальный отчёт не принят; состояние сохранено для проверки и повтора.")
        self.prepare_quota_handoff(a)
        a["phase"] = status
        save(Path(a["dir"]) / "coordinator.json", {k: v for k, v in a.items() if k != "events"})
        save(self.root / "active.json", {})
        self.active = None


def load_cfg(path):
    raw = read(runner.config_path(path))
    if not raw:
        raise SystemExit("Нет настроек координатора. См. docs/orchestra.md.")
    # Reuse the established Pult URL/key loader without altering either existing runner.
    cfg = runner.load_cfg(path)
    cfg.update(raw)
    if not raw.get("codex"):
        cfg["codex"] = participants.cli_command("codex") or cfg["codex"]
    cfg["engine"] = "orchestra"
    cfg.setdefault("work", str(Path(runner.LOCAL) / "orchestra"))
    cfg.setdefault("watch", 5)
    cfg.setdefault("max_agents", 3)
    cfg.setdefault('enforce_weekly_budget', True)
    cfg.setdefault('budget_policy', 'weekly_share_v1')
    cfg.setdefault('qwen_visible_bridge', True)
    cfg.setdefault("leader", {"provider": "codex", "model": "gpt-6.1-sol", "effort": "high",
                              "extra_args": ["--sandbox", "workspace-write", "--ask-for-approval", "on-request"]})
    cfg.setdefault("workers", {"kimi": {"provider": "kimi", "model": "kimi-code/k3.1-pro"},
                               "qwen": {"provider": "qwen", "model": "qwen4.0-max-preview"},
                               "droid": {"provider": "droid", "model": "claude-haiku-5-5", "effort": "low"}})
    cfg['workers'].setdefault('codex', dict(cfg['leader'], role='review'))
    cfg['workers'].setdefault('antigravity', {'provider': 'antigravity'})
    if not 1 <= cfg["max_agents"] <= 3:
        raise SystemExit("max_agents должен быть от 1 до 3.")
    cfg["poll"] = max(5, min(60, int(cfg.get("poll", 25))))
    PRIVATE_VALUES.add(cfg["pult"]["token"])
    runner.LOG_NAME = "runner-orchestra.log"
    return cfg


def append_agent_event(work, ident, event):
    dest = work / 'events' / (ident + '.jsonl')
    dest.parent.mkdir(exist_ok=True)
    lock = dest.with_suffix('.lock')
    until = time.monotonic() + 3
    while True:
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            break
        except FileExistsError:
            if time.monotonic() > until:
                raise ValueError('agent event file is busy; retry later')
            time.sleep(.05)
    try:
        seq = len(dest.read_bytes().splitlines()) + 1 if dest.exists() else 1
        with dest.open('a', encoding='utf-8', newline='\n') as stream:
            stream.write(json.dumps(dict(event, seq=seq), ensure_ascii=False) + '\n')
        return seq
    finally:
        lock.unlink()


def agent_command(args):
    work = Path(args.workspace).resolve()
    manifest = read(work / "manifest.json")
    if not manifest or args.agent not in manifest["agents"] or not UUID.fullmatch(args.agent):
        raise ValueError("unknown workspace or agent")
    body_path = inside(args.file, work)
    if body_path.stat().st_size > 20000:
        raise ValueError("payload is too large")
    body = read(body_path)
    if not isinstance(body, dict) or not isinstance(body.get("text"), str) or not body["text"].strip():
        raise ValueError("UTF-8 JSON must contain nonempty text")
    body["text"] = clean(body["text"])[:12000]
    if args.action in ("worker", "tell"):
        if args.action == "worker" and args.agent != manifest["leader"]:
            raise ValueError("only the leader can request workers")
        ident = uuid.uuid4().hex
        save(work / "requests" / (ident + ".json"), {"agent": args.agent, "kind": args.action, "body": body})
        print(json.dumps({"request": ident, "status": "queued"}))
        return
    if args.kind not in KINDS:
        raise ValueError("unknown event kind")
    sha = ""
    decision_path = None
    if args.decision:
        decision = inside(args.decision, work)
        if decision.stat().st_size > 100000:
            raise ValueError("decision is too large")
        sha = hashlib.sha256(decision.read_bytes()).hexdigest()
        decision_path = decision.relative_to(work).as_posix()
    if args.kind in ("decision", "ack", "review", "done") and not sha:
        raise ValueError("this event requires --decision FILE")
    if args.kind == "review" and body.get("verdict") not in ("accept", "changes_requested"):
        raise ValueError("review requires verdict accept or changes_requested")
    event = {"kind": args.kind, "text": body["text"], "decision_sha": sha,
             "verdict": body.get("verdict", ""), "to": body.get("to", "")}
    if args.kind in ("decision", "checkpoint") and decision_path:
        event["decision_path"] = decision_path
    seq = append_agent_event(work, args.agent, event)
    print(json.dumps({"seq": seq, "decision_sha": sha}))


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--config", default="runner-orchestra.json")
    sub = p.add_subparsers(dest="action", required=True)
    sub.add_parser("check")
    sub.add_parser("run")
    for name in ("event", "worker", "tell"):
        q = sub.add_parser(name)
        q.add_argument("--workspace", required=True)
        q.add_argument("--agent", required=True)
        q.add_argument("--file", required=True)
        if name == "event":
            q.add_argument("--kind", required=True, choices=sorted(KINDS))
            q.add_argument("--decision")
    args = p.parse_args(argv)
    if args.action in ("event", "worker", "tell"):
        agent_command(args)
        return
    cfg = load_cfg(args.config)
    if os.name == "nt":
        from pult_reeves_pin import installed, runtime
        command = cfg.get("reeves") or [shutil.which("node") or "node", str(installed() / "dist/cli.js")]
        if len(command) != 2 or Path(command[1]).parts[-2:] != ("dist", "cli.js"):
            raise ValueError("Expected a Node.js Reeves dist/cli.js command; recheck the local patches.")
        cfg["reeves"] = [command[0], str(runtime(Path(command[1]).resolve().parents[1]))]
    if args.action == "check":
        cfg = dict(cfg,qwen_visible_bridge=False)
        r = OrchestraRunner(cfg)
        state = r.api("GET", "/api/state")
        settings = r.transport.call("config", "--json")
        if settings.get("default_permissions") != "ask":
            raise SystemExit("Reeves default_permissions должен быть ask; настройки не изменены.")
        print(f"Pult: {state['me']['name']}; Reeves: ask, максимум {settings.get('max_agents')}; "
              f"ведущий {cfg['leader']['model']} {cfg['leader'].get('effort', '')}")
        return
    with socket.socket() as guard:
        try:
            guard.bind(("127.0.0.1", 47449))
        except OSError:
            raise SystemExit("Координатор оркестра уже запущен на этом ПК.")
        coordinator = OrchestraRunner(cfg)
        if cfg.get("web_panel"):
            from pult_orchestra_web import ensure_panel
            try:
                url, started = ensure_panel(coordinator.transport, cfg["work"])
                runner.log(f"Панель Reeves: {url} ({'запущена' if started else 'уже работает'})")
            except (OSError, RuntimeError) as exc:
                runner.log("Панель Reeves не запущена: " + clean(str(exc)))
        coordinator.run_forever()


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError) as exc:
        raise SystemExit(clean(str(exc)))
