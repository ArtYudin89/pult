"""Antigravity ACP v1 over stdio. One process and one in-flight turn per member."""
import asyncio
import json
import os
import subprocess
import threading
import time


class AcpError(RuntimeError):
    pass


class AcpProcess(asyncio.SubprocessProtocol):
    """Observe process exit even if a descendant still holds the stdout pipe."""
    def __init__(self):
        self.stdout = asyncio.StreamReader(limit=1024 * 1024)
        self.exited = asyncio.get_running_loop().create_future()

    def connection_made(self, transport):
        self.transport = transport
        self.stdin = transport.get_pipe_transport(0)
        self.stdout.set_transport(transport.get_pipe_transport(1))

    def pipe_data_received(self, fd, data):
        if fd == 1:
            self.stdout.feed_data(data)

    def pipe_connection_lost(self, fd, exc):
        if fd == 1:
            if exc is None:
                self.stdout.feed_eof()
            else:
                self.stdout.set_exception(exc)

    def process_exited(self):
        self.exited.set_result(self.returncode)

    @property
    def returncode(self):
        return self.transport.get_returncode()


class AcpSession:
    def __init__(self, command, cwd, env, *, model, effort, review, timeout):
        self.command, self.cwd, self.env = command, str(cwd), env
        self.model, self.effort, self.review = model, effort, review
        self.deadline = None if timeout is None else time.monotonic() + timeout
        self.lock = threading.Lock()
        self.closing = threading.Event()
        self.phase, self.output, self.detail = 'starting', '', ''
        self.notices = []
        self.loop = None
        self.session_id = None
        self.cancelling = False
        self.proc = None
        self.prompt_reply = None
        self.requests = {}
        self.request_id = 0
        self.thread = threading.Thread(target=self.run, name='pult-antigravity-acp', daemon=True)
        self.thread.start()

    def observe(self):
        with self.lock:
            notices, self.notices = self.notices, []
            return self.phase, self.output, self.detail, notices

    def submit(self, text):
        with self.lock:
            if self.phase != 'ready' or self.closing.is_set():
                raise AcpError('Antigravity ACP: сеанс не готов к новому ходу.')
            self.phase, self.output, self.detail = 'working', '', ''
            self.loop.call_soon_threadsafe(self.prompts.put_nowait, text)

    def interrupt(self):
        with self.lock:
            if self.phase != 'working' or self.closing.is_set():
                raise AcpError('Antigravity ACP: нет активного хода для отмены.')
            self.loop.call_soon_threadsafe(self.interrupted.set)

    def close(self):
        self.closing.set()
        with self.lock:
            if self.loop is not None:
                self.loop.call_soon_threadsafe(self.stopping.set)
        self.thread.join(5)
        if self.thread.is_alive() or self.proc is not None and self.proc.returncode is None:
            raise AcpError('Antigravity ACP: остановка процесса ещё не подтверждена.')

    def notice(self, kind, text):
        with self.lock:
            self.detail = text
            self.notices = (self.notices + [(kind, text)])[-32:]

    def run(self):
        try:
            asyncio.run(self.serve())
        except AcpError as exc:
            self.notice('error', str(exc))
            with self.lock:
                self.phase = 'failed'
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            self.notice('error', f'Antigravity ACP: сбой транспорта ({type(exc).__name__}).')
            with self.lock:
                self.phase = 'failed'
        else:
            with self.lock:
                self.phase = 'stopped'

    async def serve(self):
        self.prompts, self.interrupted, self.stopping = asyncio.Queue(), asyncio.Event(), asyncio.Event()
        with self.lock:
            self.loop = asyncio.get_running_loop()
        if self.closing.is_set():
            with self.lock:
                self.loop = None
            return
        tasks = set()
        try:
            _, self.proc = await asyncio.get_running_loop().subprocess_exec(
                AcpProcess, *self.command, 'acp', cwd=self.cwd, env=self.env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            read = asyncio.create_task(self.receive())
            work = asyncio.create_task(self.conversation())
            stop = asyncio.create_task(self.stopping.wait())
            tasks.update((read, work, stop))
            remaining = None if self.deadline is None else max(0, self.deadline - time.monotonic())
            done, _ = await asyncio.wait(tasks | {self.proc.exited}, timeout=remaining,
                                         return_when=asyncio.FIRST_COMPLETED)
            if stop in done:
                await self.cancel_turn()
            elif not done:
                self.closing.set()
                await self.cancel_turn()
                raise AcpError('Antigravity ACP: истёк предел времени заявки.')
            elif self.proc.exited in done:
                # Let the reader consume buffered output; do not wait for pipe EOF.
                await asyncio.wait((read,), timeout=.1)
                raise AcpError(f'Antigravity ACP: процесс agy завершился (код {self.proc.returncode}).')
            else:
                # Reader and conversation run for the lifetime of the session.
                next(task for task in (read, work) if task in done).result()
        finally:
            self.closing.set()
            with self.lock:
                self.loop = None
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if self.proc is not None:
                self.proc.transport.close()
                try:
                    await asyncio.wait_for(asyncio.shield(self.proc.exited), 2)
                except asyncio.TimeoutError:
                    raise AcpError('Antigravity ACP: остановка процесса ещё не подтверждена.') from None

    def send(self, **message):
        pipe = self.proc.stdin
        if pipe.is_closing() or pipe.get_write_buffer_size() > 1024 * 1024:
            raise AcpError('Antigravity ACP: stdin недоступен.')
        pipe.write((json.dumps({'jsonrpc': '2.0', **message}, ensure_ascii=False) + '\n').encode('utf-8'))

    async def request(self, method, **params):
        self.request_id += 1
        ident = self.request_id
        reply = self.requests[ident] = asyncio.get_running_loop().create_future()
        try:
            self.send(id=ident, method=method, params=params)
            message = await reply
            if 'error' in message:
                error = message['error']
                code = error.get('code') if isinstance(error, dict) else None
                code = code if type(code) is int else '?'
                raise AcpError(f'Antigravity ACP: {method} отклонён (JSON-RPC {code}).')
            result = message.get('result')
            if result is None and method in ('session/set_mode', 'session/set_model'):
                return {}
            if not isinstance(result, dict):
                raise AcpError(f'Antigravity ACP: {method} вернул некорректный ответ.')
            return result
        finally:
            del self.requests[ident]

    async def receive(self):
        while line := await self.proc.stdout.readline():
            try:
                message = json.loads(line)
            except ValueError:
                raise AcpError('Antigravity ACP: некорректный JSON-RPC в stdout.') from None
            if not isinstance(message, dict) or message.get('jsonrpc') != '2.0':
                raise AcpError('Antigravity ACP: некорректное сообщение JSON-RPC.')
            method, ident = message.get('method'), message.get('id')
            if method == 'session/update':
                self.update(message.get('params') or {})
            elif method == 'session/request_permission' and 'id' in message:
                self.permission(ident, message.get('params') or {})
            elif method and 'id' in message:
                self.send(id=ident, error={'code': -32601, 'message': 'Method not supported'})
            elif not method and type(ident) is int:
                reply = self.requests.get(ident)
                if reply is not None and not reply.done():
                    reply.set_result(message)
        # EOF also covers process termination by an external updater and broken stdio.
        raise AcpError('Antigravity ACP: связь с процессом agy прервана (stdout закрыт).')

    def update(self, params):
        if not self.session_id or params.get('sessionId') != self.session_id:
            return
        update = params.get('update') or {}
        kind = update.get('sessionUpdate')
        if self.review and self.phase != 'starting':
            modes = [opt.get('currentValue') for opt in update.get('configOptions', [])
                     if 'mode' in (opt.get('id'), opt.get('category'))]
            if (kind == 'current_mode_update' and update.get('currentModeId') != 'plan'
                    or kind == 'config_option_update' and any(mode != 'plan' for mode in modes)):
                raise AcpError('Antigravity ACP: режим plan изменился во время проверки.')
        if self.prompt_reply is None:
            return
        content = update.get('content') or {}
        if kind == 'agent_message_chunk' and content.get('type') == 'text' and isinstance(content.get('text'), str):
            with self.lock:
                self.output = (self.output + content['text'])[-16000:]
        elif kind in ('tool_call', 'tool_call_update'):
            status = update.get('status', 'pending')
            if status in ('pending', 'in_progress', 'completed', 'failed'):
                self.notice('tool', f'Antigravity ACP: инструмент · {status}.')

    def permission(self, ident, params):
        choice = None
        valid_turn = (self.prompt_reply is not None and not self.prompt_reply.done() and self.session_id
                      and params.get('sessionId') == self.session_id
                      and not self.cancelling and not self.interrupted.is_set() and not self.closing.is_set())
        allowed = False
        if valid_turn:
            options = [opt for opt in params.get('options', [])
                       if isinstance(opt.get('optionId'), str) and opt['optionId']]
            if not self.review:
                choice = next((opt for opt in options if opt.get('kind') == 'allow_once'), None)
                if not choice:
                    choice = next((opt for opt in options if not opt.get('kind') and
                                   opt['optionId'].replace('-', '_') in ('allow_once', 'approve_once')), None)
                allowed = choice is not None
            if choice is None:
                choice = next((opt for opt in options if opt.get('kind') == 'reject_once'), None)
            if choice is None:
                choice = next((opt for opt in options if opt.get('kind') in (None, 'reject')
                               and opt['optionId'] in ('reject', 'deny', 'reject_once')), None)
        outcome = {'outcome': 'selected', 'optionId': choice['optionId']} if choice else {'outcome': 'cancelled'}
        self.send(id=ident, result={'outcome': outcome})
        self.notice('tool', 'Antigravity ACP: разрешено однократно.' if allowed else
                    'Antigravity ACP: в разрешении отказано.')

    async def select(self, session, categories, requested):
        for option in session.get('configOptions') or []:
            if (option.get('type') != 'select' or not
                    set(categories).intersection((option.get('category'), option['id']))):
                continue
            for group in option.get('options', []):
                for item in group.get('options', [group]):
                    if requested not in (item['value'], item.get('name')):
                        continue
                    if option.get('currentValue') != item['value']:
                        result = await self.request('session/set_config_option', sessionId=self.session_id,
                                                    configId=option['id'], value=item['value'])
                        options = result.get('configOptions') or []
                        if not any(x['id'] == option['id'] and x.get('currentValue') == item['value'] for x in options):
                            raise AcpError('Antigravity ACP: изменение настройки сеанса не подтверждено.')
                        session['configOptions'] = options
                    return True
        return False

    async def initialize(self):
        init = await self.request('initialize', protocolVersion=1, clientCapabilities={})
        if init.get('protocolVersion') != 1:
            raise AcpError('Antigravity ACP: CLI не подтвердил версию протокола 1.')
        session = await self.request('session/new', cwd=self.cwd, mcpServers=[])
        self.session_id = session.get('sessionId')
        if not isinstance(self.session_id, str) or not self.session_id:
            raise AcpError('Antigravity ACP: session/new не вернул sessionId.')
        mode = 'plan' if self.review else 'default'
        if not await self.select(session, ('mode',), mode):
            modes = session.get('modes') or {}
            if modes.get('currentModeId') != mode:
                if not any(row['id'] == mode for row in modes.get('availableModes', [])):
                    raise AcpError(f'Antigravity ACP: режим {mode} недоступен.')
                await self.request('session/set_mode', sessionId=self.session_id, modeId=mode)
        if not await self.select(session, ('model',), self.model):
            models = session.get('models') or {}
            target = f'{self.model}-{self.effort}' if self.effort else self.model
            if target not in {row['modelId'] for row in models.get('availableModels', [])}:
                raise AcpError('Antigravity ACP: выбранная модель или усилие недоступны.')
            if target != models.get('currentModelId'):
                await self.request('session/set_model', sessionId=self.session_id, modelId=target)
        elif self.effort and not await self.select(session, ('thought_level', 'thoughtLevel'), self.effort):
            raise AcpError('Antigravity ACP: выбранное усилие недоступно.')

    async def conversation(self):
        try:
            await asyncio.wait_for(self.initialize(), 90)
        except asyncio.TimeoutError:
            raise AcpError('Antigravity ACP: за 90 секунд CLI не подготовил сеанс.') from None
        while not self.closing.is_set():
            with self.lock:
                self.phase = 'ready'
            text = await self.prompts.get()
            if self.closing.is_set():
                return
            self.prompt_reply = asyncio.create_task(self.request(
                'session/prompt', sessionId=self.session_id, prompt=[{'type': 'text', 'text': text}]))
            interrupt = asyncio.create_task(self.interrupted.wait())
            try:
                done, _ = await asyncio.wait((self.prompt_reply, interrupt), return_when=asyncio.FIRST_COMPLETED)
                if interrupt in done and not self.prompt_reply.done() and not await self.cancel_turn():
                    raise AcpError('Antigravity ACP: CLI не подтвердил отмену хода.')
                reason = self.prompt_reply.result().get('stopReason')
                if reason not in ('end_turn', 'cancelled'):
                    known = ('max_tokens', 'max_turn_requests', 'refusal', 'error')
                    raise AcpError('Antigravity ACP: ход прерван · ' + (reason if reason in known else 'неизвестный stopReason') + '.')
                self.notice('turn', reason)
            finally:
                interrupt.cancel()
                self.prompt_reply.cancel()
                await asyncio.gather(interrupt, self.prompt_reply, return_exceptions=True)
                self.prompt_reply = None
                self.interrupted.clear()
                self.cancelling = False

    async def cancel_turn(self):
        reply = self.prompt_reply
        if reply is None or reply.done():
            return True
        # The coordinator and a concurrent human interrupt can request the same cancellation.
        async def cancel():
            if not self.cancelling:
                self.cancelling = True
                self.send(method='session/cancel', params={'sessionId': self.session_id})
            result = await asyncio.shield(reply)
            return result.get('stopReason') in ('cancelled', 'end_turn')
        try:
            return await asyncio.wait_for(cancel(), 2)
        except (asyncio.TimeoutError, AcpError, OSError):
            return False
