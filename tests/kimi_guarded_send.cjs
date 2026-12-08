const assert = require('node:assert/strict');
const {inspectKimiPane, sendKimiWhenIdle} = require('../pult_kimi_send.cjs');
const screen = (composer = '', heading = 'No session yet — one will be created on your first message.') =>
  `${heading}\n╭────────────────────────────────────────────────╮\n${composer.split('\n').map((line, i) => `│ ${i ? '' : '> '}${line} │`).join('\n')}\n╰────────────────────────────────────────────────╯\n Never Ask  K3.1 Pro thinking: high C:/workspace\n context: 0% (0/1M)`;
const idle = screen();
assert.equal(inspectKimiPane(idle).state, 'idle');
assert.equal(inspectKimiPane(idle).composer, '');
for (const raw of ['', 'terminal unavailable', screen('/permission'), screen('', 'Do you trust this folder?'),
  screen().replace('Never Ask', 'unknown footer'), screen() + '\n[2/20]']) {
  assert.notEqual(inspectKimiPane(raw).state, 'idle');
}
const busy = screen('', '⠋ Thinking… esc to interrupt');
assert.equal(inspectKimiPane(busy).state, 'busy');
const nativeBusy = screen('', '🌘 · Tip: ask Kimi to schedule tasks');
assert.equal(inspectKimiPane(nativeBusy).state, 'busy');
const text = 'This is the original assigned task for a native worker.\nKeep the current project boundaries.';
function fixture(frames) {
  let at = 0;
  const calls = [];
  return {calls, core: {
    findAgent() { return {tmux_pane_id: '%fixture'}; },
    execTmux() { return '0'; },
    peekAgentRaw() { return frames[Math.min(at++, frames.length - 1)]; },
    sendText(agent, value) { calls.push(['paste', agent, value]); },
    sendKey(agent, key) { calls.push(['key', agent, key]); }
  }};
}
const opts = {wait() {}, timings: {stableMs: 1, pasteMs: 1, confirmMs: 2, pollMs: 1}};
for (const typed of [text, '[paste #1 +2 lines]']) {
  const f = fixture([idle, idle, screen(typed), busy]);
  assert.deepEqual(sendKimiWhenIdle(f.core, 'worker', text, opts), {sent: true, phase: 'confirmed'});
  assert.equal(f.calls.filter(call => call[0] === 'paste').length, 1);
  assert.deepEqual(f.calls.filter(call => call[0] === 'key'), [['key', 'worker', 'enter']]);
}
for (const frame of [screen('someone else typed this'), busy, nativeBusy, screen('/config'), '', screen('', 'Allow once?')]) {
  const f = fixture([frame]);
  const result = sendKimiWhenIdle(f.core, 'worker', text, opts);
  assert.equal(result.sent, false);
  assert.equal(result.phase, 'before_paste');
  assert.deepEqual(f.calls, []);
}
for (const frame of [screen('foreign text'), screen('', 'Permission required'), 'unknown frame']) {
  const f = fixture([idle, idle, frame]);
  assert.equal(sendKimiWhenIdle(f.core, 'worker', text, opts).phase, 'after_paste');
  assert.equal(f.calls.filter(call => call[0] === 'key').length, 0);
}
const changed = fixture([idle, screen('human changed composer')]);
assert.equal(sendKimiWhenIdle(changed.core, 'worker', text, opts).phase, 'before_paste');
assert.deepEqual(changed.calls, []);
const copyMode = fixture([idle]);
copyMode.core.execTmux = () => '1';
assert.equal(sendKimiWhenIdle(copyMode.core, 'worker', text, opts).phase, 'before_paste');
assert.deepEqual(copyMode.calls, []);
const unknownMode = fixture([idle]);
unknownMode.core.execTmux = () => '';
assert.equal(sendKimiWhenIdle(unknownMode.core, 'worker', text, opts).phase, 'before_paste');
assert.deepEqual(unknownMode.calls, []);
const legacyWinmux = fixture([idle, idle, screen('[paste #1 +2 lines]'), busy]);
legacyWinmux.core.legacyWinmuxNoPaneMode = true;
legacyWinmux.core.execTmux = args => args.at(-1) === '#{pane_id}' ? '%fixture' : '';
assert.equal(sendKimiWhenIdle(legacyWinmux.core, 'worker', text, opts).sent, true);
const changedMode = fixture([idle, idle, screen('[paste #1 +2 lines]')]);
let modeRead = 0;
changedMode.core.execTmux = () => ++modeRead < 3 ? '0' : '1';
assert.equal(sendKimiWhenIdle(changedMode.core, 'worker', text, opts).phase, 'after_paste');
assert.equal(changedMode.calls.filter(call => call[0] === 'key').length, 0);
const uncertain = fixture([idle, idle, screen('[paste #1 +2 lines]')]);
assert.deepEqual(sendKimiWhenIdle(uncertain.core, 'worker', text, opts), {sent: false, reason: 'unconfirmed', phase: 'after_paste'});
assert.equal(uncertain.calls.filter(call => call[0] === 'key').length, 1);
console.log('Kimi adapter: idle, busy, gates, foreign input, paste ownership and ambiguous delivery passed; no live CLI invoked.');
