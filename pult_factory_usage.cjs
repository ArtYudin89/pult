/* Read the official Factory /limits screen. No prompt or model turn is sent. */
'use strict';
const fs = require('fs');
const os = require('os');
const path = require('path');
const net = require('net');
const { createRequire } = require('module');

function parseScreen(text, at) {
  if (!text.includes('Usage & Limits') || !/◉\s*Standard\s*\|/.test(text) ||
      !text.includes('You are using Standard Usage.')) {
    throw new Error('Factory: не подтверждён экран Standard Usage.');
  }
  const rows = [];
  for (const line of text.split('\n')) {
    const match = line.match(/^\s*│\s*(5-hour|Weekly|Monthly)\s+(\d+(?:\.\d+)?)%\s*(.*?)\s*│\s*$/);
    if (!match) continue;
    const used = Number(match[2]);
    if (!Number.isFinite(used) || used < 0 || used > 100) throw new Error('Factory: недействительный процент.');
    if (rows.some(row => row.label === match[1])) throw new Error('Factory: повторяющееся окно.');
    rows.push({ label: match[1], used_percent: used,
      reset_text: match[3].replace(/^↻\s*/, '').trim() || null });
  }
  if (rows.length !== 3 || !rows.some(row => row.label === 'Weekly')) {
    throw new Error('Factory: не прочитаны все три окна Standard Usage.');
  }
  return { version: 1, fetched_at: at, source_mode: 'standard', model_turns: 0, windows: rows };
}

async function readNative() {
  if (process.platform !== 'win32') throw new Error('Factory: чтение родного терминала доступно только на Windows.');
  const executable = path.join(os.homedir(), 'bin', 'droid.exe');
  if (!fs.existsSync(executable)) throw new Error('Factory: официальный Droid executable не найден.');
  const req = createRequire(path.join(process.env.APPDATA || '', 'npm', 'node_modules', 'reevesagents', 'package.json'));
  let pty, Terminal;
  try {
    const module = req('@lydell/node-pty');
    pty = module.default || module;
    ({ Terminal } = req('@xterm/headless'));
  } catch (_) {
    throw new Error('Factory: терминальные зависимости ReevesAgents недоступны.');
  }
  // Reuse the already configured local inbound. Never alter VPN or try a different route.
  await new Promise((resolve, reject) => {
    const socket = net.createConnection({ host: '127.0.0.1', port: 3066 });
    socket.setTimeout(2000);
    socket.once('connect', () => { socket.destroy(); resolve(); });
    socket.once('timeout', () => { socket.destroy(); reject(new Error('Factory: существующий локальный прокси недоступен.')); });
    socket.once('error', () => reject(new Error('Factory: существующий локальный прокси недоступен.')));
  });
  const term = new Terminal({ cols: 180, rows: 65, scrollback: 100, allowProposedApi: true });
  const proc = pty.spawn(executable, ['--cwd', __dirname], {
    name: 'xterm-256color', cols: 180, rows: 65, cwd: __dirname,
    env: { ...process.env, HTTP_PROXY: 'http://127.0.0.1:3066', HTTPS_PROXY: 'http://127.0.0.1:3066',
      FACTORY_DROID_AUTO_UPDATE_ENABLED: 'false' }
  });
  let sent = false, settling = false, closing = false, timer;
  const screen = () => {
    const buffer = term.buffer.active;
    const lines = [];
    for (let i = Math.max(0, buffer.length - 100); i < buffer.length; i++) {
      lines.push(buffer.getLine(i)?.translateToString(true) || '');
    }
    return lines.join('\n');
  };
  return await new Promise((resolve, reject) => {
    function finish(error, result) {
      if (closing) return;
      closing = true;
      clearTimeout(timer);
      // Escape only closes the native dialog. Enter is never sent to a billing choice.
      try { proc.write('\x1b'); } catch (_) {}
      setTimeout(() => { try { proc.write('/exit\r'); } catch (_) {} }, 200);
      setTimeout(() => {
        try { proc.kill(); } catch (_) {}
        term.dispose();
        error ? reject(error) : resolve(result);
      }, 1200);
    }
    timer = setTimeout(() => finish(new Error('Factory: родной экран /limits недоступен или требует входа.')), 35000);
    proc.onData(data => term.write(data, () => {
      if (closing) return;
      const visible = screen();
      if (!sent && visible.includes('Auto (') && visible.includes('for help')) {
        sent = true;
        proc.write('/limits\r');
      }
      if (sent && !settling && visible.includes('Usage & Limits') && visible.includes('Monthly')) {
        settling = true;
        setTimeout(() => {
          try { finish(null, parseScreen(screen(), new Date().toISOString())); }
          catch (error) { finish(error); }
        }, 1500);
      }
    }));
    proc.onExit(() => { if (!closing) finish(new Error('Factory: клиент завершился до чтения /limits.')); });
  });
}

module.exports = { parseScreen };
if (require.main === module) {
  readNative().then(result => console.log(JSON.stringify(result))).catch(error => {
    // Terminal contents, credentials and arbitrary child errors never cross this boundary.
    const message = error.message.startsWith('Factory:') ? error.message : 'Factory: не удалось прочитать родной экран лимитов.';
    console.log(JSON.stringify({ error: message }));
    process.exitCode = 2;
  });
}
