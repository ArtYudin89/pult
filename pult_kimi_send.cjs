// Conservative adapter for the native Kimi Code 2.6 boxed editor.
// It uses Reeves' own pane, paste and key operations in one process.
function plain(text) {
  return String(text).replace(/\x1b\][^\x07]*(?:\x07|\x1b\\)/g, '')
    .replace(/\x1b\[[0-?]*[ -/]*[@-~]/g, '').replace(/\r/g, '');
}

function inspectKimiPane(raw) {
  const text = plain(raw);
  const lines = text.split('\n').map(line => line.trim());
  const tail = lines.slice(-30).join('\n');
  if (/\[\d+\/\d+\]/.test(tail)) return {state: 'unknown', reason: 'copy_mode'};
  if (/(?:do you trust|trust (?:this|the) (?:folder|directory)|would you like to (?:run|allow)|allow once|permission required|approval required|sign in to|log in to|\[y\/n\])/i.test(tail)) {
    return {state: 'unknown', reason: 'native_gate'};
  }
  if (/(?:esc|ctrl[+\- ]?c).{0,30}(?:interrupt|stop)|^[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏].*\S|^\s*[🌑🌒🌓🌔🌕🌖🌗🌘]\s*·/imu.test(tail)) {
    return {state: 'busy', reason: 'busy_hint'};
  }
  let start = -1;
  for (let i = lines.length - 1; i >= 0; i--) {
    if (/^│\s*>/.test(lines[i])) { start = i; break; }
  }
  if (start < 1 || !/^╭─+╮$/.test(lines[start - 1])) return {state: 'unknown', reason: 'editor_absent'};
  const content = [];
  let end = start;
  for (; end < lines.length; end++) {
    if (/^╰─+╯$/.test(lines[end])) break;
    const row = lines[end].match(/^│(.*)│$/);
    if (!row) return {state: 'unknown', reason: 'editor_changed'};
    content.push(end === start ? row[1].replace(/^\s*>\s?/, '').trimEnd() : row[1].trim());
  }
  if (end === lines.length) return {state: 'unknown', reason: 'editor_changed'};
  const footer = lines.slice(end + 1).join('\n');
  if (!/\b(?:Never Ask|Always Ask|Ask When Needed)\b/.test(footer) || !/context:\s*\d+(?:\.\d+)?%/.test(footer)) {
    return {state: 'unknown', reason: 'footer_absent'};
  }
  if (/↑.*↓.*(?:select|navigate)|→\s*permission|enter.*(?:confirm|select)/i.test(footer)) {
    return {state: 'unknown', reason: 'native_gate'};
  }
  const composer = content.join('\n').trim();
  if (composer.startsWith('/')) return {state: 'unknown', reason: 'command_palette'};
  return {state: 'idle', reason: 'boxed_editor', composer};
}

function wait(ms) {
  Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms);
}

function isNormalPane(core, agent) {
  try {
    const pane = core.findAgent(agent).tmux_pane_id;
    if (!pane) return false;
    const query = format => String(core.execTmux(['display-message', '-p', '-t', pane, format],
      {stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true})).trim();
    const mode = query('#{pane_in_mode}');
    if (mode === '0') return true;
    if (mode !== '') return false;
    // This exact bundled Windows implementation has no pane-mode state/format.
    // A pinned capability plus a matching live pane is required for that case.
    return core.legacyWinmuxNoPaneMode === true && query('#{pane_id}') === pane;
  } catch { return false; }
}

function sendKimiWhenIdle(core, agent, text, options = {}) {
  const delay = options.wait ?? wait;
  const timing = {stableMs: 600, pasteMs: 9000, confirmMs: 4000, pollMs: 250, ...options.timings};
  const before = () => core.peekAgentRaw(agent, 120);
  const refusal = reason => ({sent: false, reason, phase: 'before_paste'});
  const uncertain = reason => ({sent: false, reason, phase: 'after_paste'});
  const normalMode = () => isNormalPane(core, agent);
  let first = before();
  let pane = inspectKimiPane(first);
  if (pane.state !== 'idle') return refusal(pane.state === 'busy' ? 'busy' : pane.reason);
  if (pane.composer) return refusal('composer_dirty');
  if (!normalMode()) return refusal('pane_mode_unknown');
  delay(timing.stableMs);
  const stable = before();
  pane = inspectKimiPane(stable);
  if (plain(first) !== plain(stable) || pane.state !== 'idle' || pane.composer) return refusal('pane_changed');
  if (!normalMode()) return refusal('pane_mode_unknown');
  // Everything after this boundary is uncertain unless native acceptance is observed.
  core.sendText(agent, text);
  delay(timing.pasteMs);
  const pasted = before();
  const input = inspectKimiPane(pasted);
  const normalize = value => value.replace(/\s+/g, '');
  const ownComposer = value => value === text || normalize(value) === normalize(text) ||
    /^\[paste #\d+(?: (?:\+\d+ lines|\d+ chars))?\]$/.test(value) ||
    (normalize(value).length >= 64 && normalize(text).startsWith(normalize(value).replace(/[…]+$/, '')));
  if (input.state !== 'idle' || !input.composer || !ownComposer(input.composer)) return uncertain('unconfirmed_paste');
  if (!normalMode()) return uncertain('pane_changed');
  core.sendKey(agent, 'enter');
  for (let elapsed = 0; elapsed <= timing.confirmMs; elapsed += timing.pollMs) {
    const after = before();
    const accepted = inspectKimiPane(after);
    if (accepted.state === 'busy') return {sent: true, phase: 'confirmed'};
    if (accepted.state === 'idle' && accepted.composer === '' && plain(after) !== plain(first)) {
      const echo = normalize(text).slice(0, 64);
      if ((echo.length >= 16 && normalize(plain(after)).includes(echo)) ||
          (first.includes('No session yet') && !after.includes('No session yet'))) {
        return {sent: true, phase: 'confirmed'};
      }
    }
    if (elapsed < timing.confirmMs) delay(timing.pollMs);
  }
  return uncertain('unconfirmed');
}

module.exports = {plain, inspectKimiPane, isNormalPane, sendKimiWhenIdle};
