# Show profile (`show.json`)

The engine makes videos of any kind: a satire with invented people, a cooking show, a montage with
nobody in it, a series with a talking robot. It holds no show's rules of its own. Everything one
show needs that the engine does not know lives in that show's **show profile**, a JSON file with
schema `hfvg.show/1`, loaded and validated by `hfvg/show_profile.py`.

A new show needs its own data and nothing else: a `show.json` next to its `shots.json`,
`prompt_kit.json` and beatmap, and no code change. `tests/fixtures/shows/human_satire/` is a
complete example (two invented candidates, a moderator, an audience, a prop), and
`tests/test_show_profile_all_human.py` runs it through every stage that reads a profile.

## Where a profile comes from

For an episode, first match wins (`resolve_show_profile`):

| Order | Source | `source` value |
|---|---|---|
| 1 | `<EPISODES_DIR>/<episode>/show.json` | `episode` |
| 2 | `<EPISODES_DIR>/<episode>/show_profile_pin.json`: a pin to the **legacy adapter** ([Pins](#pins)) | `legacy-adapter` |
| 3 | the file named by `HFVG_SHOW_PROFILE_PATH` (one profile for every episode without its own) | `env` |
| 4 | the neutral default profile, whatever else the episode's folder holds | `default` |

Loading reads files, so it happens in activities and the API only, never in Temporal workflow code
(running workflows replay the same way whatever profile a show has). A `show.json` that does not load
fails closed: the preflight refuses the episode and lists every problem; a judge that cannot read the
profile sends the shot to a person (NEEDS_REVIEW), it never passes it.

What an episode gets is readable without opening files:

- `GET /api/episodes/{id}/show-profile` (members): source, digest (sha256 of the canonical JSON),
  body presets, shot flags, identity profile ids;
- `GET /api/cast/body-presets?episode_id=`: the body choices of the Cast panel;
- the preflight reports the source and digest with its other checks.

## Keys

Every key is optional except `schema`. Unknown keys and wrong types are refused, all problems of a
file in one list.

| Key | What it holds | Read by |
|---|---|---|
| `schema` | `"hfvg.show/1"` | loader |
| `name` | a label for people | API, logs |
| `body_presets` | `{id: {label, frame, head, aspects, placeholder}}`: extra body types for character sheets (full-body framing, head-sheet framing, allowed aspect ratios, placeholder size `[w, h]`), next to the built-in `humanoid`, `four_legged` and `other` | `hfvg/cast_sheets.py`, Cast panel |
| `sheet.lead` | the sentence every text-mode master sheet prompt starts with (default `Character design reference.`) | `hfvg/cast_sheets.py` |
| `sheet.place`, `sheet.outfit` | how the sheet of a place and of an outfit of the cast library is made (docs/CAST.md, Places and outfits): `lead` (the first sentence of a sheet drawn from the description), `views` (2 to 6 `{id, label, text, aspects}`; the first is the main view, made as options and picked, the others are made from it; `id` is lowercase letters, digits and `_`, at most 24 characters; `text` is the sentence the view's prompt carries, under 300 characters; `aspects` are among `1:1`, `2:3`, `3:2`, `3:4`, `4:3`, `9:16`, `16:9`, the first the model takes is used) and `placeholder` (`[w, h]` of a dry-run stand-in, 256 to 2048). A kind the show leaves out gets the neutral sheet: a place's wide, medium, detail and another-time-of-day views (`Location design reference.`), an outfit's front, back and detail, shown without a wearer (`Wardrobe design reference.`) | `hfvg/cast_sheets.py`, `hfvg/cast_plan.py`, Cast panel |
| `cast` | `{slug: {role, tags, body, identity_profile}}`: show data about cast-library slugs (the characters themselves stay in the cast library, docs/CAST.md) | lint `role` predicates, identity gate |
| `identity_profiles` | `{id: {name, label, signs, apparel, hint_signs, state_key, state_features, min_height_fraction, presence, presence_note}}`: the rules the identity judge scores a character by (`signs`: sign -> what the judge compares). A locked character whose `cast` entry names one is judged with it; others use the generic profile | `hfvg/qc/identity.py` |
| `judges.style_note` | one sentence about the show's look, appended to the headcount and identity judges' instructions and part of their cache key; empty by default (instructions unchanged) | `hfvg/qc/vision_counter.py`, `hfvg/qc/identity.py` |
| `flag_figures` | `[{flag, figure_id, name, description}]`: a shot flag that adds one figure to the headcount outside `count` (the figure id starts with `_`; the flag must be one of `shot_flags`) | `hfvg/qc/headcount.py` (`register_flag_figures`) |
| `shot_flags` | `[{key, meta, type, declared_meta, default, top_level}]`: `shots.json` keys copied into the plan's `shot_meta.flags.<meta>` (bool, str or int); a recompose may change only declared flags | `hfvg/shot_data.py`, recompose route |
| `beatmap` | `character_codes` (`{code: {slug, role, key, absent}}`; `key` and `absent`: the shot key a role is written to, and its value when the code is not in the row) and `role_prefix`: what a beatmap's character codes stand for | `hfvg/episode_parser.py` |
| `lint` | `count_clause {template, required}`, `realtime_pattern`, `locked_camera_clause`, `forbidden_phrases`, `banned_words` (+ `banned_words_message`), `content_policy_terms`, `forbid_bare_waves`, `required_clauses`, `forbid_near`, `continuity_locks` | `hfvg/prompt_lint.py` |
| `playbook` | `rules` (types `role_exclusion`, `pose_words`, `world_refs`, each with its own parameters and message templates) and `hard` (rule ids that refuse a live submit) | `hfvg/playbook.py`, `hfvg/moderation_lint.py` |
| `motion_suggestions` | `[{subject, suggestions, tag_match}]`: ambient motion suggested for shots naming a subject | `hfvg/qc/prompt_validation.py` |
| `plate.scale_reference` | the role whose height is the unit of a composited start plate | `hfvg/plate_composite.py` |
| `gates.policy_file` | a gate policy file in the show's folder: the preflight refuses one that is missing or invalid and the show-profile route reports which policy the show gets; the workflow's gate lookup still uses the deployment's policy ([GATE-POLICY.md](GATE-POLICY.md)) | `hfvg/show_profile.py`, preflight, API |
| `policy.real_people` | `"refuse"`, the only value (below) | loader, preflight |

### Conditions (`when`)

Lint clauses, near-word rules and continuity locks apply when their `when` matches the shot:
`{"always": true}`, `{"flag": "<meta>"}` (with an optional `"default"` for shots that do not set it),
`{"characters_any": [...]}`, `{"count_gt": n}`, `{"tag": "..."}`, `{"role": "..."}` (a role of the
shot's cast entries), combined with `{"all": [...]}`, `{"any": [...]}` and `{"not": {...}}`.

### Messages

Each rule carries its own message template (`{text}`, `{word}`, `{subject}`, `{sentence}`, `{id}`,
`{shot_id}` as the rule offers them), so a show's lint and playbook speak its own words. Without one
a rule uses a neutral default (`missing required clause {id!r}: {text!r}`, `word {word!r} near
{subject!r}: {sentence!r}`, `banned word: {word!r}`).

## A show with no animals

The smallest useful profile names the show and says what its prompts must carry:

```json
{
  "schema": "hfvg.show/1",
  "name": "Kitchen Hour",
  "lint": {
    "count_clause": {"template": "{n} cooks in frame.", "required": true},
    "required_clauses": [
      {"id": "hands_clean", "text": "Hands stay clean and dry.", "when": {"count_gt": 0}}
    ],
    "banned_words": ["logo"]
  },
  "policy": {"real_people": "refuse"}
}
```

Its cooks are ordinary cast-library characters (`shots.json` `cast`); the headcount counts them by
id, the identity gate judges their locked looks with the generic signs (or an `identity_profiles`
entry the show adds), and nothing in its messages or judge requests is about anything it did not
declare. A montage with nobody in it needs only `{"schema": "hfvg.show/1", "name": "..."}`: every
other key takes the neutral default (content-policy terms, the clip motion rules, no clause to
require, no shot flag or flag figure, the neutral sheet lead, the neutral place and outfit sheets).

An episode package with no `show.json` and no pin (and no `HFVG_SHOW_PROFILE_PATH` on the
deployment) gets the neutral default, whatever `prompt_kit.json` or `shots.json` it has. A show that
wants rules of its own ships a `show.json`. A `prompt_kit.json` with its own `"lint"` object needs
one too (its rules go in the `show.json`'s `lint`), or a pin: without either, the prompt lint
refuses the episode before any spend and says which. A deployment-wide kit named by
`PROMPT_LINT_KIT_PATH` is still compiled as before; it no longer chooses the episode's profile.

## The legacy adapter (the first series)

Episodes recorded before show profiles have no `show.json`; the legacy adapter
(`hfvg/compat/legacy_show.py`) reads their `prompt_kit.json` and `shots.json` exactly as the code
did before. Only a pin selects it ([Pins](#pins)). `examples/first-series/show.json` is the
adapter's profile written out, the readable
specification of that series as data (its host's identity profile, its `duck` flag figure, its
`duck_present` and `antler_character` shot flags, its lint and playbook rules, its plate scale
reference); a test keeps the two equal. The goldens under `tests/fixtures/legacy_golden/` pin every
surface the adapter feeds (lint and playbook messages, shot metadata keys, headcount rosters and
reviewer rows, sheet prompts, judge prompts and cache keys) byte for byte.

What the adapter keeps for stored data and older clients, in `hfvg/compat/`:

- `species_counter.py`: the first series' counter interfaces (`AnimalCounter`, `FakeAnimalCounter`,
  `check_shot_animals`, the `set_animal_counter` / `get_animal_counter` names, the reader of
  reviewer rows recorded as `cast` / `duck` / `other`). `hfvg.qc.animal_count` re-exports it for one
  release with a DeprecationWarning;
- `host_identity.py`: that series' host identity gate (formerly `hfvg.qc.duck_identity`);
- `legacy_playbook.py`, `legacy_plate.py`: its playbook validator and plate key spelling.

The reviewer headcount API (`POST /api/episodes/{id}/shots/{shot}/headcount`) takes per-figure
counts, or the older `cast` + `flag_counts` + `other` form; `duck` is accepted for `flag_counts` (the
same value; both with different values are refused). A per-figure count must name exactly the
figures the still's plan declares, the figures the episode's `flag_figures` add included; a
`show.json` that does not load records nothing (409). Stored rows keep the shape they had, so a
rollback reads them. The assembly QC result still carries `animal_results` next to
`headcount_results` (deprecated mirror for recorded workflow histories).

### Pins

A pin is a file in the episode's folder, `show_profile_pin.json`:

```json
{"schema": "hfvg.show-pin/1", "profile": "legacy-adapter", "reason": "why", "pinned_by": "who",
 "pinned_at": "2026-12-01T09:00:00+00:00"}
```

`profile` names the one profile a pin can select, the legacy adapter. A pin that does not validate
fails closed like a `show.json` that does not load, and a `show.json` in the same folder is read
before it. `GET /api/episodes/{id}/show-profile` reports it (`pin`, else `null`).

- `hfvg show-profile show <episode>`: the profile the episode gets, its source, digest and pin;
- `hfvg show-profile pin <episode> --reason "..."`: opt the episode in (audit log `show_profile_pin`);
  refused for an episode with its own `show.json`;
- `hfvg show-profile unpin <episode> --reason "..."`: drop the pin (audit log `show_profile_unpin`);
- `hfvg show-profile pin-started`: the episodes the migration below would pin, read only; `--apply`
  runs the migration now.

Episodes that started a run while an episode without a `show.json` got the legacy adapter keep that
profile: the migration `2026-12-show-profile-pins-v1` pins each episode that has budget lines (a run
was started), no `show.json`, no pin, and a `prompt_kit.json` or a `shots.json` (or the
`SHOTS_JSON_PATH` / `PROMPT_LINT_KIT_PATH` overrides), unless `HFVG_SHOW_PROFILE_PATH` is set. The
API and the worker run it at start, the worker before it polls Temporal. It runs once; when a pin
cannot be written it is not recorded and runs again at the next start. Running workflows replay the
same either way (profiles are read in activities, whose results are in the history); the pin keeps
the activities an in-flight run has still to run on the profile the run started with
(`tests/test_show_profile_pin_replay.py`).

Before deploying a worker, replay the histories of the runs still open on the live server with the
code to be deployed, and deploy only when every one replays:

```bash
temporal workflow list --query 'ExecutionStatus="Running"'
temporal workflow show --workflow-id <id> --output json > histories/<id>.json
python scripts/replay_histories.py histories/*.json    # exit 0: every history replays
```

## Real people

`policy.real_people` records a show's stance and has one value, `"refuse"`: shows use invented
characters only (docs/CONTENT-POLICY.md). There is no allow mode. The world, story and draft
prompts turn real people into originals, the cast store takes an uploaded likeness only with a
consent attestation, the `satire-sketch` card blocks real-person likeness, and a video model refuses
reference images of real faces. A mode for consented real figures would be a separate decision of
the product owner and a separate change.

## Keeping the engine free of show words

`tests/test_core_has_no_show_vocabulary.py` scans `hfvg/`, `api/` and the web app's source (code,
comments and file names) for species and first-series words. A hit passes only through an entry of
`tests/show_vocabulary_allowlist.json` with a reason and a `remove_by` date: the compatibility
layer, the deprecated module name, the optional archetype catalogue (cards tagged
`catalogue: "animal-pack"`), two motion-QC word lists and the replay-pinned recompose validator.
The test also proves it can fail (a planted word) and that the neutral default (with its place and
outfit sheets and their prompts) and the all-human fixture (with its place and outfit) are free of
those words.
