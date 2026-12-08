const assert = require('node:assert/strict');
const {codexDriver, sendPayload} = require('../pult_reeves_send.cjs');
const agent = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa';
const text = 'Задание "with quotes"\n$(literal), no shell';
let calls = [];
const core = {sendWhenIdle(...args) { calls.push(args); return {sent: true, enter_retries: 1}; }};
assert.deepEqual(sendPayload(core, {agent, text}), {sent: true, phase: 'confirmed', enter_retries: 1});
assert.equal(calls.length, 1);
assert.equal(calls[0][0], agent);
assert.equal(calls[0][1], text);
assert.equal(calls[0][2].refuseCopyMode, true);
assert.equal(calls[0][2].maxEnters, 2);
assert.equal(calls[0][2].timings.pasteSettleMs, 9000);
for (const reason of ['busy', 'unknown', 'composer_dirty', 'unconfirmed_paste']) {
  assert.deepEqual(sendPayload({sendWhenIdle: () => ({sent: false, reason})}, {agent, text}),
    {sent: false, reason, phase: reason === 'unconfirmed_paste' ? 'after_paste' : 'before_paste'});
}
const forbidden = {sendWhenIdle() { throw new Error('must not run'); }};
for (const payload of [{agent: 'wrong', text}, {agent, text: ''}, {agent, text: 5}, {agent, text: 'a'.repeat(12001)}]) {
  assert.throws(() => sendPayload(forbidden, payload), /invalid_send_payload/);
}
assert.throws(() => sendPayload({}, {agent, text}), /reeves_guarded_send_unavailable/);
assert.deepEqual(sendPayload({sendWhenIdle: () => ({sent: false, reason: 'unsafe arbitrary content'})}, {agent, text}), {sent: false, reason: 'unconfirmed', phase: 'after_paste'});
assert.deepEqual(sendPayload(core, {agent, text, provider: 'qwen'}), {sent: false, reason: 'unsupported_provider', phase: 'before_paste'});
for (const [before, after, composer, confirmed] of [
  ['› Ask Codex to do anything', `› ${text}\n• Received`, '', true],
  [`› ${text}`, `› ${text}`, '', false],
  ['› Ask Codex to do anything', `› ${text}`, text, false]
]) {
  let peek = 0;
  const observed = {peekAgentRaw: () => peek++ ? after : before, composerText: () => composer,
    sendWhenIdle: () => ({sent: false, reason: 'unconfirmed'})};
  assert.equal(sendPayload(observed, {agent, text}).sent, confirmed);
}
const title = '>_ OpenAI Codex (v0.171.0-alpha.13.2)\n     C:\\fixture\n\n';
const hint = '\n\n  ? for shortcuts';
const actual = 'Read review event 2 in events/abc.jsonl in this run folder.';
let frame = title + '› Ask Codex to do anything' + hint;
const driver = codexDriver({
  execTmux: () => frame,
  composerText: value => value.split('\n› ')[1]?.trim() ?? null
}, actual);
assert.equal(driver.tmux(['capture-pane']), title + '› Ask Codex to do anything');
frame = title + '› user draft' + hint;
assert.equal(driver.tmux(['capture-pane']), frame);
frame = title + '› Ask Codex to do anything\n\n  danger dialog' + hint;
assert.equal(driver.tmux(['capture-pane']), frame);
frame = title + '› ' + actual + hint;
assert.equal(driver.tmux(['capture-pane']), frame); // indistinguishable draft before our paste
driver.tmux(['paste-buffer']);
assert.equal(driver.tmux(['capture-pane']), title + '› ' + actual);
frame = frame.replace('event 2', 'event 3');
assert.equal(driver.tmux(['capture-pane']), frame); // modified paste

const {sendClaudeWhenIdle} = require('../pult_claude_send.cjs');
const border = '─'.repeat(40);
const editor = (draft = '', footer = 'Pult Claude Pro') =>
  `${border}\n❯ ${draft}\n${border}\n${footer}`;
const claudeText = 'Read the acceptance proof.';
const fixture = (frames, mode = '0') => {
  let index = 0;
  const keys = [];
  const native = {
    findAgent: () => ({tmux_pane_id: '%2'}),
    execTmux: () => mode,
    peekAgentRaw: () => frames[Math.min(index++, frames.length - 1)],
    sendText: (_, body) => keys.push(['paste', body]),
    sendKey: (_, key) => keys.push([key])
  };
  return [sendClaudeWhenIdle(native, agent, claudeText, {
    wait: () => {}, timings: {confirmMs: 0}
  }), keys];
};
assert.deepEqual(fixture([editor(), editor('', 'Pult Claude: quota unavailable'),
  editor(claudeText), 'Working (esc to interrupt)']),
[{sent: true, phase: 'confirmed'}, [['paste', claudeText], ['enter']]]);
assert.deepEqual(fixture([editor('user draft')]),
  [{sent: false, reason: 'composer_dirty', phase: 'before_paste'}, []]);
assert.deepEqual(fixture([editor(), editor(), editor('new user draft')]),
  [{sent: false, reason: 'unconfirmed_paste', phase: 'after_paste'}, [['paste', claudeText]]]);
assert.deepEqual(fixture([editor() + '\nWould you like to allow this command?']),
  [{sent: false, reason: 'native_gate', phase: 'before_paste'}, []]);
assert.deepEqual(fixture([editor()], '1'),
  [{sent: false, reason: 'pane_mode_unknown', phase: 'before_paste'}, []]);
assert.deepEqual(fixture([editor(), editor(), editor(claudeText)]),
  [{sent: false, reason: 'unconfirmed', phase: 'after_paste'}, [['paste', claudeText], ['enter']]]);
console.log('Reeves guarded-send adapter: contract cases passed; no CLI or model invoked.');
