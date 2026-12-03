# Per-episode budget and retry limits

The budget and retry env values (`EPISODE_CAP_USD`, `EPISODE_STOP_PERCENT`, `ROUND_CAP_USD`,
`MAX_SHOT_RETRIES`, `MAX_PAID_RETRIES_PER_SHOT_PER_ROUND`) are every episode's **defaults**. An episode
that needs other limits gets its own values as episode data: an admin sets them, with a reason, and
every other episode keeps the defaults. Raising the env for one episode raises it for all of them;
use an episode setting instead.

The setting is a row of the studio DB (`episode_limits`, keyed by the episode id) next to the
episode's budget lines, with who set it, why and when; every change is kept in
`episode_limit_changes`. No code, config or policy names an episode.

## What an episode can set

| Name | Default (env) | Bounds |
|---|---|---|
| `episode_cap_usd` | `EPISODE_CAP_USD` (60.00) | the episode cap: a reservation past it raises |
| `stop_percent` | `EPISODE_STOP_PERCENT` (80) | the episode stop, each budget line's stop and each review round's stop |
| `round_cap_usd` | `ROUND_CAP_USD` (10.00) | each review round (G2 stills, G3 clips, audio, G3 recompose) |
| `max_shot_retries` | `MAX_SHOT_RETRIES` (1) | still retries per shot (`retry_shot`) |
| `max_paid_retries_per_shot_per_round` | `MAX_PAID_RETRIES_PER_SHOT_PER_ROUND` (1) | paid retries per shot per review round (still and clip retries, moderation resubmits) |
| `line_caps_usd` | the gate policy's lines for the episode, else the defaults ($4 / $8 / $16 / $16) | the episode's Higgsfield lines (`L1_refs`, `L2_drafts`, `L3_final_stills`, `L4_video`, other `L<n>_<name>` lines) |

USD values are decimal strings (`"160.00"`), the stop percent a whole number from 1 to 100, the
retry limits whole numbers from 0 to 20. A limit the episode does not set follows the default.

**Not settable per episode** (server-wide, never relaxed by an episode setting):

- the GC.01 balance gate: a live paid job needs a recent manual balance, and the balance left after
  every hold must stay above `GC01_HEADROOM_USD`. All episodes draw on one Higgsfield account;
- the G1 estimates guard: an episode with unavailable provider estimates still needs the owner's
  `override_unavailable_estimates` at G1;
- the revision reserve (`L7_revision`, `REVISION_RESERVE_USD`);
- the ElevenLabs and QC judge lines keep their policy or default caps (with the episode's stop percent).

Per-account limits are not implemented: give each of the account's episodes its own setting.

## Show, set and clear

```bash
hfvg budget limits <episode_id>                     # every limit, its value and its source
hfvg budget limits <episode_id> --history           # plus the changes to the setting
hfvg budget limits <episode_id> \
    --set episode_cap_usd=100.00 --set stop_percent=90 --set max_paid_retries_per_shot_per_round=2 \
    --line-cap L4_video=60.00 --reason "<who approved it, and why>" --dry-run
hfvg budget limits <episode_id> --clear max_shot_retries --line-cap L4_video=none --reason "<why>"
```

The CLI uses `DATABASE_PATH`. The API does the same:

- `GET /api/budget/<episode_id>/limits` (member or admin; `?history=true` adds the changes): every
  limit as `{"value", "source", "server_default"}` with `source` `episode` (its own setting) or
  `server` (the env default); the line caps with `source` `episode`, `policy` or `default`; the
  resulting `episode_stop_usd`, `round_stop_usd` and `line_caps_total_usd`; the setting itself
  (`episode_setting`, `episode_setting_info`).
- `POST /api/budget/<episode_id>/limits` (admin):
  `{"limits": {"episode_cap_usd": "100.00", "line_caps_usd": {"L4_video": "60.00"}}, "clear": [], "reason": "...", "dry_run": false}`.

A change runs in one transaction and writes nothing when it is refused:

- an unknown name or an invalid value is refused (422; CLI: usage error);
- the Higgsfield line caps must total no more than the episode stop (cap x stop percent), as at
  preflight (409);
- the episode's existing lines move to the caps and stops the new limits give, never below what a
  line already holds (spent + reserved; 409 otherwise). Each move is a `cap_sync` transaction in
  `budget_transactions`, as with `POST /api/budget/<episode_id>/lines/sync`;
- the before/after of the setting goes to `episode_limit_changes`; the API also writes an
  `episode_limits` row to `audit_log`.

Clearing a limit (`clear`, or `null` / `LINE=none` for one line cap) puts it back on the default;
clearing everything deletes the setting. `dry_run` reports the result, including the line moves.

## Where the limits apply

- **Budget ledger**: reservations (episode cap and stop), budget lines (caps and stops, created by
  `init_episode_budget` and moved by a line sync), review round holds (round cap and stop, paid
  retries per shot), the budget summary and the round status.
- **Preflight**: the episode's line caps against its own cap and stop.
- **Retries**: the API (`POST .../retry`, `POST .../retry-clip`) and `hfvg retry-shot` send the
  episode's own retry limit with the `retry_shot` / `retry_clip` update; the workflow's update
  validator applies it, else the worker's env value. Without an episode setting the update keeps its
  earlier argument shape. A validator refusal is not recorded in the workflow history and an accepted
  retry replays without reading any limit, so changing a limit never breaks a running episode's
  replay.
- **Moderation resubmits** count against the episode's paid retry limit; a granted recompose clip
  (GAP-73) gets one slot over it.
- **QC judge line**: sized with the episode's stop percent.

The limits are shown with their sources in `GET /api/episodes/<episode_id>/budget` (`stop_percent`,
`limits`), on the episode page's budget card ("This episode's own limits: ...") and in the run
report (JSON `limits`; the markdown "Limits" section, and the "Review rounds" section with the
episode's round cap and paid retry limit).

## Data path: give one episode its own limits, put the env back on the defaults

When the env was raised for one running episode, move those values onto the episode, then return
the env to the defaults (`EPISODE_CAP_USD=60.00`, `EPISODE_STOP_PERCENT=80`, `ROUND_CAP_USD=10.00`,
`MAX_SHOT_RETRIES=1`, `MAX_PAID_RETRIES_PER_SHOT_PER_ROUND=1`). There is no schema migration to run:
`episode_limits` and `episode_limit_changes` are new tables that the budget ledger creates on first
use (`BudgetLedger.init_db`, `CREATE TABLE IF NOT EXISTS`; reading before then finds no setting),
and an episode without a row runs on the env exactly as before. No hand edits of the database are
needed or wanted.

1. Deploy this version to the API and every worker, and stop workers on older code (the API sends
   the episode's retry limits, the worker's activities read the setting). Leave the env as it is.
2. Read what the episode runs under now: `hfvg budget limits <episode_id>` (all `server` while the
   env is raised) and its lines (`GET /api/episodes/<episode_id>/budget`). If the gate policy has
   per-episode line caps for it (`budgets.<episode_id>`, `budgets.usd.<episode_id>_lines_app_usd`)
   and that policy is going to be replaced, carry those caps over with `--line-cap`.
3. Dry run the setting with the values the episode needs:

   ```bash
   hfvg budget limits <episode_id> --set episode_cap_usd=<cap> --set stop_percent=<percent> \
       --set round_cap_usd=<round cap> --set max_shot_retries=<n> \
       --set max_paid_retries_per_shot_per_round=<n> --line-cap <line>=<usd> \
       --reason "<who approved it, and why>" --dry-run
   ```

   With the same values the episode already runs under, `lines.changed` is empty. A refusal names
   the line or the total that does not fit.
4. Run it without `--dry-run` (or `POST /api/budget/<episode_id>/limits`). Every limit it sets now
   shows `source: episode`.
5. Put the env back on the defaults (leave `LEGACY_MAX_SHOT_RETRIES` unset) and restart the API and
   the workers.
6. Check again: the episode keeps its values (`source: episode`) and its lines; every other episode
   shows the defaults. Any other episode that relied on the raised env (its line caps total more
   than the default stop, `hfvg budget limits <episode_id>` shows `line_caps_total_usd` above
   `episode_stop_usd`) needs its own setting too: preflight and a line sync refuse it otherwise.
