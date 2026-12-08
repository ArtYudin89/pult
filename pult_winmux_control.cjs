'use strict';

const {createHash} = require('node:crypto');
const fs = require('node:fs');
const {createRequire} = require('node:module');
const {pathToFileURL} = require('node:url');

const baseSha = '5bd299476d20d7b6bbabe87b20f5cdcc8a1b0cfc3c5e79c35056b511f3e2d2c8';

// Keep the packaged Reeves client intact. Run a derived daemon from the
// fixed Winmux source and preserve every existing command.
function guardedSource(source, resolveModule) {
  if (createHash('sha256').update(source).digest('hex') !== baseSha) {
    throw new Error('winmux_source_changed');
  }
  function replace(original, updated) {
    if (source.split(original).length !== 2) throw new Error('winmux_patch_anchor');
    source = source.replace(original, () => updated);
  }
  replace('import { createHash } from "crypto";', 'import { createHash, createHmac } from "crypto";');
  replace('from "@xterm/headless"', 'from ' + JSON.stringify(resolveModule('@xterm/headless')));
  replace('import("@lydell/node-pty")', 'import(' + JSON.stringify(resolveModule('@lydell/node-pty')) + ')');
  replace('ring: "", exited: false };', 'ring: "", exited: false, screenRevision: 0, pendingOutput: 0 };');
  // The pinned Winmux does not have a CLI copy mode. Report it explicitly
  // so existing Kimi delivery continues to check the pane mode.
  replace('  "pane_pid",\n  "pane_current_command"', '  "pane_pid",\n  "pane_in_mode",\n  "pane_current_command"');
  replace('    pane_pid: pane?.pid ?? 0,', '    pane_pid: pane?.pid ?? 0,\n    pane_in_mode: pane ? 0 : "",');
  replace('pane.term.write(data, () => {\n  });', `pane.screenRevision++;
  pane.pendingOutput++;
  pane.term.write(data, () => { pane.pendingOutput--; });`);
  replace('      pane.pty.write(data);', '      writePaneInput(pane, data);');
  replace('      pane.pty.write(content);', '      writePaneInput(pane, content);');
  replace('pane.pty.write(Buffer.from(f.d, "base64").toString("utf8"));',
    'writePaneInput(pane, Buffer.from(f.d, "base64").toString("utf8"));');
  replace('      pane.pty.resize(f.cols, f.rows);', '      pane.screenRevision++;\n      pane.pty.resize(f.cols, f.rows);');
  replace('async function capturePaneText(pane, opts)', 'function capturePaneText(pane, opts)');
  replace('async function handle(argv, req) {', `function writePaneInput(pane, data) {
  pane.screenRevision++;
  pane.pty.write(data);
}
function screenReceipt(pane) {
  const view = capturePaneText(pane, {alt: false, count: null}).stdout.trimEnd();
  const sha = createHmac("sha256", token)
    .update(JSON.stringify([pane.id, pane.pid, pane.screenRevision, view]))
    .digest("hex");
  return {view, sha};
}
const nativeKeys = Object.freeze({
  enter: "\\r", escape: "\\x1b", up: "\\x1b[A", down: "\\x1b[B",
  right: "\\x1b[C", left: "\\x1b[D", tab: "\\t", space: " ",
});
function nativeScreenControl(kind, stdin) {
  const refusal = {code: 78, stdout: "", stderr: "native_screen_stale_or_unavailable"};
  if (typeof stdin !== "string" || stdin.length > 1800) return refusal;
  let query;
  try { query = JSON.parse(stdin); } catch { return refusal; }
  if (!query || !Number.isSafeInteger(query.pid) || typeof query.pane !== "string" ||
      typeof query.group !== "string" || typeof query.window !== "string") return refusal;
  const group = liveSession(query.group);
  const pane = panes.get(query.pane);
  if (!group || !pane || pane.exited || pane.pid !== query.pid || pane.pendingOutput !== 0 ||
      !group.windows.some(row => row.id === query.window && row.paneId === query.pane)) return refusal;
  const receipt = screenReceipt(pane);
  if (kind === "pult-native-screen") {
    return {code: 0, stdout: JSON.stringify(receipt) + "\\n", stderr: ""};
  }
  if (receipt.sha !== query.sha || !Object.hasOwn(nativeKeys, query.key)) return refusal;
  // No asynchronous operation between checking the rendered revision and
  // enqueuing the key into this exact PTY. The input invalidates the receipt.
  writePaneInput(pane, nativeKeys[query.key]);
  return {code: 0, stdout: "", stderr: ""};
}
async function handle(argv, req) {`);
  replace('    case "send-keys": {', `    case "pult-native-screen":
    case "pult-native-key":
      return nativeScreenControl(command, req.stdin);
    case "send-keys": {`);
  replace('const wantsStdin = argv[0] === "load-buffer";',
    'const wantsStdin = ["load-buffer", "pult-native-screen", "pult-native-key"].includes(argv[0]);');
  return source;
}

function prepare(sourceFile, destination) {
  const resolveModule = name => pathToFileURL(createRequire(sourceFile).resolve(name)).href;
  const source = guardedSource(fs.readFileSync(sourceFile, 'utf8'), resolveModule);
  try {
    fs.writeFileSync(destination, source, {flag: 'wx'});
  } catch (error) {
    if (error.code !== 'EEXIST' || fs.readFileSync(destination, 'utf8') !== source) throw error;
  }
}

module.exports = {prepare};
if (require.main === module) {
  try {
    prepare(process.argv[2], process.argv[3]);
  } catch (error) {
    process.stderr.write('Could not prepare the pinned Winmux control transport.\n');
    process.exitCode = 1;
  }
}
