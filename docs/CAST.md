# Cast Library and Character Sheets

Recurring characters drift: without shared references, every still is a fresh guess and the same
character looks like a different person from shot to shot. The cast library keeps each character's
description and reference pictures in one place. Approved character sheets are locked. Shots name who
is in frame, and planning feeds those references and descriptions into every still with that character.

For the creator-facing steps (upload a picture, lock a sheet, put people in shots) see
[CAST-HOWTO.md](CAST-HOWTO.md). The library also keeps places (locations and sets) and outfits
(wardrobe) with their own sheets, picked, locked and versioned like a character's: see
[Places and outfits](#places-and-outfits). Props and places with reference photos only (the props
library) and the shot plan editor build on the same library: see [PROPS.md](PROPS.md). A series is
shown in the studio as a Universe, with its profile, saved voices, creation flow and the lock every
episode in it needs before it starts: see [WORLDS.md](WORLDS.md).

| Piece | Code |
|---|---|
| Store: series, characters, places, outfits, versions, images, sheet jobs, audit log | `hfvg/cast_store.py` |
| Migrations `2026-11-cast-library-v1`, `2026-12-reference-sheets-v1` (places and outfits) | `hfvg/migrations.py` |
| Prompt rules: `cast` request, character clause, no-text constraint, lint rule 13, draft cast | `hfvg/cast_prompt.py` |
| Planning: `cast` → refs, ref keys, lineup / grid sheets, `shot_meta` | `hfvg/cast_plan.py` (called by `hfvg/shot_data.py`) |
| Sheet planning (prompts, refs, model checks, placeholders) | `hfvg/cast_sheets.py` |
| Sheet generation (guarded paid path) | `hfvg/activities/cast_sheet.py`, `hfvg/workflows/cast_sheet.py` |
| API routes | `api/cast_routes.py` (registered from `api/main.py`) |
| Web UI | `web/components/CastPanel.tsx` (episode page), `web/app/studio/create/page.tsx` (wizard), `web/lib/cast.mjs` |

## Concepts

- **Library.** An episode in a series uses the series library, which every episode of the series shares.
  An episode without a series has its own library. Nothing else changes for episodes without a cast.
- **Character.** `character_id` (internal), `slug` (the id shots use, unique per library, e.g. `mara`),
  `name`, `role`, `description` (how they look, the same in every shot; up to 600 characters),
  `body_type` (`humanoid`, `four_legged`, `other` or a body preset of the episode's show; default
  `humanoid`) and `sheet_pose` (optional, up to 200 characters). The last two only frame the
  character's sheet pictures (see
  [Character sheets](#character-sheets)); they are not part of a lock or of any shot prompt.
- **Version.** A character's outfit: `version` (1, 2, ...), `label`, `outfit` (up to 600 characters: it
  goes into still prompts beside the description and never into a clip prompt), `derived_from_version`,
  `sheet_stage` (`none` → `options_ready` → `master_picked` → `turnaround_ready`), `locked`,
  `lock_hash`, `locked_description`. A shot without a version uses the character's default version:
  the first locked version (the main look; an outfit can only derive from a locked, lower version),
  else version 1. Locking an outfit later never changes shots that did not pick it.
- **Images.** Each version has images with a role: `upload` (the creator's reference pictures, one
  marked primary), `master_option` (generated look options), `master` (the picked look),
  `turnaround_front`, `turnaround_three_quarter`, `turnaround_side`, `turnaround_back`, `head_sheet`.
  Generated images replaced by a newer try are kept as `discarded` rows; files are never overwritten.
- **Places and outfits.** Entries of the same library with a `kind` (`place` or `outfit`): the same
  versions, images, sheet steps and locks, with the views their show lists instead of a turnaround
  ([Places and outfits](#places-and-outfits)). An entry without a kind is a character.

## Reference uploads

`POST /api/episodes/{id}/cast/{character_id}/versions/{version}/images` (multipart):

| Field | Meaning |
|---|---|
| `image_file` | PNG, JPG or WebP |
| `rights` | Required: `original` (the creator made it) or `owned` (the creator owns the rights to use it) |
| `depicts_real_person` | `true` when the picture shows a real person |
| `likeness_consent` | Required `true` when it shows a real person: that person agreed to their likeness being used (the wizard's `likeness_consent` gate, `hfvg.genre_presets.Gate.LIKENESS_CONSENT`) |
| `note`, `primary` | Optional note; make this the version's primary picture |

Checks, in order: a body over `CAST_UPLOAD_MAX_BYTES` (default 15 MiB) gets **413** before the form is
parsed (`CastUploadLimit` middleware: Content-Length first, then the body is counted as it arrives).
Then the rights answers (**400** without them), a real decode with Pillow (format from the file's
content, not its name or content type), at least `CAST_MIN_IMAGE_PX` (default 128) px on each side, at
most 40 MP, at most 12 uploads per version. A picture whose short side is under `REF_MIN_SHORT_SIDE`
(default 512) is kept as uploaded with a `size_note` ("Small image, we'll sharpen it up."; under 256 px
the note asks for a bigger one), and the copy a model gets is upscaled with Lanczos
(`hfvg/image_normalize.py`). Identical bytes in the same version are de-duplicated by
sha256 (the existing picture is returned with `duplicate: true`). A locked version refuses uploads
(**409**). Every upload, delete, sheet step, lock and series change is written to `cast_audit_log`
with the actor and the attestation.

Files live under `CAST_STORAGE_DIR` (default `<DATA_DIR>/cast`):

```
<cast root>/
├── images/<sha[:2]>/<sha256>.<ext>   # uploads and sheet images, written once (mode 0640)
├── thumbs/<sha256>.jpg               # 384 px previews for the Cast panel
└── composites/<sha256>.png (+ .json) # lineup and grid sheets built by planning, with their sources
```

Nothing serves this directory statically. `GET /api/cast/images/{image_id}` and `.../thumb` stream
files to signed-in studio users only (`Cache-Control: private`).

## Who is in each shot (`shots.json`)

```json
{"id": "S03", "prompt": "...", "cast": ["mara", {"character": "pip", "version": 2}], "allow_text": false}
```

- `cast`: up to 6 entries, a slug or `{character, version}`. The Cast panel's "Who is in each shot"
  writes this (`POST /api/episodes/{id}/cast/shots`), and so does the create wizard. An entry may also
  name the outfit the character wears in the shot: `{"character": "mara", "outfit": "rain-jacket"}`
  (optionally with `outfit_version`; [Places and outfits](#in-a-shot)).
- `allow_text` (optional): `true` lets this shot's stills contain words (a sign, a title card), and
  `false` forbids them even when the kit allows text.
- `prompt_kit.json` `text_policy` (optional): `"no_text"` or `"allow_text"`. Draft-from-idea kits are
  written with `"no_text"`.

The text policy of a shot is its `allow_text`, then the kit's `text_policy`, and with neither a shot
with a cast gets `no_text`. Shots without a cast in kits without a `text_policy` carry neither key,
so their prompts, lint and refs are exactly as before. Explicit `ref_keys` and `refs.json` keep
working and come first.

## Planning (`hfvg/cast_plan.py`)

Planning runs where `shots.json` is planned: in the run's parse activity (`load_shot_plans`, so the
result is recorded in workflow history), in the API's preflight / start checks, and in the Cast
panel's preview. For each shot with a cast:

1. **Identity refs** per character: the locked sheet of the version (master, head sheet, 3/4, side,
   back, front), or before a lock its uploads (primary first). A live run never uses dry-run
   placeholder images.
2. **Lineup.** With two or more characters in frame, a lineup image (each character's first ref side
   by side) leads, so the model sees who is who.
3. **Room.** The still model's `max_refs` from `hfvg/data/model_caps.json` (lowered by
   `MODEL_MAX_REFS_JSON` if set), minus 1 reserved slot for the start still or anchor that
   `hfvg/still_refs.py` adds, minus the shot's own refs. When the cast refs do not fit, the last slot
   becomes **one grid sheet** of everything left: nothing is dropped silently, and the plan notes say
   what was merged. A shot's place, worn outfits and props share this room, after the characters'
   identity refs ([Reference priority](#reference-priority)).
4. **Keys.** `cast:img:<sha256>.<ext>` and `cast:comp:<sha256>` resolve from the key alone, so they
   need no `refs.json` entry and the G2 re-check finds them.
5. **Prompt facts.** `shot_meta.cast` holds each character's id, version and locked description
   clause, and `shot_meta.text_policy` holds the policy.

Errors refuse the run, dry or live, like a `refs.json` mismatch: an unknown character, a missing
version, or a locked sheet whose lock hash or files no longer match (`verify_lock`). They appear in
preflight (`cast_errors`), in the shots upload response (`cast_problems`) and in the Cast panel. The
preflight checks the cast only for a caller who may see it ([Who may do what](#who-may-do-what)):
for anyone else it answers `cast_hidden: true` and no `cast_errors`, and the start still refuses a
bad cast.

## Prompts

`submit_still_job_enforced` (dry and live) appends, after the continuity locks and before the
prompt lint:

- once, `"Characters in frame, each exactly as described and as in the reference images:"`, then per
  character in frame `"<Name>: <description>; outfit: <outfit>."` (the locked description for a
  locked version);
- under `no_text`: `"No text, no captions, no speech bubbles, no lettering."`.

Injection is idempotent. Lint rule 13 (`hfvg/prompt_lint.py`, still prompts only) requires both and
names prompt phrases that ask for on-image words (`speech bubble`, `caption`, `lettering`,
`reads: "..."`), so a skipped injection or a contradicting prompt is refused live instead of drifting.
The G1 plan previews the same prompts and shows each shot's cast (`preflight.cast`).

## Character sheets

A version's sheet is made in steps, in the Cast panel:

1. **Options.** Either 1–4 front full-body looks from the primary upload (default 2, the upload is
   the identity reference), or 2–4 from the description alone (default 3). A new outfit of a locked
   version makes its options from that version's **locked master**, never from scene stills.
2. **Pick.** One option becomes the master. Picking another clears the turnaround made from the old one.
3. **Turnaround.** Front, three-quarter, side and back full-body views plus a head sheet, each from
   the master.
4. **Approve.** The version is locked: `locked = 1` plus `lock_hash`, a sha256 over the character
   snapshot and the sheet image hashes. A locked version refuses uploads, sheet steps and image
   deletes. Editing the character's description later does not change it: the version keeps the
   `locked_description` it was locked with. Deleting a character with a locked sheet needs an admin
   with `force` and a reason. Before the lock, any step can be rejected and made again. Each try gets
   new job ids, so a paid job id is never reused.

**Body type and pose.** Every full-body picture of a sheet (options and turnaround views) is framed for
the character's `body_type` (`hfvg/cast_sheets.py`, `SHEET_BODIES`), and so is the head sheet:

| `body_type` | Full-body framing | Full-body aspect ratios (first the model takes) |
|---|---|---|
| `humanoid` (default) | head to feet, standing upright, arms slightly away from the body | 2:3, 3:4, 9:16, 1:1 |
| `four_legged` | standing on all four legs, the whole body and all four legs in view | 3:2, 4:3, 16:9, 1:1 |
| `other` | a neutral resting pose natural to the character, the whole character in view | 1:1, 4:3, 3:4, 3:2, 2:3 |

A show adds its own body types in its show profile (`body_presets` in `show.json`,
[SHOW-PROFILE.md](SHOW-PROFILE.md)): each has a label, its full-body framing, its head-sheet framing,
its aspect ratios and the size of its dry-run stand-in picture. A preset with the id of a built-in
body type reframes that type for the show. `GET /api/cast/body-presets?episode_id=<id>` (members)
lists the built-in types and the show's presets with their labels; the Cast panel offers that list
and falls back to the built-in three when it cannot load it. Body type ids are lowercase letters,
digits and `_`, up to 32 characters; a character of an episode library may use its show's presets,
a series library only the built-in types.

A character's `sheet_pose` (for example "seated, hands folded") replaces the body type's
pose: `Full body, the whole figure centered in frame. Pose: <sheet_pose>.` Set them when adding or
editing a character (`POST /cast`, `/cast/with-picture` and `/cast/{character_id}` take `body_type`
and `sheet_pose`; the pose goes through the content-policy check of the other character text). A
change frames the sheet pictures made from then on; pictures already made, and locked versions, keep
what they were made with. A humanoid character without its own pose gets exactly the prompts and
aspect ratios sheets had before body types.

**Sheet lead.** A sheet made from the description alone opens with the show's `sheet.lead`. The
neutral default (a show without show data) is `Character design reference.`; an episode read through
the legacy adapter keeps `Character design reference of an original character.`, so its prompts are
byte-identical to what they were. Options from an upload, a new outfit and the turnaround open with
the same engine text for every show.

### Revising a locked look (admins)

`POST /api/episodes/{id}/cast/{character_id}/versions/{version}/revise-lock` with `description`,
`reason` and optionally `outfit` rewrites the words of a locked version. Its `locked_description`
becomes `"<Name>: <description>; outfit: <outfit>."`, using the character's current name and, without
`outfit`, the version's own outfit. `lock_hash` is then made again over the same sheet pictures. The
revise form in the Cast panel shows for admins only (`can_revise_locks` in the cast view).

- Only an admin may revise (**403** for members, with no `allow_members` on the route). Revising is
  accepted while runs are open. Text is checked against the content policy like any character text.
- A lock that no longer verifies (`verify_lock`: the rows or a sheet file changed) is refused with
  **409**, so a revision never re-blesses a changed sheet. Repeating the current words is refused too.
- The audit log records each revision (`version_lock_revise`, with the reason, the words, outfit and
  lock hash before and after), and the version lists them in `lock_revisions`.
- A revision changes only the words. The sheet pictures, the version number and the shots that use
  the version stay the same; replacing the pictures of the same version is a separate admin step
  ([below](#replacing-the-sheet-pictures-of-a-locked-look-admins)). New plans (preflight, the Cast
  panel, a new run) use the new words. A run keeps the words it planned with until its plans are
  resynced.

**A running episode.** At G2, with no still retry or recompose pending, `POST
/api/episodes/{id}/resync-plans` re-parses the package and takes the revised words: a shot plan
whose `shot_meta` differs only in the words (`clause`) of locked cast entries is accepted. Any other
`shot_meta` change, such as another character, version, name or count, is still refused with 409 and
needs a new G1. Behind the workflow patch `g2-resync-cast-revision-v1` (one marker per update), so a
resync refused before this change stays refused when its history replays. Then:

- Stills made again (retry, redo) inject the revised words and lint against them. The redo and
  recompose pre-checks do the same. A recompose after G2 uses the words in force even when the
  still it starts from was made with the old ones.
- Every still of those shots made with the old words and still waiting at G2 is flagged `old_lock`.
  This includes stills approved or selected before the resync. G2 approval is refused until a person
  decides on the kept still: approve or select it to keep it, or retry or reject it. A later revision
  of the same look flags them again. `GET /shot-states` shows `old_lock` (`characters`, `decided`)
  and `needs_decision`; the run panel says which look changed.
- A kept old still keeps its own plan: selecting it lints it with the words it was made with, and
  its clip is made from it as usual (clip prompts never carry the cast words).
- The resync result lists `cast_revisions` (per shot: character, version, the words before and
  after) and `old_lock_stills`, and the run's `resync_log` keeps both.

Resync right after revising. Until then, a still made again uses the words the run planned with,
while the identity check reads the lock as it is now.

### Replacing the sheet pictures of a locked look (admins)

When the pictures must change too (for example the revised words describe another body), an admin
replaces them on the same version number: reopen, make the new sheet, relock, and in a running
episode resync at G2.

1. **Reopen.** `POST /api/episodes/{id}/cast/{character_id}/versions/{version}/reopen-sheets` with a
   `reason`. The version's sheet pictures (master, turnaround, head sheet) are archived, never
   deleted: their files stay, `file_in_use` stays true and deleting one is refused. Look options left
   over are discarded and `sheet_stage` goes back to `none`. The look stays locked with the same
   `locked_description`, outfit, uploads and `lock_hash`. Refused (409) when the version is not locked,
   its lock does not verify, it is already reopened, or sheet pictures of it are being made.
2. **Make the new sheet.** The sheet steps run again (options, pick, turnaround, reject), through the
   same estimate, approved price and balance gate as any sheet (`sheet/estimate`, `sheet/generate`,
   `sheet/pick`, `sheet/reject`), by whoever may change the cast. Everything else stays locked: the
   words, the outfit, uploads and picture deletes (409).
3. **Relock.** `POST .../relock-sheets` with a `reason`, and `allow_placeholder` only in dry-run (a live
   request with it is refused with 409). The new sheet must be complete with nothing still being
   made, and the archived pictures must still verify. `lock_hash` is made again over the new sheet with
   the same words (`locked_description` does not change). The archived pictures stay archived.

While reopened, the archived sheet is still the look: `identity_images`, `verify_lock`, the planner
(`plan_cast`) and the shots' identity refs use it, never the pictures being made. The cast views show
it as `archived_images`, with `sheet_reopen`, `sheet_reopen_at` and `sheet_reopen_by`. Until a new
sheet picture or option is made, `POST .../cancel-reopen-sheets` with a `reason` puts the archived
pictures back in force, unchanged.

- Only an admin may reopen, relock or cancel (**403** for members, with no `allow_members` on the
  routes). A missing reason is **400**.
- The audit log records `version_sheet_reopen` (reason, lock hash, archived pictures, options
  discarded), `version_sheet_relock` (reason, lock hash and pictures before and after) and
  `version_sheet_reopen_cancel`. Deleting a character keeps the files of its archived pictures.
- In the Cast panel, admins get **Replace the sheet pictures** on a locked look. The sheet steps then
  show the archived sheet still in use and end at **Lock the new sheet** instead of approve.

**A running episode.** A run keeps the identity pictures it planned with. After the relock, at G2,
`POST /api/episodes/{id}/resync-plans` takes the new pictures: a shot whose only structural change is
its cast reference keys (`cast:img:` and `cast:comp:` in `ref_keys`, `refs` and `missing_refs`) is
accepted when the package's own reference keys (`refs.json`) are identical and every cast entry keeps
its character, version and name. A clause-only `shot_meta` change (a revision) may come with it. A
version-number, model, duration or trim change, or a package reference change, is still refused with
409. Behind the workflow patch `g2-resync-cast-sheet-refs-v1` (one marker per update), so a resync
refused before this change stays refused when its history replays. Later stills (retry, redo) send the
new pictures. The resync flags no still and clears no `old_lock` flag; the result lists
`sheet_ref_revisions` (per shot, the fields before and after), and the run's `resync_log` keeps them.

Before the resync, the API builds the lineups and grid sheets the new pictures need
(content-addressed, built once), because the workflow's re-parse has one 30-second attempt. When a
first build still makes the re-parse time out, resync again: what was built stays built.

Sheets use the server's still model (`MODEL_PATH_STILL`, default `xai/grok-imagine-image-2.0`) and only
when `model_caps.json` lists it as routed by the REST provider. `gpt_image_2` (`mcp_only_not_on_api`)
and other models the provider refuses cannot be chosen. A model whose reference limit is too small
for a step is refused with the reason.

### Money: the guarded path

- `POST .../sheet/estimate` asks the provider for each image's price (fail closed: **503** if the provider
  gives none). The panel shows "N pictures, about $X" before anything is made.
- `POST .../sheet/generate` takes `approved_total_usd_micros`. It refuses (**409**) when the fresh
  estimate is above what the creator approved, or when the balance gate
  (`BalanceMonitor.check_preflight_balance`) fails. Then it starts a `CastSheetWorkflow`.
- `generate_cast_sheet_image_activity` repeats the guards for every image, in the order of the still
  submit: provider key, smoke gate, episode live mode, reference hashes, provider estimate within the
  approved share, balance gate, credit reserve, `L1_refs` USD reserve on the requesting episode
  (episode cap, line cap, stop threshold, GC.01 balance required), submit with an idempotency key,
  job ledger row with the episode owner (dashboard accounting), poll with heartbeats, commit with the
  actual cost when reported, store. A failure releases both holds. A poll that runs out keeps them and
  hands the job to the reconciler (job type `cast_sheet`).
- The workflow runs the images one at a time with `maximum_attempts=1` (a paid call is never retried
  automatically) and stops at the first failure or refusal; the rest are marked `skipped`.
- No route or flag skips the estimate or the balance gate. Paid sheets need the episode in live mode.
  In dry-run (`DRY_RUN=true`), every step makes free, deterministic placeholder pictures labelled
  "stand-in". A placeholder sheet can be locked only in dry-run, and live runs never use placeholders.

## Places and outfits

The cast library keeps **places** (locations and sets) and **outfits** (wardrobe) with the machinery
of a character: a description, optional reference photos, a sheet made in the same steps through the
same checkout and balance gate, pick, lock, versions, and the admin-only revise, reopen and relock of a
locked one. One model holds the three kinds: a place or an outfit is a `cast_characters` row with a
`cast_reference_kinds` row (`kind` `place` or `outfit`, and an outfit's `wearer_id`). A row without
one is a character, so characters are unchanged: their lock snapshots, sheet prompts and plans are
byte for byte what they were.

| | Place | Outfit |
|---|---|---|
| What it is | where a shot happens | what a character wears in a shot |
| Sheet views (neutral default) | wide (the main view), medium, detail, another time of day | front (the main view), back, detail |
| In `shots.json` | `"place": "harbour"` | a cast entry `{"character": "mara", "outfit": "rain-jacket"}` |
| Its words in a still prompt | `Harbour (the setting): <description>; <version details>.` | `Rain jacket (outfit): <description>; <version details>, worn by Mara.` |

- **Ids.** A place's or outfit's `slug` is unique in its library across characters, places and outfits.
  A place id is also unique across the props library's places, since `shots.json` `place` names
  either. Adding a place to either library refuses a clash (**409**), and so does putting an episode
  in a Universe whose library would then hold the same place id twice.
- **Wearer.** An outfit linked to a character (`wearer_id`) is worn only by them; an unlinked one by
  anyone in the cast. Removing the character unlinks its outfits.
- **Limits.** At most 40 places and 40 outfits per library (`MAX_REFERENCES_PER_KIND`), apart from the
  characters' own limit. Uploads have the picture upload's checks, rights answers and limits.
- **Versions.** Version 1, and versions made from a locked one with their own details (for example
  "at night"), whose options start from the locked main view, like a character's new outfit.
- **The Universe lock rule** (an episode of a Universe starts only when every character has a locked
  look, `hfvg/world_store.py`) counts characters only. A place or outfit plans with its photos until
  it is locked, like a prop.

### Routes

| Route | What |
|---|---|
| `GET /api/episodes/{id}/references/{kind}` | the places or the outfits (`kind`: `place` or `outfit`) |
| `POST /api/episodes/{id}/references/{kind}` | add one without a photo: `name`, `description`, `details`, `slug`, and an outfit's `wearer_id` |
| `POST /api/episodes/{id}/references/{kind}/with-picture` | add one from a photo in one step (the picture upload's checks and rights answers; nothing is kept when the photo is refused) |
| `POST /api/episodes/{id}/references/{kind}/{character_id}` | change `name`, `description` and an outfit's `wearer_id` (`null` unlinks) |

Everything else is the character routes with the entry's id, under the same rules: photos
(`/cast/{id}/versions/{v}/images`), versions, the sheet steps (`sheet/estimate`, `sheet/generate`,
`sheet/pick`, `sheet/reject`), `approve`, `revise-lock`, `reopen-sheets`, `relock-sheets`,
`cancel-reopen-sheets` and `delete`. `GET /api/episodes/{id}/cast` lists `places` and `outfits` beside
`characters`, `limits.max_references_per_kind`, and the show's views in `sheet.reference_sheets`
(`{kind: {lead, views: [{id, role, label, main}]}}`). Who may see and change them is the cast's rule
([Who may do what](#who-may-do-what)).

### Sheets

The show profile names each kind's views (`sheet.place`, `sheet.outfit`; [SHOW-PROFILE.md](SHOW-PROFILE.md)),
and without show data the neutral defaults above apply. The first view is the main view: its options
are made from the main photo or from the description (the `sheet.place.lead` or `sheet.outfit.lead`
sentence first), and one is picked. The other views are then made from the picked main view in one
step (the stage a character's turnaround uses). The roles are `master_option`, `master` (the main
view) and `view_<id>` for the other views. Sheet prompts carry no character framing (no body, pose or
head sheet), and an outfit is shown on its own, without a wearer.

The lock (`lock_hash`) is made over the entry's snapshot, which includes its `kind` and its view roles,
and over every sheet picture, so a changed view breaks it like a changed turnaround. Revise, reopen and
relock work as for a character ([Revising a locked look](#revising-a-locked-look-admins),
[Replacing the sheet pictures](#replacing-the-sheet-pictures-of-a-locked-look-admins)); a relock needs
every view the show lists.

### In a shot

- **Place.** `place` names a cast place or a props-library place (PROPS.md). A cast place sends its
  locked sheet, main view first; before the lock, its photos (main first), like a prop.
  `place_version` (optional) picks one of its versions; without it the place's default version is
  used. A props-library place cannot take `place_version`.
- **Outfit.** A cast entry names an outfit, and optionally `outfit_version`. The outfit must exist and,
  when it is linked to a character, the entry must be that character. Its sheet goes with the shot,
  its words say who wears it, and the character's identity refs stay ahead of it.
- `shot_meta.props` lists the place, then the worn outfits (each with its `wearer`), then the props,
  each with `{slug, kind, name, clause}`. The still prompt's "Also in this shot" block carries their
  words and lint rule 13 requires them (PROPS.md, Prompts). The identity judge compares the clothes
  of a character who wears an outfit against that outfit ([QC-JUDGES.md](QC-JUDGES.md)).
- The shot plan editor picks the place and each character's outfit, and the Cast panel's "Who is in
  each shot" keeps and changes a character's outfit.

### Reference priority

The still model takes at most `max_refs` reference images (`model_caps.json`, lowered by
`MODEL_MAX_REFS_JSON`), minus the reserved anchor slot and the shot's own refs. A shot's pictures take
the room in this order:

1. the lineup (two or more characters in frame);
2. each character's first identity picture;
3. each worn outfit's first picture (its locked main view, else its main photo);
4. the place's first picture;
5. each prop's first photo;
6. then the further pictures, round by round: every character's second picture, then every
   character's third, and so on; then the outfits', the place's and the props' second pictures (in that
   order), then their third, and so on.

What does not fit goes into one grid sheet in the last slot, at most 9 pictures (`GRID_MAX_TILES`).
The plan notes say how many were merged and how many did not fit the grid. No place or outfit picture
ever takes the room of a character's first identity picture.

### Runs

Places and outfits add no workflow code and no workflow patch: they are planned in the activities a
character is planned in, so recorded histories replay unchanged (`tests/test_reference_sheets_replay.py`).
At G2, a resync takes a place's or outfit's replaced sheet pictures like a character's (patch
`g2-resync-cast-sheet-refs-v1`). A revision of a place's or outfit's words changes the shot's planned
clauses (`shot_meta.props`), so a resync refuses it at G2: that needs a new G1 plan (Start again).

## Replay safety and runs

- `EpisodeWorkflowV2` code is unchanged. Cast planning happens inside activities (parse, G1 plan,
  still submit), and their results are recorded in history, so open runs replay unchanged.
  `CastSheetWorkflow` is a new workflow type, and the reconcile workflow branches only on the new job
  type `cast_sheet`.
- A run plans its references once, at its start. A sheet locked after a run planned its shots is used
  from the next run (Start again or a new episode). While the episode's run is open, the API refuses
  changes to who is in each shot. Deleting characters or pictures and changing the series are refused
  while any episode that shares the cast has an open run (**409** with the run id).
- The cast store, planning (lock hashes, lineup and grid sheets) and reference normalization are
  synchronous SQLite, file and Pillow work. The API calls them through a thread, and the activities
  (the parse activity's planning, the G2 re-check, sheet images, the still provider's reference
  upload) use `asyncio.to_thread`, so neither a slow plan nor a lock wait holds up the worker's event
  loop and the other activities on it (`tests/test_cast_event_loop.py`). The activities' names,
  arguments and results are unchanged by this.

## Who may do what

Every route requires a signed-in studio user. Episode routes follow [episode ownership](AUTHENTICATION.md#episode-ownership).

**Seeing a cast** (the cast and character views with their versions, sheet jobs and audit, pictures
and thumbnails, the series list and series view, and the preflight's cast check):

- admins (session or Bearer token) see every cast;
- an episode's own cast is seen by whoever may change the episode: its owner, or every member while
  the episode has no owner;
- a series cast is seen by the series' owner and by whoever may change one of the series' episodes.

Everyone else gets the answer a missing item gets, so a refusal does not tell whether a cast,
series, character or picture exists: **404** with `Series <id> not found`, `Image <id> not found`,
or, for an episode's cast and its characters, one message for both. The check comes before anything
is read or made (no thumbnail is made for a refused request). `GET /api/series` leaves out the series
the caller may not see, and linking an episode to such a series answers like a missing series.

**Changing a cast** needs the episode's owner (or an admin), and for a series cast also the series'
owner (or an admin). A series without an owner (a legacy one, or one created with the admin Bearer
token) changes only through an admin (**403**): nobody claims it by editing it first, which would
hand it to whoever comes first. The owners of its episodes still see it. Responses include
`can_edit` so the UI hides what a member cannot change.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `CAST_STORAGE_DIR` | `<DATA_DIR>/cast` | Private image storage; the API and the worker must see the same directory |
| `CAST_UPLOAD_MAX_BYTES` | `15728640` | Largest upload (413 above it) |
| `CAST_MIN_IMAGE_PX` | `128` | Smallest width and height of an upload |
| `REF_MIN_SHORT_SIDE` | `512` | Short side a smaller reference is upscaled to before a model sees it; uploads under it get a `size_note` |

Existing settings that apply: `DATA_DIR`, `DATABASE_PATH`, `DRY_RUN`, `MODEL_PATH_STILL`,
`MODEL_MAX_REFS_JSON`, the dollar budget and balance settings.

## Deploy and migration

- **Migration** `2026-11-cast-library-v1` creates new tables only (`series`, `episode_series`,
  `cast_characters`, `cast_versions`, `cast_images`, `cast_sheet_jobs`, `cast_audit_log`) and records
  itself in `schema_migrations`. Existing tables and rows are not touched. It runs at API startup
  (`run_all_migrations`) and on the first cast store connection, and is safe to run again.
- **Migration** `2026-11-cast-sheet-pose-v1` adds one table, `cast_character_bodies` (a character's
  `body_type` and `sheet_pose`), the same way. A character without a row is `humanoid` with no pose of
  its own, so existing characters and sheet requests made before it are unchanged.
- **Migration** `2026-11-cast-sheet-reopen-v1` adds one table, `cast_sheet_reopens` (an admin's open
  replacement of a locked look's sheet pictures and the pictures it archived), the same way. A version
  without a row is not reopened.
- **Migration** `2026-12-reference-sheets-v1` adds one table, `cast_reference_kinds` (the kind of a
  place or an outfit and an outfit's wearer), the same way. A library entry without a row is a
  character, so every existing entry stays a character and plans as before.
- **Places and outfits** need the `api`, `worker` and `web` images of the same build: the worker's
  parse activity plans them, the API serves their routes and the web app their tabs. They add no
  workflow patch.
- **Worker and API together** for the sheet replacement: the API's resync and the worker's
  `resync_shot_plans` (patch `g2-resync-cast-sheet-refs-v1`) belong together. Replay the live
  histories against the new worker before the deploy. After a resync took new sheet pictures, do not
  roll the worker back to a build without the patch (roll forward only).
- **Rebuild** the `api`, `worker` and `web` images. The worker registers `CastSheetWorkflow` and the
  three sheet activities, so deploy the worker before or with the API, or a sheet request waits in
  the queue until a worker that knows it starts.
- **Storage**: no new volume. With docker-compose, `DATA_DIR=/data` on the existing `./data:/data` bind
  mount, so images land in `./data/cast` on the host. Include it in backups with `studio.db`. Never
  expose it through a static file server or a reverse-proxy file route: the API is the only way in.
- **Live sheets** need what live stills need: the provider key, a passing smoke test, the episode in
  live mode and a recorded Higgsfield balance.

## Extension points (later PRs)

- **Vision identity judge.** Built behind `HFVG_QC_JUDGES_ENABLED` (off by default,
  [QC-JUDGES.md](QC-JUDGES.md)): `review_still` and `review_clip` check every `locked: true` entry of
  `shot_meta.cast` against its lock (locked description, master, turnaround and head sheet,
  `lock_hash`), with the same rules for any kind of character. Drift fails the still or clip, which
  is re-rolled only through the bounded `retry_shot` / `retry_clip`; an unsure check or a lock that
  changed on disk goes to a person. An automatic retry is not part of it. The headcount counts every
  `shot_meta.cast` entry by its slug, so a prop that acts as a character belongs in the cast.
- **Seedance reference-to-video.** `shot_meta.cast` and the cast ref keys can be passed to a clip
  route. Clip planning ignores the cast today.
- **Higgsfield Elements / Soul ID.** A locked version (master + turnaround + `lock_hash`) is the input
  an element or identity training would take. The `source` and `role` columns can record such assets.
- **Named-IP checks on kits.** Character descriptions and sheet prompts already pass the content
  policy hard-stop and banned-word checks (`hfvg.content_policy`). A named-IP list would plug in there
  and in the kit upload validation.
