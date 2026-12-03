/**
 * Cast helpers for the Cast panel (web/components/CastPanel.tsx) and the create wizard
 * (web/app/studio/create/page.tsx): the checks a picture gets before it is sent (the API checks it
 * again and decodes it: api/cast_routes.py), the rights answers every upload needs, where a
 * character sheet is and what comes next, who is in each shot, and the drafted cast the wizard adds
 * to a new episode.
 */
import { headline, quote } from './checkout.mjs';

export const PICTURE_TYPES = ['image/png', 'image/jpeg', 'image/webp'];
export const PICTURE_ACCEPT = '.png,.jpg,.jpeg,.webp,image/png,image/jpeg,image/webp';
const PICTURE_EXTENSIONS = ['.png', '.jpg', '.jpeg', '.webp'];
/** shots.json allows at most this many characters in one shot (hfvg/cast_prompt.py MAX_CAST_PER_SHOT). */
export const MAX_CAST_PER_SHOT = 6;
const ACTIVE_JOB = ['queued', 'running'];

export const PICTURE_LABELS = {
  upload: 'Your picture',
  master_option: 'Look option',
  master: 'Main look',
  turnaround_front: 'Front',
  turnaround_three_quarter: 'Three-quarter',
  turnaround_side: 'Side',
  turnaround_back: 'Back',
  head_sheet: 'Head close-ups',
};
/** The locked sheet, in the order the panel shows it. */
export const SHEET_ORDER = ['master', 'turnaround_front', 'turnaround_three_quarter', 'turnaround_side',
  'turnaround_back', 'head_sheet'];

const JOB_WORDS = {
  queued: 'waiting to start',
  running: 'in progress',
  completed: 'done',
  failed: 'did not work',
  refused: 'not started',
  skipped: 'skipped',
  pending_reconcile: 'checking the charge with the image service',
};

function megabytes(bytes) {
  const mb = Math.round((bytes / 1_048_576) * 10) / 10;
  return `${mb} MB`;
}

/** What is wrong with a chosen picture before it is sent (null when nothing is): its type and size. */
export function pictureProblem(file, maxBytes) {
  if (!file) return 'Choose a picture first.';
  const name = String(file.name ?? '').toLowerCase();
  const typeOk = file.type
    ? PICTURE_TYPES.includes(file.type)
    : PICTURE_EXTENSIONS.some(ext => name.endsWith(ext));
  if (!typeOk) return 'Pictures must be PNG, JPG or WebP files.';
  if (!file.size) return 'This file is empty.';
  if (maxBytes && file.size > maxBytes) {
    return `This picture is ${megabytes(file.size)}; pictures can be at most ${megabytes(maxBytes)}.`;
  }
  return null;
}

export const SMALL_PICTURE_NOTE = "Small image, we'll sharpen it up.";
export const VERY_SMALL_PICTURE_NOTE = "Very small image: we'll sharpen it up, but a bigger one will look sharper.";

/**
 * What a picture's width and height mean (hfvg/cast_store.py size_note): a problem under the
 * smallest size the studio keeps (min_image_px), a plain note when the studio will sharpen it up for
 * the models (short side under sharpen_below_px), else nothing. Unknown sizes are left to the API.
 */
export function pictureSizeCheck(width, height, limits) {
  const w = Number(width);
  const h = Number(height);
  if (!Number.isFinite(w) || !Number.isFinite(h) || w <= 0 || h <= 0) return { problem: null, note: null };
  const short = Math.min(w, h);
  const floor = limits?.min_image_px ?? 128;
  if (short < floor) {
    return {
      problem: `This picture is ${w}x${h} px; pictures need at least ${floor} px on each side. Choose a bigger one.`,
      note: null,
    };
  }
  if (short >= (limits?.sharpen_below_px ?? 512)) return { problem: null, note: null };
  return { problem: null, note: short < (limits?.small_image_px ?? 256) ? VERY_SMALL_PICTURE_NOTE : SMALL_PICTURE_NOTE };
}

/** The line under a picture upload: the formats, the largest file, and that small pictures are fine. */
export function pictureHint(limits) {
  const max = limits?.max_upload_bytes ? `, up to ${megabytes(limits.max_upload_bytes)}` : '';
  return `PNG, JPG or WebP${max}. Small pictures are fine from ${limits?.min_image_px ?? 128} px: we sharpen them up.`;
}

export function emptyRights() {
  return { rights: '', realPerson: false, likenessConsent: false };
}

/** What is missing from the rights answers (null when nothing is). */
export function rightsProblem(answers) {
  if (!answers || !['original', 'owned'].includes(answers.rights)) {
    return 'Tell us whose picture this is: you made it, or you own the rights to use it.';
  }
  if (answers.realPerson && !answers.likenessConsent) {
    return 'A picture of a real person needs their permission. Tick the consent box, or use an original character instead.';
  }
  return null;
}

/** The upload form fields of the rights answers (api/cast_routes.py upload_cast_image). */
export function rightsFields(answers) {
  return [
    ['rights', answers.rights],
    ['depicts_real_person', answers.realPerson ? 'true' : 'false'],
    ['likeness_consent', answers.realPerson && answers.likenessConsent ? 'true' : 'false'],
  ];
}

/**
 * The panel's add form. Only for those who may change the cast (the API's can_edit: the episode's
 * owner or an admin, and the series' owner for a series cast) while there is room. With no one in
 * the cast yet it starts from a photo: "Add a character with a photo" is the main action.
 */
export function addForm(view) {
  const count = view?.characters?.length ?? 0;
  const first = count === 0;
  return {
    shown: Boolean(view?.can_edit) && count < (view?.limits?.max_characters ?? 0),
    first,
    title: first ? 'Add a character with a photo' : 'Add someone to the cast',
  };
}

/** Why "Add a character with a photo" cannot be pressed yet (null when it can). */
export function addWithPhotoProblem(name, file, answers, maxBytes) {
  if (!file) return 'Choose a photo of the character.';
  const picture = pictureProblem(file, maxBytes);
  if (picture) return picture;
  if (!String(name ?? '').trim()) return 'Give the character a name.';
  return rightsProblem(answers);
}

/** The form fields, besides the picture, of POST /api/episodes/{id}/cast/with-picture. */
export function withPictureFields(fields, answers) {
  return [
    ['name', String(fields?.name ?? '').trim()],
    ['role', String(fields?.role ?? '').trim()],
    ['description', String(fields?.description ?? '').trim()],
    ...bodyFields(fields),
    ...rightsFields(answers),
  ];
}

/**
 * The built-in kinds of body a character can have (the API's cast_store.BODY_TYPES): the character
 * sheet is framed for it. A character without one is humanoid. A show adds its own body presets
 * (loadBodyPresets); this list is what the panel offers when they cannot be loaded.
 */
export const BODY_TYPES = [
  { value: 'humanoid', label: 'Two legs, like a person' },
  { value: 'four_legged', label: 'Four legs' },
  { value: 'other', label: 'Another kind of body' },
];

/** The API route listing the body types of the episode's show (no episode: the deployment's). */
export function bodyPresetsUrl(episodeId) {
  const id = String(episodeId ?? '').trim();
  return `/api/cast/body-presets${id ? `?episode_id=${encodeURIComponent(id)}` : ''}`;
}

/** The body choices in a body-presets answer ({ body_types: [{ value, label }] }); BODY_TYPES when it has none. */
export function bodyChoices(answer) {
  const rows = Array.isArray(answer?.body_types) ? answer.body_types : [];
  const choices = rows
    .filter(r => typeof r?.value === 'string' && r.value && typeof r?.label === 'string' && r.label)
    .map(r => ({ value: r.value, label: r.label }));
  return choices.length ? choices : BODY_TYPES;
}

/** The episode's body choices from the API (fetchJson: the studio's JSON fetch); BODY_TYPES when it fails. */
export async function loadBodyPresets(episodeId, fetchJson) {
  try {
    return bodyChoices(await fetchJson(bodyPresetsUrl(episodeId)));
  } catch {
    return BODY_TYPES;
  }
}

/** A new character's body type and sheet pose as form fields; none for a humanoid without its own pose. */
export function bodyFields(fields) {
  const type = String(fields?.body_type ?? '').trim();
  const pose = String(fields?.sheet_pose ?? '').trim();
  return [
    ...(type && type !== 'humanoid' ? [['body_type', type]] : []),
    ...(pose ? [['sheet_pose', pose]] : []),
  ];
}

/**
 * What a character card says about how its sheet is posed; null for a humanoid without its own pose.
 * choices: the episode's body choices (loadBodyPresets); a body type not among them reads as another kind.
 */
export function bodyNote(character, choices = BODY_TYPES) {
  const type = character?.body_type || 'humanoid';
  const pose = String(character?.sheet_pose ?? '').trim();
  if (type === 'humanoid' && !pose) return null;
  const known = choices.find(b => b.value === type) ?? BODY_TYPES.find(b => b.value === type) ?? BODY_TYPES[2];
  const body = `Body: ${known.label.toLowerCase()}.`;
  return pose ? `${body} Pose in the character sheet: ${pose}` : body;
}

/** The sheet pictures among `images` in the order of `roles`, then any view a show no longer lists. */
function sheetOf(images, roles) {
  const listed = roles.map(role => images.find(i => i.role === role)).filter(Boolean);
  const more = images.filter(i => i.role.startsWith('view_') && !roles.includes(i.role))
    .sort((a, b) => a.role.localeCompare(b.role));
  return [...listed, ...more];
}

/**
 * A version's pictures: the creator's uploads (main one first), the look options, the sheet, and
 * while an admin has a locked look's sheet pictures reopened, the archived sheet its lock still
 * covers (api/cast_routes.py archived_images; shots use it until the new sheet is locked).
 * roles: the sheet's pictures in the order shown (a place's or outfit's: sheetWords(kind).roles).
 */
export function versionPictures(version, roles = SHEET_ORDER) {
  const images = (version?.images ?? []).filter(i => i.status === 'active');
  const archived = version?.sheet_reopen ? version.archived_images ?? [] : [];
  return {
    uploads: images.filter(i => i.role === 'upload').sort((a, b) => Number(b.is_primary) - Number(a.is_primary)),
    options: images.filter(i => i.role === 'master_option'),
    sheet: sheetOf(images, roles),
    archived: sheetOf(archived, roles),
  };
}

/** The sheet shots use for a version: the archived one while a locked look's sheet is reopened. */
export function sheetInUse(version, roles = SHEET_ORDER) {
  const pictures = versionPictures(version, roles);
  return version?.locked && version?.sheet_reopen ? pictures.archived : pictures.sheet;
}

export function activeJobs(version) {
  return (version?.sheet_jobs ?? []).filter(j => ACTIVE_JOB.includes(j.status));
}

/** True while any sheet picture of any character is being made (the panel checks back meanwhile). */
export function anyActiveJobs(characters) {
  return (characters ?? []).some(c => (c.versions ?? []).some(v => activeJobs(v).length > 0));
}

/** The jobs of the version's latest sheet request (one "Make them" press). */
export function latestRequest(version) {
  const jobs = version?.sheet_jobs ?? [];
  if (!jobs.length) return [];
  const last = jobs[jobs.length - 1].workflow_id;
  return jobs.filter(j => j.workflow_id === last);
}

export function jobStatusText(status) {
  return JOB_WORDS[status] ?? status;
}

/** Plain-words lines for the pictures of the latest request that were not made. */
export function requestProblems(version, labels = PICTURE_LABELS) {
  return latestRequest(version)
    .filter(j => ['failed', 'refused', 'pending_reconcile'].includes(j.status))
    .map(j => {
      const what = labels[j.view] ?? j.view;
      return `${what}: ${jobStatusText(j.status)}${j.error ? ` (${j.error})` : ''}`;
    });
}

/**
 * Where the version's character sheet is and what the creator does next:
 *   start -> (options made) pick -> (main look picked) turnaround -> (turnaround made) approve -> locked.
 * "working" while pictures are being made. A locked look whose sheet pictures an admin reopened goes
 * through the same steps again and ends at "relock" (an admin locks the new sheet) instead of "approve".
 */
export function sheetStep(version) {
  if (!version) return 'start';
  const reopened = Boolean(version.locked && version.sheet_reopen);
  if (version.locked && !reopened) return 'locked';
  if (activeJobs(version).length) return 'working';
  switch (version.sheet_stage) {
    case 'options_ready': return 'pick';
    case 'master_picked': return 'turnaround';
    case 'turnaround_ready': return reopened ? 'relock' : 'approve';
    default: return 'start';
  }
}

export const SHEET_STEP_TEXT = {
  start: 'Make a few looks to choose from. Pick one, and we turn it into a full character sheet.',
  working: 'Making the pictures. This usually takes a minute or two; you can leave this page.',
  pick: 'Pick the look that fits best. The rest of the sheet is made from it.',
  turnaround: 'Now make the turnaround: front, three-quarter, side and back, plus head close-ups.',
  approve: 'Check the sheet. When you approve it, this look is locked and used for every shot with this character.',
  relock: 'Check the new sheet. When an admin locks it, it replaces the archived pictures in every shot made from then on.',
  locked: 'Locked. These pictures keep this character looking the same in every shot.',
};

/** What a locked look whose sheet pictures are being replaced says above its sheet steps. */
export const REOPENED_TEXT = 'New sheet pictures are being made for this locked look. Its words stay locked, and '
  + 'shots keep using the archived pictures until an admin locks the new sheet.';

/** Look options asked for from the description (2-4) or from a picture (1-4); defaults 3 and 2. */
export function optionCounts(fromPicture) {
  return fromPicture ? [1, 2, 3, 4] : [2, 3, 4];
}

export function defaultOptionCount(fromPicture) {
  return fromPicture ? 2 : 3;
}

/** The sheet checkout's one line: "3 pictures: about $1.17", or "3 pictures: free" in preview mode. */
export function estimateText(estimate) {
  return headline(estimateWhat(estimate), quote(estimate));
}

/** What the checkout prices: "3 pictures". */
export function estimateWhat(estimate) {
  const n = estimate.count;
  return `${n} picture${n === 1 ? '' : 's'}`;
}

/** The sheet still needs placeholder approval (dry-run stand-ins) to be locked. */
export function sheetHasPlaceholders(version, roles = SHEET_ORDER) {
  return versionPictures(version, roles).sheet.some(i => i.placeholder);
}

/**
 * The body of an admin's reopen-sheets, relock-sheets or cancel-reopen-sheets (api/cast_routes.py):
 * the reason, and for a relock in preview mode whether stand-in pictures may be locked.
 */
export function sheetAdminBody(action, reason, version, dryRun, roles = SHEET_ORDER) {
  const body = { reason: String(reason ?? '').trim() };
  return action === 'relock'
    ? { ...body, allow_placeholder: Boolean(dryRun) && sheetHasPlaceholders(version, roles) }
    : body;
}

const CLAUSE_LABEL = { place: ' (the setting)', outfit: ' (outfit)' };

/**
 * The description a locked look was locked with, read back from its words ("<Name>: <description>;
 * outfit: <outfit>." for a character, "<Name> (the setting): <description>; <details>." for a place
 * and "<Name> (outfit): ..." for an outfit; hfvg/cast_prompt.py character_clause and reference_clause);
 * the description it has now when the words hold no description under its current name.
 */
export function lockedDescription(character, version) {
  const reference = character.kind === 'place' || character.kind === 'outfit';
  const head = `${character.name}${reference ? CLAUSE_LABEL[character.kind] : ''}: `;
  let text = String(version.clause ?? '');
  if (!text.startsWith(head)) return character.description;
  text = text.slice(head.length).replace(/\.$/, '');
  const outfit = String(version.outfit ?? '').replace(/\.$/, '');
  const tail = reference ? `; ${outfit}` : `; outfit: ${outfit}`;
  return outfit && text.endsWith(tail) ? text.slice(0, -tail.length) : text;
}

// ---------------------------------------------------------------------------------- places and outfits

/** The cast library's tabs: its characters, its places (locations and sets) and its outfits (wardrobe). */
export const LIBRARY_TABS = [
  { id: 'characters', label: 'Characters' },
  { id: 'places', label: 'Places' },
  { id: 'outfits', label: 'Outfits' },
];

/** What the panel says about each kind of reference entry (api/cast_routes.py references). */
export const REFERENCE_TEXT = {
  place: {
    one: 'place',
    intro: 'Locations and sets. Describe each one and add a photo if you have one, then lock its sheet so every '
      + 'shot set there looks the same.',
    empty: 'No places yet.',
    add: 'Add a place',
    namePlaceholder: 'Name, e.g. Harbour',
    describe: 'What it looks like, the same in every shot: layout, materials, colours, light',
    photoHint: 'A clear photo of the whole place works best.',
    sheet: 'Place sheet',
    newVersion: 'New version of this place',
    newVersionHint: 'Made from this locked place, so its layout and materials stay the same.',
    versionPlaceholder: 'What changes, e.g. at night with the lamps lit',
  },
  outfit: {
    one: 'outfit',
    intro: 'Wardrobe. Describe each outfit and add a photo if you have one, then lock its sheet. A shot can name the '
      + 'outfit a character wears; an outfit linked to a character is worn only by them.',
    empty: 'No outfits yet.',
    add: 'Add an outfit',
    namePlaceholder: 'Name, e.g. Rain jacket',
    describe: 'What it looks like: cut, fabric, colours, fastenings, accessories',
    photoHint: 'A clear photo of the whole outfit on a plain background works best.',
    sheet: 'Outfit sheet',
    newVersion: 'New version of this outfit',
    newVersionHint: 'Made from this locked outfit, so its cut and fabric stay the same.',
    versionPlaceholder: 'What changes, e.g. with the hood up',
  },
};

/** The words and pictures of a character's sheet steps (the Cast panel as it always was). */
export const CHARACTER_SHEET_WORDS = {
  title: 'Character sheet',
  roles: SHEET_ORDER,
  labels: PICTURE_LABELS,
  steps: SHEET_STEP_TEXT,
  options: 'Look options',
  pick: 'Use this look',
  pickQuestion: 'Use this look instead? The turnaround made from the old one is cleared.',
  picked: 'Main look picked.',
  fromPicture: 'My main picture (it stays the reference for the face and design)',
  derived: 'The options keep the locked look of version {v} and change the outfit only.',
  checkFurther: 'Check the price of the turnaround',
  makeFurther: 'Make the turnaround',
  redoFurther: 'Redo the turnaround',
  redoQuestion: 'Clear the turnaround and make it again from the same main look?',
  redoNewQuestion: 'Clear the new turnaround and make it again from the same main look?',
  startOverQuestion: 'Clear the whole sheet (options, main look and turnaround) and start over?',
  approve: 'Approve and lock this look',
  approveQuestion: 'Approve and lock this look of {name}? A locked look cannot be changed; a new outfit becomes a new version.',
  approved: "{name}'s look is locked.",
  blocked: "Character sheets can't be made on this server right now. An admin can check its picture settings.",
};

function joinNames(names) {
  if (names.length <= 1) return names[0] ?? '';
  return `${names.slice(0, -1).join(', ')} and ${names[names.length - 1]}`;
}

/**
 * The words and pictures of a sheet's steps for a character, a place or an outfit. A place's and an
 * outfit's views come from the episode's show (view.sheet.reference_sheets: the main view first);
 * "{name}" and "{v}" are filled in by fillWords.
 */
export function sheetWords(kind, view) {
  if (kind !== 'place' && kind !== 'outfit') return CHARACTER_SHEET_WORDS;
  const noun = REFERENCE_TEXT[kind].one;
  const views = view?.sheet?.reference_sheets?.[kind]?.views ?? [];
  const mainLabel = views.find(v => v.main)?.label ?? 'Main view';
  const main = mainLabel.toLowerCase();
  const further = views.filter(v => !v.main);
  const labels = { upload: 'Your photo', master_option: `${mainLabel} option`, master: mainLabel,
    ...Object.fromEntries(further.map(v => [v.role, v.label])) };
  return {
    title: REFERENCE_TEXT[kind].sheet,
    roles: views.length ? views.map(v => v.role) : ['master'],
    labels,
    steps: {
      start: `Make a few versions of the ${main} to choose from. Pick one, and we make the rest of the ${noun} sheet from it.`,
      working: SHEET_STEP_TEXT.working,
      pick: `Pick the ${main} that fits best. The other views are made from it.`,
      turnaround: further.length
        ? `Now make the other views: ${joinNames(further.map(v => v.label.toLowerCase()))}.`
        : 'Now make the other views.',
      approve: `Check the sheet. When you approve it, this ${noun} is locked and used for every shot that names it.`,
      relock: SHEET_STEP_TEXT.relock,
      locked: `Locked. These pictures keep this ${noun} looking the same in every shot.`,
    },
    options: `${mainLabel} options`,
    pick: 'Use this one',
    pickQuestion: `Use this one instead? The other views made from the old one are cleared.`,
    picked: `${mainLabel} picked.`,
    fromPicture: 'My main photo (it stays the reference)',
    derived: `The options keep the locked ${noun} of version {v} and change only what this version says.`,
    checkFurther: 'Check the price of the other views',
    makeFurther: 'Make the other views',
    redoFurther: 'Redo the other views',
    redoQuestion: `Clear the other views and make them again from the same ${main}?`,
    redoNewQuestion: `Clear the new views and make them again from the same ${main}?`,
    startOverQuestion: `Clear the whole sheet (options, ${main} and other views) and start over?`,
    approve: `Approve and lock this ${noun}`,
    approveQuestion: `Approve and lock ${'{name}'}? A locked ${noun} cannot be changed; a new version can be made from it.`,
    approved: '{name} is locked.',
    blocked: "Sheets can't be made on this server right now. An admin can check its picture settings.",
  };
}

/** A sheet word with its "{name}" and "{v}" filled in. */
export function fillWords(text, values = {}) {
  return String(text ?? '').replace(/\{(name|v)\}/g, (_m, key) => String(values[key] ?? ''));
}

/** The places or outfits of the cast view (none for a view without them, such as a Universe's). */
export function referencesOf(view, kind) {
  return (kind === 'place' ? view?.places : view?.outfits) ?? [];
}

/** The add form of a kind of reference: for those who may change the cast library, while there is room. */
export function referenceAddForm(view, kind) {
  const max = view?.limits?.max_references_per_kind ?? 0;
  return { shown: Boolean(view?.can_edit) && referencesOf(view, kind).length < max, title: REFERENCE_TEXT[kind].add };
}

/** Why a place or outfit cannot be added yet (null when it can): a name, and a photo's checks when one is chosen. */
export function addReferenceProblem(kind, name, file, answers, maxBytes) {
  if (!String(name ?? '').trim()) return `Give the ${REFERENCE_TEXT[kind].one} a name.`;
  if (!file) return null;
  return pictureProblem(file, maxBytes) ?? rightsProblem(answers);
}

/** The form fields, besides the photo, of POST /api/episodes/{id}/references/{kind}/with-picture. */
export function referencePictureFields(fields, answers) {
  const wearer = String(fields?.wearer_id ?? '').trim();
  return [
    ['name', String(fields?.name ?? '').trim()],
    ['description', String(fields?.description ?? '').trim()],
    ...(wearer ? [['wearer_id', wearer]] : []),
    ...rightsFields(answers),
  ];
}

/** The outfits a character may wear in a shot: those linked to them and those linked to nobody. */
export function outfitChoices(outfits, character) {
  return (outfits ?? []).filter(o => !o.wearer_id || o.wearer_id === character?.character_id);
}

// ---------------------------------------------------------------------------------- who is in each shot

/**
 * A shot's cast as picks [{character, version}] (version null = the character's default version), with
 * the outfit the character wears in the shot (and its version) when the entry names one.
 */
export function castPicks(cast) {
  return (cast ?? []).map(entry => {
    if (typeof entry === 'string') return { character: entry, version: null };
    const pick = { character: entry.character, version: entry.version ?? null };
    if (entry.outfit) {
      pick.outfit = entry.outfit;
      if (entry.outfit_version) pick.outfit_version = entry.outfit_version;
    }
    return pick;
  });
}

/** shots.json `cast` entries of picks: the id alone for the default version and no outfit. */
export function castEntries(picks) {
  return picks.map(p => {
    if (!p.version && !p.outfit) return p.character;
    return {
      character: p.character,
      ...(p.version ? { version: p.version } : {}),
      ...(p.outfit ? { outfit: p.outfit, ...(p.outfit_version ? { outfit_version: p.outfit_version } : {}) } : {}),
    };
  });
}

/** The outfit a picked character wears in the shot ('' or null: none). */
export function setCastOutfit(picks, slug, outfit) {
  return picks.map(p => {
    if (p.character !== slug) return p;
    const pick = { character: p.character, version: p.version ?? null };
    return outfit ? { ...pick, outfit } : pick;
  });
}

/** Add or remove a character from a shot's picks (order kept; at most MAX_CAST_PER_SHOT). */
export function toggleCast(picks, slug) {
  if (picks.some(p => p.character === slug)) return picks.filter(p => p.character !== slug);
  if (picks.length >= MAX_CAST_PER_SHOT) return picks;
  return [...picks, { character: slug, version: null }];
}

export function setCastVersion(picks, slug, version) {
  return picks.map(p => (p.character === slug ? { ...p, version: version || null } : p));
}

export function samePicks(a, b) {
  return JSON.stringify(castEntries(a ?? [])) === JSON.stringify(castEntries(b ?? []));
}

/**
 * POST /api/episodes/{id}/cast/shots body for the shots whose picks or words setting changed.
 * Returns null when nothing changed.
 */
export function shotCastChanges(shots, picks, allowText) {
  const body = { shots: {}, allow_text: {} };
  for (const shot of shots) {
    const id = shot.shot_id;
    if (picks[id] && !samePicks(castPicks(shot.cast), picks[id])) body.shots[id] = castEntries(picks[id]);
    const saved = shot.allow_text ?? null;
    if (id in allowText && (allowText[id] ?? null) !== saved) body.allow_text[id] = allowText[id] ?? null;
  }
  return Object.keys(body.shots).length || Object.keys(body.allow_text).length ? body : null;
}

// ---------------------------------------------------------------------------------- create wizard

/** The wizard's editable rows of draft-from-idea's cast. `seriesSlug` maps a row to a series character. */
export function draftCastRows(cast) {
  return (cast ?? []).map(c => ({
    code: String(c.code),
    slug: c.slug,
    name: c.name ?? '',
    role: c.role ?? '',
    description: c.description ?? '',
    shots: c.shots ?? [],
    seriesSlug: '',
  }));
}

/** What stops the wizard from adding the drafted cast (null when nothing does). */
export function castRowsProblem(rows) {
  const unnamed = rows.find(r => !r.seriesSlug && !r.name.trim());
  return unnamed ? `Give character ${unnamed.code} a name, or pick one from the Universe.` : null;
}

/** POST /api/episodes/{id}/cast/import body; a row mapped to a series character reuses it. */
export function castImportBody(rows, seriesCharacters = []) {
  return {
    characters: rows.map(r => {
      const same = r.seriesSlug ? seriesCharacters.find(c => c.slug === r.seriesSlug) : null;
      if (same) return { code: r.code, slug: same.slug, name: same.name, role: same.role ?? '', description: same.description ?? '' };
      return { code: r.code, slug: r.slug, name: r.name.trim(), role: r.role.trim(), description: r.description.trim() };
    }),
  };
}

/** shots.json with each shot's `cast`: the ids the import gave the drafted characters in that shot. */
export function shotsWithCast(shotsJson, rows, imported) {
  const slugByCode = Object.fromEntries((imported ?? []).map(c => [String(c.code), c.slug]));
  const shots = shotsJson.shots.map(shot => {
    const slugs = rows.filter(r => r.shots.includes(shot.id)).map(r => slugByCode[r.code]).filter(Boolean);
    const cast = [...new Set(slugs)].slice(0, MAX_CAST_PER_SHOT);
    return cast.length ? { ...shot, cast } : shot;
  });
  return { ...shotsJson, shots };
}

/** prompt_kit.json with the creator's names and looks (a series character keeps the series' text). */
export function kitWithCast(kit, rows, seriesCharacters = []) {
  const characters = { ...(kit?.characters ?? {}) };
  for (const r of rows) {
    if (!(r.code in characters)) continue;
    const before = characters[r.code];
    const entry = before && typeof before === 'object' ? before : { description: String(before ?? '') };
    const same = r.seriesSlug ? seriesCharacters.find(c => c.slug === r.seriesSlug) : null;
    const name = same ? same.name : r.name.trim();
    const description = same ? same.description : r.description.trim();
    const role = same ? same.role : r.role.trim();
    characters[r.code] = {
      ...entry,
      ...(name ? { name } : {}),
      ...(description ? { description } : {}),
      ...(role ? { role } : {}),
    };
  }
  return { ...kit, characters };
}
