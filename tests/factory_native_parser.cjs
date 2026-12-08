/* The reduced rows were independently read from Droid 1.12.1, 14 Nov 2026. */
'use strict';
const assert = require('assert/strict');
const { parseScreen } = require('../pult_factory_usage.cjs');
const visible = [
  'Usage & Limits', '● You are using Standard Usage.', '◉ Standard | ○ Droid Core | ○ Extra Usage',
  '│ 5-hour   0%        Use Droid to start │',
  '│ Weekly   34%       ↻ 5 days │',
  '│ Monthly  17%       ↻ 28 days │'
].join('\n');
const parsed = parseScreen(visible, '2026-11-14T12:46:39.346Z');
assert.deepEqual(parsed.windows.map(row => row.used_percent), [0, 34, 17]);
assert.equal(parsed.windows[1].reset_text, '5 days');
assert.equal(parsed.model_turns, 0);
for (const bad of [
  visible.replace('◉ Standard', '○ Standard'),
  visible.replace('Weekly   34%', 'Weekly   134%'),
  visible.replace('Monthly  17%', 'Weekly  17%'),
  visible.replace('Weekly   34%', 'Weekly   ?%'),
  visible.replace('You are using Standard Usage.', 'You are using Extra Usage.')
]) assert.throws(() => parseScreen(bad, parsed.fetched_at));
console.log('Factory native parser: 6 cases passed; no CLI or model was launched.');
