import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DEFAULT_STOP_PERCENT, episodeLimitsDisplay, formatLimit, stopPercent } from './episode-limits.mjs';

const server = (value, serverDefault = value) => ({ value, source: 'server', server_default: serverDefault });
const own = (value, serverDefault) => ({ value, source: 'episode', server_default: serverDefault });

const defaults = {
  episode_cap_usd: server('60.00'),
  stop_percent: server(80),
  round_cap_usd: server('10.00'),
  max_shot_retries: server(1),
  max_paid_retries_per_shot_per_round: server(1),
};

test('limit values read as dollars, a percent or a count', () => {
  assert.equal(formatLimit('episode_cap_usd', '160.00'), '$160.00');
  assert.equal(formatLimit('stop_percent', 94), '94%');
  assert.equal(formatLimit('max_shot_retries', 0), '0');
  assert.equal(formatLimit('round_cap_usd', null), 'n/a');
});

test('the stop percent is the API value, else the backend default', () => {
  assert.equal(stopPercent({ stop_percent: 94 }), 94);
  assert.equal(stopPercent({}), DEFAULT_STOP_PERCENT);
  assert.equal(stopPercent(null), 80);
});

test('an episode on the server defaults shows its round and retry limits and no own limits', () => {
  const d = episodeLimitsDisplay({ limits: defaults, line_caps_usd: { L1_refs: { value: '4.00', source: 'default' } } });
  assert.equal(d.summary, 'Round cap: $10.00 • Picture redos per shot: 1 • Paid retries per shot per round: 1');
  assert.equal(d.own, null);
});

test("an episode's own limits are listed with the server default each one replaces", () => {
  const d = episodeLimitsDisplay({
    limits: { ...defaults, episode_cap_usd: own('160.00', '60.00'), stop_percent: own(94, 80), max_shot_retries: own(4, 1) },
    line_caps_usd: {
      L4_video: { value: '118.40', source: 'episode' },
      L1_refs: { value: '8.00', source: 'episode' },
      L2_stills: { value: '6.00', source: 'policy' },
    },
  });
  assert.equal(d.summary, 'Round cap: $10.00 • Picture redos per shot: 4 • Paid retries per shot per round: 1');
  assert.equal(d.own, "This episode's own limits: episode cap $160.00 (server $60.00) • stop 94% (server 80%) • "
    + 'picture redos per shot 4 (server 1) • L1_refs cap $8.00 • L4_video cap $118.40');
});

test('no limits in the response: nothing to show', () => {
  for (const limits of [null, undefined, {}, { limits: null }]) {
    assert.deepEqual(episodeLimitsDisplay(limits), { summary: null, own: null });
  }
});
