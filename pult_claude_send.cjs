// Reeves 2.2.0 has no Claude detector. Use the native framed editor and the
// same guarded pane operations as the pinned Kimi adapter.
const {plain, isNormalPane} = require('./pult_kimi_send.cjs');

function inspectClaudePane(raw) {
  const lines = plain(raw).trimEnd().split('\n').map(line => line.trim());
  const tail = lines.slice(-14).join('\n');
  if (/(?:\[\d+\/\d+\]|enter to (?:select|confirm)|would you like to (?:run|allow)|do you trust|yes, proceed)/i.test(tail)) {
    return {state: 'unknown', reason: 'native_gate'};
  }
  if (/esc to interrupt|ctrl\+c to interrupt|press esc to cancel/i.test(tail)) {
    return {state: 'busy', reason: 'busy'};
  }
  const border = /^─{20,}$/u;
  const upper = lines.findLastIndex((line, index) => border.test(line) && /^❯(?:\s|$)/u.test(lines[index + 1] || ''));
  if (upper < 0) return {state: 'unknown', reason: 'editor_absent'};
  const lower = lines.findIndex((line, index) => index > upper && border.test(line));
  if (lower < 0 || !/^Pult Claude(?:: quota unavailable| Pro)(?:\s|$)/m.test(lines.slice(lower + 1).join('\n'))) {
    return {state: 'unknown', reason: 'footer_absent'};
  }
  const composer = lines.slice(upper + 1, lower).join('\n').replace(/^❯\s*/u, '').trim();
  if (composer.startsWith('/')) return {state: 'unknown', reason: 'command_palette'};
  return {state: 'idle', reason: 'native_editor', composer};
}

function compact(text) {
  return text.replace(/\s+/g, '');
}

function sendClaudeWhenIdle(core, agent, text, options = {}) {
  const wait = options.wait ?? (ms => Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms));
  const timing = {stableMs: 450, pasteMs: 1200, confirmMs: 6000, pollMs: 250, ...options.timings};
  const screen = () => core.peekAgentRaw(agent, 120);
  const refusal = reason => ({sent: false, reason, phase: 'before_paste'});
  const uncertain = reason => ({sent: false, reason, phase: 'after_paste'});
  const normalMode = () => isNormalPane(core, agent);
  if (/^\s*[/!]/.test(text)) return refusal('command_palette');
  const first = screen();
  const original = inspectClaudePane(first);
  if (original.state !== 'idle') return refusal(original.reason);
  if (original.composer) return refusal('composer_dirty');
  if (!normalMode()) return refusal('pane_mode_unknown');
  wait(timing.stableMs);
  const stable = inspectClaudePane(screen());
  if (stable.state !== 'idle' || stable.composer || !normalMode()) return refusal('pane_changed');
  core.sendText(agent, text);
  wait(timing.pasteMs);
  const input = inspectClaudePane(screen());
  if (input.state !== 'idle' || compact(input.composer) !== compact(text)) {
    return uncertain('unconfirmed_paste');
  }
  if (!normalMode()) return uncertain('pane_changed');
  core.sendKey(agent, 'enter');
  const echo = '❯' + compact(text).slice(0, 80);
  const count = raw => compact(plain(raw)).split(echo).length;
  for (let elapsed = 0; elapsed <= timing.confirmMs; elapsed += timing.pollMs) {
    const after = screen();
    const current = inspectClaudePane(after);
    if (current.state === 'busy' || (current.state === 'idle' && !current.composer && count(after) > count(first))) {
      return {sent: true, phase: 'confirmed'};
    }
    if (elapsed < timing.confirmMs) wait(timing.pollMs);
  }
  return uncertain('unconfirmed');
}

module.exports = {inspectClaudePane, sendClaudeWhenIdle};
