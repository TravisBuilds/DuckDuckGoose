/**
 * The budget and retry limits an episode runs under, for the budget card.
 *
 * GET /api/episodes/{id}/budget reports `stop_percent` and `limits`: every limit with its value, its
 * source (`episode`: the episode's own setting; `server`: the env default) and the server default, and
 * the line caps with theirs (`episode`, `policy` or `default`). Values come as the API sends them: USD
 * as decimal strings ("160.00"), the stop as a whole percent, retries as counts.
 */

/** Backend default stop percent (hfvg/budget.py DEFAULT_STOP_PERCENT), for a response without one. */
export const DEFAULT_STOP_PERCENT = 80;

const LABELS = {
  episode_cap_usd: 'episode cap',
  stop_percent: 'stop',
  round_cap_usd: 'round cap',
  max_shot_retries: 'picture redos per shot',
  max_paid_retries_per_shot_per_round: 'paid retries per shot per round',
};

const SUMMARY = ['round_cap_usd', 'max_shot_retries', 'max_paid_retries_per_shot_per_round'];

/** "$160.00", "94%" or "4": one limit value as the API reports it ("n/a" when missing). */
export function formatLimit(name, value) {
  if (value === null || value === undefined || value === '') return 'n/a';
  if (name.endsWith('_usd')) return `$${value}`;
  if (name === 'stop_percent') return `${value}%`;
  return String(value);
}

/** The episode's stop percent: the API's, else the backend default. */
export function stopPercent(budget) {
  return typeof budget?.stop_percent === 'number' ? budget.stop_percent : DEFAULT_STOP_PERCENT;
}

const sentence = (text) => text.charAt(0).toUpperCase() + text.slice(1);

/**
 * Lines for the budget card: `summary` (round cap and retry limits) and `own` (the limits this episode
 * sets for itself, each with the server default it replaces). Each is null when there is nothing to say.
 */
export function episodeLimitsDisplay(limits) {
  const all = limits?.limits;
  if (!all || typeof all !== 'object') return { summary: null, own: null };
  const summary = SUMMARY.filter((name) => all[name])
    .map((name) => `${sentence(LABELS[name])}: ${formatLimit(name, all[name].value)}`)
    .join(' • ');
  const own = Object.entries(all)
    .filter(([, limit]) => limit?.source === 'episode')
    .map(([name, limit]) => `${LABELS[name] ?? name} ${formatLimit(name, limit.value)} (server ${formatLimit(name, limit.server_default)})`);
  const lineCaps = Object.entries(limits.line_caps_usd ?? {})
    .filter(([, cap]) => cap?.source === 'episode')
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([line, cap]) => `${line} cap ${formatLimit('cap_usd', cap.value)}`);
  const parts = [...own, ...lineCaps];
  return {
    summary: summary || null,
    own: parts.length ? `This episode's own limits: ${parts.join(' • ')}` : null,
  };
}
