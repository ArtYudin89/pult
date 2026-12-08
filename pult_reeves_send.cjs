// Keep paste, its ownership timestamp and guarded submit in one Reeves process.
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const {pathToFileURL} = require('node:url');
const {plain, sendKimiWhenIdle} = require('./pult_kimi_send.cjs');
const {sendClaudeWhenIdle} = require('./pult_claude_send.cjs');

function codexDriver(core, text) {
  let pasted = false, normalizedStartup = false;
  const compact = value => String(value ?? '').replace(/\s+/g, '');
  const isReviewNotice = /^Read review event \d+ in events\/[a-f0-9-]{36}\.jsonl in this run folder\.$/.test(text);
  const execute = (args, input) => core.execTmux(args, {
    input, stdio: input === undefined ? ['ignore', 'pipe', 'pipe'] : ['pipe', 'pipe', 'pipe']
  }).trim();
  const withoutStartupLegend = raw => {
    if (!/^>_ OpenAI Codex \(v[\w.-]+\)[ \t]*\n[ \t]+\S/.test(raw)) return raw;
    return raw.replace(/\n[ \t]*\n[ \t]+\? for shortcuts$/, '');
  };
  return {
    tmux(args, input) {
      if ((normalizedStartup || isReviewNotice) && args[0] === 'send-keys' && args[args.length - 1] === 'Enter') {
        const pane = args[args.indexOf('-t') + 1];
        const fresh = execute(['capture-pane', '-p', '-e', '-S', '-120', '-t', pane]);
        if (!pasted || compact(core.composerText(withoutStartupLegend(fresh), 'codex')) !== compact(text)) {
          throw new Error('codex_composer_changed');
        }
      }
      const raw = execute(args, input);
      if (args[0] === 'paste-buffer') pasted = true;
      if (args[0] !== 'capture-pane') return raw;
      // Cold Codex has a standalone legend before the regular status bar appears.
      const withoutLegend = withoutStartupLegend(raw);
      if (withoutLegend === raw) return raw;
      const coldPlaceholder = /^>_ OpenAI Codex \(v[\w.-]+\)[ \t]*\n[ \t]+[^\n]+\n(?:[ \t]*\n)+› Ask Codex to do anything$/.test(withoutLegend);
      if (coldPlaceholder) normalizedStartup = true;
      const ourPaste = pasted && compact(core.composerText(withoutLegend, 'codex')) === compact(text);
      return coldPlaceholder || ourPaste ? withoutLegend : raw;
    },
    delay(callback, ms) {
      Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms);
      callback();
    }
  };
}

function sendPayload(core, payload) {
  if (!payload || typeof payload.agent !== 'string' || !/^[a-f0-9-]{36}$/.test(payload.agent) ||
      typeof payload.text !== 'string' || !payload.text.trim() || payload.text.length > 12000) {
    throw new Error('invalid_send_payload');
  }
  const actual = typeof core.findAgent === 'function' ? core.findAgent(payload.agent).provider : null;
  if (actual && payload.provider && actual !== payload.provider) throw new Error('provider_mismatch');
  const provider = actual ?? payload.provider ?? 'codex';
  if (!['codex', 'hermes', 'kimi', 'cc'].includes(provider)) return {sent: false, reason: 'unsupported_provider', phase: 'before_paste'};
  if (provider === 'cc') return sendClaudeWhenIdle(core, payload.agent, payload.text);
  if (typeof core.sendWhenIdle !== 'function') throw new Error('reeves_guarded_send_unavailable');
  const canObserveEcho = provider !== 'kimi' && typeof core.peekAgentRaw === 'function' && typeof core.composerText === 'function';
  const before = canObserveEcho ? core.peekAgentRaw(payload.agent, 120) : null;
  const codexOnWinmux = provider === 'codex' && process.platform === 'win32' &&
    typeof core.execTmux === 'function' && typeof core.composerText === 'function';
  let result = provider === 'kimi' ? sendKimiWhenIdle(core, payload.agent, payload.text) : core.sendWhenIdle(payload.agent, payload.text, {
    ...(codexOnWinmux ? {driver: codexDriver(core, payload.text)} : {}),
    refuseCopyMode: true,
    maxEnters: 2,
    timings: {pasteSettleMs: 9000, submitWaitMs: 1000, confirmMs: 4000, confirmPollMs: 250}
  });
  if (!result || typeof result.sent !== 'boolean') throw new Error('invalid_send_result');
  if (!result.sent && ['unconfirmed', 'unconfirmed_paste'].includes(result.reason) && before !== null) {
    // Observe an accepted user echo without another paste or Enter. Short turns
    // can finish between Reeves' busy polls, so absence of a spinner is not failure.
    const after = core.peekAgentRaw(payload.agent, 120);
    const compact = value => plain(value).replace(/\s+/g, '');
    const needle = (provider === 'codex' ? '›' : '❯') + compact(payload.text).slice(0, 96);
    const count = value => compact(value).split(needle).length - 1;
    if (needle.length >= 17 && core.composerText(after, provider) === '' && count(after) > count(before)) {
      result = {sent: true, phase: 'confirmed'};
    }
  }
  const beforePaste = new Set(['busy', 'unknown', 'recent_busy', 'target_not_ready', 'composer_dirty', 'headless']);
  const safe = {sent: result.sent, phase: result.sent ? 'confirmed' :
    result.phase ?? (beforePaste.has(result.reason) ? 'before_paste' : 'after_paste')};
  if (!result.sent) safe.reason = /^[a-z_]{1,64}$/.test(result.reason || '') ? result.reason : 'unconfirmed';
  if (Number.isInteger(result.enter_retries)) safe.enter_retries = Math.min(2, Math.max(0, result.enter_retries));
  if (Number.isFinite(result.pastedAt)) safe.pastedAt = result.pastedAt;
  return safe;
}

async function loadCore(cliPath) {
  const source = fs.readFileSync(cliPath, 'utf8');
  const imports = [...source.matchAll(/import\s*\{([^}]+)\}\s*from\s*["']([^"']+)["']/g)];
  const found = imports.find(row => /\bsendText\b/.test(row[1]));
  if (!found || !/^\.\/chunk-[a-z0-9_-]+\.js$/i.test(found[2])) throw new Error('reeves_core_not_found');
  const core = await import(pathToFileURL(path.join(path.dirname(cliPath), found[2])).href);
  let legacyWinmuxNoPaneMode = false;
  if (process.platform === 'win32') {
    try {
      const bundled = path.resolve(path.dirname(cliPath), 'winmux.js');
      const command = core.tmuxCommand();
      const actual = command.prefix?.[0] ? path.resolve(command.prefix[0]) : '';
      const winmux = fs.readFileSync(bundled);
      legacyWinmuxNoPaneMode = actual === bundled && crypto.createHash('sha256').update(winmux).digest('hex') ===
        '5bd299476d20d7b6bbabe87b20f5cdcc8a1b0cfc3c5e79c35056b511f3e2d2c8';
    } catch { /* Unknown implementations must expose an explicit normal pane mode. */ }
  }
  return {...core, legacyWinmuxNoPaneMode};
}

async function main() {
  let raw = '';
  for await (const chunk of process.stdin) {
    raw += chunk;
    if (Buffer.byteLength(raw, 'utf8') > 65536) throw new Error('send_payload_too_large');
  }
  const payload = JSON.parse(raw);
  const core = await loadCore(process.argv[2]);
  process.stdout.write(JSON.stringify(sendPayload(core, payload)) + '\n');
}

module.exports = {sendPayload, loadCore, codexDriver};
if (require.main === module) {
  main().catch(() => {
    // Never echo the pasted instruction, CLI credentials or arbitrary errors.
    process.stderr.write('Reeves guarded send failed.\n');
    process.exitCode = 1;
  });
}
