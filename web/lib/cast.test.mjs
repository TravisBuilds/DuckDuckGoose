import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  BODY_TYPES,
  MAX_CAST_PER_SHOT,
  REOPENED_TEXT,
  SHEET_STEP_TEXT,
  SMALL_PICTURE_NOTE,
  VERY_SMALL_PICTURE_NOTE,
  addForm,
  addWithPhotoProblem,
  anyActiveJobs,
  bodyChoices,
  bodyFields,
  bodyNote,
  bodyPresetsUrl,
  castEntries,
  castImportBody,
  castPicks,
  castRowsProblem,
  defaultOptionCount,
  draftCastRows,
  emptyRights,
  estimateText,
  estimateWhat,
  kitWithCast,
  latestRequest,
  loadBodyPresets,
  lockedDescription,
  optionCounts,
  pictureHint,
  pictureProblem,
  pictureSizeCheck,
  requestProblems,
  rightsFields,
  rightsProblem,
  samePicks,
  setCastVersion,
  sheetAdminBody,
  sheetHasPlaceholders,
  sheetInUse,
  sheetStep,
  shotCastChanges,
  shotsWithCast,
  toggleCast,
  versionPictures,
  withPictureFields,
  CHARACTER_SHEET_WORDS,
  LIBRARY_TABS,
  PICTURE_LABELS,
  REFERENCE_TEXT,
  SHEET_ORDER,
  addReferenceProblem,
  fillWords,
  outfitChoices,
  referenceAddForm,
  referencePictureFields,
  referencesOf,
  setCastOutfit,
  sheetWords,
} from './cast.mjs';

const MB = 1_048_576;

function image(role, extra = {}) {
  return { image_id: `ci_${role}`, role, status: 'active', is_primary: false, placeholder: false, ...extra };
}

function job(view, status, workflow, extra = {}) {
  return { job_id: `${workflow}-${view}`, view, status, workflow_id: workflow, error: null, ...extra };
}

test('a picture must be PNG, JPG or WebP, not empty and under the size limit', () => {
  assert.equal(pictureProblem(null, 15 * MB), 'Choose a picture first.');
  assert.equal(pictureProblem({ name: 'pip.png', type: 'image/png', size: 2 * MB }, 15 * MB), null);
  assert.equal(pictureProblem({ name: 'pip.jpg', type: 'image/jpeg', size: 1 }, 15 * MB), null);
  assert.equal(pictureProblem({ name: 'pip.webp', type: 'image/webp', size: 1 }, 15 * MB), null);
  // a browser that reports no type: the extension decides
  assert.equal(pictureProblem({ name: 'PIP.JPEG', type: '', size: 1 }, 15 * MB), null);
  assert.equal(pictureProblem({ name: 'pip.gif', type: 'image/gif', size: 1 }, 15 * MB), 'Pictures must be PNG, JPG or WebP files.');
  assert.equal(pictureProblem({ name: 'pip.png', type: 'image/gif', size: 1 }, 15 * MB), 'Pictures must be PNG, JPG or WebP files.');
  assert.equal(pictureProblem({ name: 'notes.txt', type: '', size: 1 }, 15 * MB), 'Pictures must be PNG, JPG or WebP files.');
  assert.equal(pictureProblem({ name: 'pip.png', type: 'image/png', size: 0 }, 15 * MB), 'This file is empty.');
  assert.equal(pictureProblem({ name: 'big.png', type: 'image/png', size: 20.5 * MB }, 15 * MB),
    'This picture is 20.5 MB; pictures can be at most 15 MB.');
  assert.equal(pictureProblem({ name: 'big.png', type: 'image/png', size: 20 * MB }, null), null);
});

test('small pictures are kept with a plain note; only very tiny ones are refused', () => {
  const limits = { min_image_px: 128, small_image_px: 256, sharpen_below_px: 512 };
  assert.deepEqual(pictureSizeCheck(1024, 768, limits), { problem: null, note: null });
  assert.deepEqual(pictureSizeCheck(512, 512, limits), { problem: null, note: null });
  assert.deepEqual(pictureSizeCheck(511, 900, limits), { problem: null, note: SMALL_PICTURE_NOTE });
  assert.equal(SMALL_PICTURE_NOTE, "Small image, we'll sharpen it up.");
  assert.deepEqual(pictureSizeCheck(300, 300, limits), { problem: null, note: SMALL_PICTURE_NOTE });
  assert.deepEqual(pictureSizeCheck(256, 1000, limits), { problem: null, note: SMALL_PICTURE_NOTE });
  assert.deepEqual(pictureSizeCheck(255, 1000, limits), { problem: null, note: VERY_SMALL_PICTURE_NOTE });
  assert.deepEqual(pictureSizeCheck(128, 128, limits), { problem: null, note: VERY_SMALL_PICTURE_NOTE });
  assert.deepEqual(pictureSizeCheck(127, 640, limits),
    { problem: 'This picture is 127x640 px; pictures need at least 128 px on each side. Choose a bigger one.', note: null });
  // the studio's own limits win; without them the API defaults apply
  assert.equal(pictureSizeCheck(600, 600, { ...limits, sharpen_below_px: 768 }).note, SMALL_PICTURE_NOTE);
  assert.equal(pictureSizeCheck(100, 100, null).problem,
    'This picture is 100x100 px; pictures need at least 128 px on each side. Choose a bigger one.');
  assert.equal(pictureSizeCheck(300, 300, undefined).note, SMALL_PICTURE_NOTE);
  // a size the browser could not read is left to the API
  assert.deepEqual(pictureSizeCheck(0, 0, limits), { problem: null, note: null });
  assert.deepEqual(pictureSizeCheck(undefined, 300, limits), { problem: null, note: null });
});

test('the upload hint says small pictures are fine, with the largest file', () => {
  assert.equal(pictureHint({ min_image_px: 128, max_upload_bytes: 15 * MB }),
    'PNG, JPG or WebP, up to 15 MB. Small pictures are fine from 128 px: we sharpen them up.');
  assert.equal(pictureHint(null), 'PNG, JPG or WebP. Small pictures are fine from 128 px: we sharpen them up.');
});

test('every upload needs the rights answer, and a real person needs their consent', () => {
  assert.match(rightsProblem(emptyRights()), /whose picture this is/);
  assert.match(rightsProblem(null), /whose picture this is/);
  assert.equal(rightsProblem({ rights: 'original', realPerson: false, likenessConsent: false }), null);
  assert.equal(rightsProblem({ rights: 'owned', realPerson: false, likenessConsent: false }), null);
  assert.match(rightsProblem({ rights: 'owned', realPerson: true, likenessConsent: false }), /real person needs their permission/);
  assert.equal(rightsProblem({ rights: 'owned', realPerson: true, likenessConsent: true }), null);
  assert.match(rightsProblem({ rights: 'mine', realPerson: false, likenessConsent: false }), /whose picture/);
});

test('the rights answers become the upload form fields; consent only counts for a real person', () => {
  assert.deepEqual(rightsFields({ rights: 'original', realPerson: false, likenessConsent: true }), [
    ['rights', 'original'], ['depicts_real_person', 'false'], ['likeness_consent', 'false'],
  ]);
  assert.deepEqual(rightsFields({ rights: 'owned', realPerson: true, likenessConsent: true }), [
    ['rights', 'owned'], ['depicts_real_person', 'true'], ['likeness_consent', 'true'],
  ]);
});

test('an empty cast starts from a photo; the add form is only for those who may change the cast', () => {
  const limits = { max_characters: 2 };
  const pip = { character_id: 'ch_1', slug: 'pip', name: 'Pip', versions: [] };
  assert.deepEqual(addForm({ can_edit: true, characters: [], limits }), {
    shown: true, first: true, title: 'Add a character with a photo',
  });
  assert.deepEqual(addForm({ can_edit: true, characters: [pip], limits }), {
    shown: true, first: false, title: 'Add someone to the cast',
  });
  // someone who may only look (a series cast they do not own) gets no form, empty cast or not
  assert.equal(addForm({ can_edit: false, characters: [], limits }).shown, false);
  assert.equal(addForm({ can_edit: false, characters: [pip], limits }).shown, false);
  assert.equal(addForm({ characters: [], limits }).shown, false);
  // a full cast takes no one else
  assert.equal(addForm({ can_edit: true, characters: [pip, { ...pip, slug: 'moss' }], limits }).shown, false);
  assert.equal(addForm(null).shown, false);
});

test('"Add a character with a photo" needs a photo, a name and the rights answer', () => {
  const photo = { name: 'pip.png', type: 'image/png', size: 2 * MB };
  const answered = { rights: 'original', realPerson: false, likenessConsent: false };
  assert.equal(addWithPhotoProblem('Pip', photo, answered, 15 * MB), null);
  assert.equal(addWithPhotoProblem('Pip', null, answered, 15 * MB), 'Choose a photo of the character.');
  assert.equal(addWithPhotoProblem('Pip', { ...photo, type: 'image/gif', name: 'pip.gif' }, answered, 15 * MB),
    'Pictures must be PNG, JPG or WebP files.');
  assert.equal(addWithPhotoProblem('Pip', { ...photo, size: 20 * MB }, answered, 15 * MB),
    'This picture is 20 MB; pictures can be at most 15 MB.');
  assert.equal(addWithPhotoProblem('   ', photo, answered, 15 * MB), 'Give the character a name.');
  assert.match(addWithPhotoProblem('Pip', photo, emptyRights(), 15 * MB), /whose picture this is/);
  assert.match(addWithPhotoProblem('Pip', photo, { ...answered, realPerson: true }, 15 * MB), /real person needs their permission/);
  assert.equal(addWithPhotoProblem('Pip', photo, { rights: 'owned', realPerson: true, likenessConsent: true }, 15 * MB), null);
});

test('a character with a photo is sent as one form: the text, then the rights answers', () => {
  assert.deepEqual(withPictureFields(
    { name: '  Pip ', role: ' the lead ', description: ' a small round robot ' },
    { rights: 'owned', realPerson: true, likenessConsent: true },
  ), [
    ['name', 'Pip'], ['role', 'the lead'], ['description', 'a small round robot'],
    ['rights', 'owned'], ['depicts_real_person', 'true'], ['likeness_consent', 'true'],
  ]);
  assert.deepEqual(withPictureFields({ name: 'Pip' }, { rights: 'original', realPerson: false, likenessConsent: true }), [
    ['name', 'Pip'], ['role', ''], ['description', ''],
    ['rights', 'original'], ['depicts_real_person', 'false'], ['likeness_consent', 'false'],
  ]);
});

test('a character with a photo sends its body type and pose only when it has them', () => {
  const answers = { rights: 'original', realPerson: false, likenessConsent: false };
  assert.deepEqual(withPictureFields({ name: 'Wool', body_type: 'four_legged', sheet_pose: ' standing side-on ' }, answers), [
    ['name', 'Wool'], ['role', ''], ['description', ''], ['body_type', 'four_legged'], ['sheet_pose', 'standing side-on'],
    ['rights', 'original'], ['depicts_real_person', 'false'], ['likeness_consent', 'false'],
  ]);
  assert.deepEqual(withPictureFields({ name: 'Mara', body_type: 'humanoid', sheet_pose: '  ' }, answers),
    withPictureFields({ name: 'Mara' }, answers), 'a humanoid without its own pose sends what it always sent');
  assert.deepEqual(bodyFields({ body_type: 'other' }), [['body_type', 'other']]);
  assert.deepEqual(bodyFields(null), []);
});

test('the body types are the API ones, humanoid first, and a card names a body only when it is not the default', () => {
  assert.deepEqual(BODY_TYPES.map(b => b.value), ['humanoid', 'four_legged', 'other']);
  assert.equal(bodyNote({ body_type: 'humanoid', sheet_pose: '' }), null);
  assert.equal(bodyNote({}), null, 'a character from before body types is humanoid');
  assert.equal(bodyNote({ body_type: 'four_legged' }), 'Body: four legs.');
  assert.equal(bodyNote({ body_type: 'humanoid', sheet_pose: 'sitting on a stool' }),
    'Body: two legs, like a person. Pose in the character sheet: sitting on a stool');
  assert.equal(bodyNote({ body_type: 'other', sheet_pose: 'perched, wings folded' }),
    'Body: another kind of body. Pose in the character sheet: perched, wings folded');
  assert.equal(bodyNote({ body_type: 'unheard-of' }), 'Body: another kind of body.');
});

test('the body choices come from the show: its presets after the built-in ones, the built-in list when that fails', async () => {
  assert.equal(bodyPresetsUrl('ep 1'), '/api/cast/body-presets?episode_id=ep%201');
  assert.equal(bodyPresetsUrl(''), '/api/cast/body-presets', 'no episode: the deployment-wide list');
  const answer = {
    episode_id: 'ep1', default: 'humanoid',
    body_types: [
      ...BODY_TYPES.map(b => ({ ...b, source: 'built-in' })),
      { value: 'seated_desk', label: 'Seated at a desk', source: 'show' },
    ],
  };
  const asked = [];
  const choices = await loadBodyPresets('ep1', async (path) => { asked.push(path); return answer; });
  assert.deepEqual(asked, ['/api/cast/body-presets?episode_id=ep1']);
  assert.deepEqual(choices.map(b => b.value), ['humanoid', 'four_legged', 'other', 'seated_desk']);
  assert.equal(bodyNote({ body_type: 'seated_desk' }, choices), 'Body: seated at a desk.');
  assert.equal(bodyNote({ body_type: 'four_legged' }, choices), 'Body: four legs.');
  assert.equal(await loadBodyPresets('ep1', async () => { throw new Error('offline'); }), BODY_TYPES);
  assert.equal(await loadBodyPresets('ep1', async () => ({ body_types: [{ value: 1 }] })), BODY_TYPES);
  assert.deepEqual(bodyChoices(null), BODY_TYPES);
});

test('pictures are grouped: uploads with the main one first, look options, the sheet in order', () => {
  const version = {
    images: [
      image('head_sheet'), image('upload', { image_id: 'ci_a' }), image('turnaround_side'),
      image('upload', { image_id: 'ci_b', is_primary: true }), image('master_option'), image('master'),
      image('master_option', { status: 'discarded', image_id: 'ci_old' }), image('turnaround_front'),
    ],
  };
  const pictures = versionPictures(version);
  assert.deepEqual(pictures.uploads.map(i => i.image_id), ['ci_b', 'ci_a']);
  assert.deepEqual(pictures.options.map(i => i.image_id), ['ci_master_option']);
  assert.deepEqual(pictures.sheet.map(i => i.role), ['master', 'turnaround_front', 'turnaround_side', 'head_sheet']);
  assert.deepEqual(pictures.archived, []);
  assert.deepEqual(versionPictures(undefined), { uploads: [], options: [], sheet: [], archived: [] });
});

test('while a locked sheet is reopened, the archived sheet stays the one in use until the relock', () => {
  const archived = [
    image('head_sheet', { image_id: 'ci_old_head', status: 'archived' }),
    image('master', { image_id: 'ci_old_master', status: 'archived' }),
    image('turnaround_front', { image_id: 'ci_old_front', status: 'archived' }),
  ];
  const reopened = {
    locked: true, sheet_reopen: true, archived_images: archived,
    images: [image('upload', { image_id: 'ci_up' }), image('master', { image_id: 'ci_new_master' })],
  };
  const pictures = versionPictures(reopened);
  assert.deepEqual(pictures.archived.map(i => i.image_id), ['ci_old_master', 'ci_old_front', 'ci_old_head']);
  assert.deepEqual(pictures.sheet.map(i => i.image_id), ['ci_new_master']);
  assert.deepEqual(sheetInUse(reopened).map(i => i.image_id), ['ci_old_master', 'ci_old_front', 'ci_old_head']);

  const relocked = { locked: true, sheet_reopen: false, archived_images: archived, images: reopened.images };
  assert.deepEqual(versionPictures(relocked).archived, []);
  assert.deepEqual(sheetInUse(relocked).map(i => i.image_id), ['ci_new_master']);
  assert.deepEqual(sheetInUse({ images: [image('master')] }).map(i => i.role), ['master']);
  assert.deepEqual(sheetInUse(undefined), []);
});

test('a reopened locked sheet goes through the steps again and ends at relock, not approve', () => {
  const open = (extra) => ({ locked: true, sheet_reopen: true, sheet_jobs: [], ...extra });
  assert.equal(sheetStep(open({ sheet_stage: 'none' })), 'start');
  assert.equal(sheetStep(open({ sheet_stage: 'options_ready' })), 'pick');
  assert.equal(sheetStep(open({ sheet_stage: 'master_picked' })), 'turnaround');
  assert.equal(sheetStep(open({ sheet_stage: 'turnaround_ready' })), 'relock');
  assert.equal(sheetStep(open({ sheet_stage: 'master_picked', sheet_jobs: [job('head_sheet', 'running', 'w9')] })), 'working');
  assert.equal(sheetStep({ locked: true, sheet_reopen: false, sheet_stage: 'turnaround_ready', sheet_jobs: [] }), 'locked');
  assert.equal(sheetStep({ sheet_reopen: true, sheet_stage: 'turnaround_ready', sheet_jobs: [] }), 'approve');
  assert.match(SHEET_STEP_TEXT.relock, /admin locks/);
  assert.match(REOPENED_TEXT, /words stay locked/);
  assert.match(REOPENED_TEXT, /archived pictures/);
});

test('the admin sheet actions send the reason, and only a dry-run relock may lock stand-in pictures', () => {
  const stand_ins = { images: [image('master', { placeholder: true })] };
  const real = { images: [image('master')] };
  assert.deepEqual(sheetAdminBody('reopen', '  words revised ', stand_ins, true), { reason: 'words revised' });
  assert.deepEqual(sheetAdminBody('cancel', 'kept the old one', real, false), { reason: 'kept the old one' });
  assert.deepEqual(sheetAdminBody('relock', 'approved', stand_ins, true), { reason: 'approved', allow_placeholder: true });
  assert.deepEqual(sheetAdminBody('relock', 'approved', stand_ins, false), { reason: 'approved', allow_placeholder: false });
  assert.deepEqual(sheetAdminBody('relock', 'approved', real, true), { reason: 'approved', allow_placeholder: false });
  assert.deepEqual(sheetAdminBody('reopen', undefined, real, false), { reason: '' });
});

test('the sheet step follows the version: start, working, pick, turnaround, approve, locked', () => {
  assert.equal(sheetStep(undefined), 'start');
  assert.equal(sheetStep({ sheet_stage: 'none', sheet_jobs: [] }), 'start');
  assert.equal(sheetStep({ sheet_stage: 'options_ready', sheet_jobs: [] }), 'pick');
  assert.equal(sheetStep({ sheet_stage: 'master_picked', sheet_jobs: [] }), 'turnaround');
  assert.equal(sheetStep({ sheet_stage: 'turnaround_ready', sheet_jobs: [] }), 'approve');
  assert.equal(sheetStep({ sheet_stage: 'master_picked', sheet_jobs: [job('head_sheet', 'running', 'w2')] }), 'working');
  assert.equal(sheetStep({ sheet_stage: 'none', sheet_jobs: [job('master_option', 'queued', 'w1')] }), 'working');
  assert.equal(sheetStep({ locked: true, sheet_stage: 'turnaround_ready', sheet_jobs: [] }), 'locked');
  for (const step of ['start', 'working', 'pick', 'turnaround', 'approve', 'locked']) {
    assert.ok(SHEET_STEP_TEXT[step].length > 20, step);
  }
});

test('only the latest request reports its problems, in plain words', () => {
  const version = {
    sheet_jobs: [
      job('master_option', 'failed', 'w1', { error: 'old problem' }),
      job('turnaround_front', 'completed', 'w2'),
      job('turnaround_side', 'failed', 'w2', { error: 'The image service did not answer' }),
      job('turnaround_back', 'refused', 'w2', { error: 'Balance check: too low' }),
      job('head_sheet', 'pending_reconcile', 'w2'),
    ],
  };
  assert.deepEqual(latestRequest(version).map(j => j.view),
    ['turnaround_front', 'turnaround_side', 'turnaround_back', 'head_sheet']);
  assert.deepEqual(requestProblems(version), [
    'Side: did not work (The image service did not answer)',
    'Back: not started (Balance check: too low)',
    'Head close-ups: checking the charge with the image service',
  ]);
  assert.deepEqual(requestProblems({ sheet_jobs: [] }), []);
  assert.equal(anyActiveJobs([{ versions: [{ sheet_jobs: [job('master', 'completed', 'w')] }] }]), false);
  assert.equal(anyActiveJobs([{ versions: [{ sheet_jobs: [] }, { sheet_jobs: [job('master', 'running', 'w')] }] }]), true);
  assert.equal(anyActiveJobs(undefined), false);
});

test('look options: 2-4 from the description, 1-4 from a picture', () => {
  assert.deepEqual(optionCounts(false), [2, 3, 4]);
  assert.deepEqual(optionCounts(true), [1, 2, 3, 4]);
  assert.equal(defaultOptionCount(false), 3);
  assert.equal(defaultOptionCount(true), 2);
});

test('the estimate is shown before anything is made, free in preview mode', () => {
  assert.equal(estimateText({ count: 3, dry_run: false, total_usd_micros: 1_170_000 }), '3 pictures: about $1.17');
  assert.equal(estimateText({ count: 1, dry_run: false, total_usd_micros: 390_000 }), '1 picture: about $0.39');
  assert.equal(estimateText({ count: 5, dry_run: true, total_usd_micros: 0 }), '5 pictures: free');
  assert.equal(estimateWhat({ count: 1 }), '1 picture');
});

test('a sheet of stand-in pictures is flagged', () => {
  assert.equal(sheetHasPlaceholders({ images: [image('master', { placeholder: true })] }), true);
  assert.equal(sheetHasPlaceholders({ images: [image('master'), image('upload', { placeholder: true })] }), false);
});

test('the description a look was locked with is read back from its words', () => {
  const pip = { name: 'Pip', description: 'edited since the lock' };
  assert.equal(lockedDescription(pip, { clause: 'Pip: a small round robot; outfit: a yellow raincoat.',
    outfit: 'a yellow raincoat' }), 'a small round robot');
  assert.equal(lockedDescription(pip, { clause: 'Pip: a small round robot.', outfit: '' }), 'a small round robot');
  assert.equal(lockedDescription(pip, { clause: 'Pip.', outfit: '' }), 'edited since the lock');
  assert.equal(lockedDescription({ ...pip, name: 'Pip the Second' }, { clause: 'Pip: a small round robot.', outfit: '' }),
    'edited since the lock');
});

test('shot cast picks round-trip to shots.json entries; the default version is the id alone', () => {
  const picks = castPicks(['pip', { character: 'wren', version: 2 }, { character: 'moss' }]);
  assert.deepEqual(picks, [
    { character: 'pip', version: null }, { character: 'wren', version: 2 }, { character: 'moss', version: null },
  ]);
  assert.deepEqual(castEntries(picks), ['pip', { character: 'wren', version: 2 }, 'moss']);
  assert.deepEqual(castPicks(null), []);
});

test('toggling a character adds it at the end or removes it, up to the per-shot limit', () => {
  let picks = toggleCast([], 'pip');
  picks = toggleCast(picks, 'wren');
  assert.deepEqual(castEntries(picks), ['pip', 'wren']);
  assert.deepEqual(castEntries(toggleCast(picks, 'pip')), ['wren']);
  let full = [];
  for (let i = 0; i < MAX_CAST_PER_SHOT; i++) full = toggleCast(full, `c${i}`);
  assert.equal(toggleCast(full, 'one-more'), full);
  assert.deepEqual(castEntries(setCastVersion(picks, 'wren', 3)), ['pip', { character: 'wren', version: 3 }]);
  assert.deepEqual(castEntries(setCastVersion(picks, 'wren', null)), ['pip', 'wren']);
});

test('only changed shots are sent, and nothing when nothing changed', () => {
  const shots = [
    { shot_id: 'S01', cast: [{ character: 'pip', version: null }], allow_text: null },
    { shot_id: 'S02', cast: [], allow_text: true },
    { shot_id: 'S03', cast: [], allow_text: null },
  ];
  const picks = {
    S01: [{ character: 'pip', version: null }],
    S02: [{ character: 'wren', version: 2 }, { character: 'pip', version: null }],
    S03: [],
  };
  assert.deepEqual(shotCastChanges(shots, picks, { S02: true, S03: true }), {
    shots: { S02: [{ character: 'wren', version: 2 }, 'pip'] },
    allow_text: { S03: true },
  });
  assert.deepEqual(shotCastChanges(shots, { S01: [] }, { S02: null }), {
    shots: { S01: [] },
    allow_text: { S02: null },
  });
  assert.equal(shotCastChanges(shots, { S01: castPicks(['pip']) }, { S02: true }), null);
  assert.equal(samePicks(undefined, []), true);
});

const DRAFT_CAST = [
  { code: 'A', slug: 'mara', name: 'Mara', role: 'lead', description: 'A tall courier in a yellow raincoat', shots: ['S01', 'S02'] },
  { code: 'B', slug: 'tobin', name: 'Tobin', role: 'friend', description: 'A short baker with flour on his apron', shots: ['S02', 'S03'] },
];
const SERIES = [{ slug: 'pip', name: 'Pip', role: 'lead', description: 'A small fox courier with a blue scarf' }];

test('the drafted cast becomes editable rows; a row needs a name unless it uses a series character', () => {
  const rows = draftCastRows(DRAFT_CAST);
  assert.deepEqual(rows.map(r => [r.code, r.slug, r.name, r.seriesSlug]), [['A', 'mara', 'Mara', ''], ['B', 'tobin', 'Tobin', '']]);
  assert.equal(castRowsProblem(rows), null);
  rows[1].name = '  ';
  assert.equal(castRowsProblem(rows), 'Give character B a name, or pick one from the Universe.');
  rows[1].seriesSlug = 'pip';
  assert.equal(castRowsProblem(rows), null);
  assert.deepEqual(draftCastRows(undefined), []);
});

test('the import body carries the edited text; a series character is reused by its id', () => {
  const rows = draftCastRows(DRAFT_CAST);
  rows[0].name = ' Mara Vell ';
  rows[0].description = ' A tall courier in a yellow raincoat and green boots ';
  rows[1].seriesSlug = 'pip';
  assert.deepEqual(castImportBody(rows, SERIES), {
    characters: [
      { code: 'A', slug: 'mara', name: 'Mara Vell', role: 'lead', description: 'A tall courier in a yellow raincoat and green boots' },
      { code: 'B', slug: 'pip', name: 'Pip', role: 'lead', description: 'A small fox courier with a blue scarf' },
    ],
  });
});

test('each drafted shot gets the cast of the characters in it; other shots stay as drafted', () => {
  const rows = draftCastRows(DRAFT_CAST);
  const shotsJson = { shots: [{ id: 'S01', prompt: 'a' }, { id: 'S02', prompt: 'b' }, { id: 'S03', prompt: 'c' }, { id: 'S04', prompt: 'd' }] };
  const out = shotsWithCast(shotsJson, rows, [{ code: 'A', slug: 'mara' }, { code: 'B', slug: 'pip' }]);
  assert.deepEqual(out.shots.map(s => s.cast ?? null), [['mara'], ['mara', 'pip'], ['pip'], null]);
  assert.deepEqual(out.shots[3], { id: 'S04', prompt: 'd' });
  assert.equal(shotsJson.shots[0].cast, undefined, 'the draft itself is not changed');
  // two drafted characters mapped to the same series character are listed once
  const same = shotsWithCast(shotsJson, rows, [{ code: 'A', slug: 'pip' }, { code: 'B', slug: 'pip' }]);
  assert.deepEqual(same.shots[1].cast, ['pip']);
});

test('the prompt kit gets the edited names and looks; a series character keeps the series text', () => {
  const kit = {
    style: 'soft watercolor',
    characters: { A: { name: 'Mara', description: 'old text', voice: 'x' }, B: 'a bare description', C: { name: 'Extra' } },
  };
  const rows = draftCastRows(DRAFT_CAST);
  rows[0].description = 'A tall courier in a yellow raincoat and green boots';
  rows[1].seriesSlug = 'pip';
  const out = kitWithCast(kit, rows, SERIES);
  assert.deepEqual(out.characters.A, {
    name: 'Mara', description: 'A tall courier in a yellow raincoat and green boots', voice: 'x', role: 'lead',
  });
  assert.deepEqual(out.characters.B, { name: 'Pip', description: 'A small fox courier with a blue scarf', role: 'lead' });
  assert.deepEqual(out.characters.C, { name: 'Extra' });
  assert.equal(out.style, 'soft watercolor');
  assert.equal(kit.characters.A.description, 'old text', 'the draft kit itself is not changed');
});

// ---------------------------------------------------------------------------------- places and outfits

const PLACE_SHEETS = {
  place: {
    lead: 'Location design reference.',
    views: [
      { id: 'wide', role: 'master', label: 'Wide view', main: true },
      { id: 'medium', role: 'view_medium', label: 'Medium view', main: false },
      { id: 'other_time', role: 'view_other_time', label: 'Other time of day', main: false },
    ],
  },
  outfit: { lead: 'Wardrobe reference.', views: [{ id: 'front', role: 'master', label: 'Front', main: true }] },
};

test('the cast library has a tab for its characters, its places and its outfits', () => {
  assert.deepEqual(LIBRARY_TABS.map((t) => t.label), ['Characters', 'Places', 'Outfits']);
  const view = { places: [{ slug: 'harbour' }], outfits: [] };
  assert.deepEqual(referencesOf(view, 'place'), [{ slug: 'harbour' }]);
  assert.deepEqual(referencesOf(view, 'outfit'), []);
  assert.deepEqual(referencesOf({ characters: [] }, 'place'), [], 'a view without references (a Universe) has none');
});

test('a character sheet keeps its own words; a place or outfit sheet takes its views from the show', () => {
  assert.equal(sheetWords(undefined, null), CHARACTER_SHEET_WORDS);
  assert.equal(sheetWords('character', { sheet: { reference_sheets: PLACE_SHEETS } }), CHARACTER_SHEET_WORDS);
  assert.equal(CHARACTER_SHEET_WORDS.steps, SHEET_STEP_TEXT);
  assert.equal(CHARACTER_SHEET_WORDS.roles, SHEET_ORDER);
  assert.equal(CHARACTER_SHEET_WORDS.labels, PICTURE_LABELS);
  const place = sheetWords('place', { sheet: { reference_sheets: PLACE_SHEETS } });
  assert.equal(place.title, 'Place sheet');
  assert.deepEqual(place.roles, ['master', 'view_medium', 'view_other_time']);
  assert.equal(place.labels.master, 'Wide view');
  assert.equal(place.labels.master_option, 'Wide view option');
  assert.equal(place.labels.view_other_time, 'Other time of day');
  assert.equal(place.steps.turnaround, 'Now make the other views: medium view and other time of day.');
  assert.match(place.steps.approve, /this place is locked/);
  assert.equal(fillWords(place.approveQuestion, { name: 'Harbour' }),
    'Approve and lock Harbour? A locked place cannot be changed; a new version can be made from it.');
  const outfit = sheetWords('outfit', { sheet: { reference_sheets: PLACE_SHEETS } });
  assert.deepEqual(outfit.roles, ['master']);
  assert.equal(outfit.steps.turnaround, 'Now make the other views.');
  assert.deepEqual(sheetWords('outfit', { sheet: {} }).roles, ['master'], 'no show views: the main view only');
  for (const words of [place, outfit]) {
    for (const text of [...Object.values(words.steps), words.approve, words.pick, words.derived]) {
      assert.doesNotMatch(text, /character|turnaround|face/i, text);
    }
  }
});

test('a place sheet shows its views in the show order, then views the show no longer lists', () => {
  const roles = ['master', 'view_medium', 'view_other_time'];
  const version = {
    images: [image('view_other_time'), image('view_detail'), image('master'), image('view_medium'), image('upload'),
      image('master_option')],
  };
  const pictures = versionPictures(version, roles);
  assert.deepEqual(pictures.sheet.map((i) => i.role), ['master', 'view_medium', 'view_other_time', 'view_detail']);
  assert.deepEqual(pictures.options.map((i) => i.role), ['master_option']);
  assert.deepEqual(pictures.uploads.map((i) => i.role), ['upload']);
  assert.deepEqual(versionPictures(version).sheet.map((i) => i.role), ['master', 'view_detail', 'view_medium', 'view_other_time'],
    'the character order knows no views, so they follow its master by name');
  const reopened = { locked: true, sheet_reopen: { reason: 'r' }, images: [],
    archived_images: [image('view_medium', { status: 'archived' }), image('master', { status: 'archived' })] };
  assert.deepEqual(sheetInUse(reopened, roles).map((i) => i.role), ['master', 'view_medium']);
  const standIns = { images: [image('master'), image('view_medium', { placeholder: true })] };
  assert.equal(sheetHasPlaceholders(standIns, roles), true);
  assert.deepEqual(sheetAdminBody('relock', 'ok', standIns, true, roles), { reason: 'ok', allow_placeholder: true });
});

test('a locked place or outfit reads its description back from its own words', () => {
  const harbour = { name: 'Harbour', kind: 'place', description: 'edited since the lock' };
  assert.equal(lockedDescription(harbour, { clause: 'Harbour (the setting): a granite quay; at dusk.', outfit: 'at dusk' }),
    'a granite quay');
  assert.equal(lockedDescription(harbour, { clause: 'Harbour (the setting): a granite quay.', outfit: '' }), 'a granite quay');
  const suit = { name: 'Gala suit', kind: 'outfit', description: 'edited' };
  assert.equal(lockedDescription(suit, { clause: 'Gala suit (outfit): a navy suit.', outfit: '' }), 'a navy suit');
  assert.equal(lockedDescription(suit, { clause: 'Gala suit: a navy suit.', outfit: '' }), 'edited');
});

test('places and outfits are added by those who may change the cast library, while there is room', () => {
  const limits = { max_references_per_kind: 2 };
  assert.deepEqual(referenceAddForm({ can_edit: true, places: [], limits }, 'place'), { shown: true, title: 'Add a place' });
  assert.equal(referenceAddForm({ can_edit: false, places: [], limits }, 'place').shown, false);
  assert.equal(referenceAddForm({ can_edit: true, outfits: [{}, {}], limits }, 'outfit').shown, false);
  assert.equal(referenceAddForm({ can_edit: true, outfits: [], limits: {} }, 'outfit').shown, false);
  assert.equal(addReferenceProblem('place', ' ', null, emptyRights(), 15 * MB), 'Give the place a name.');
  assert.equal(addReferenceProblem('outfit', 'Coat', null, emptyRights(), 15 * MB), null, 'the photo is optional');
  const photo = { name: 'a.png', type: 'image/png', size: MB };
  assert.match(addReferenceProblem('outfit', 'Coat', photo, emptyRights(), 15 * MB), /whose picture this is/);
  assert.equal(addReferenceProblem('outfit', 'Coat', photo, { rights: 'original', realPerson: false, likenessConsent: false },
    15 * MB), null);
  const answers = { rights: 'owned', realPerson: false, likenessConsent: false };
  assert.deepEqual(referencePictureFields({ name: ' Coat ', description: 'wool', wearer_id: 'ch_1' }, answers), [
    ['name', 'Coat'], ['description', 'wool'], ['wearer_id', 'ch_1'],
    ['rights', 'owned'], ['depicts_real_person', 'false'], ['likeness_consent', 'false'],
  ]);
  assert.deepEqual(referencePictureFields({ name: 'Quay', description: '', wearer_id: '' }, answers).map(([k]) => k),
    ['name', 'description', 'rights', 'depicts_real_person', 'likeness_consent']);
  assert.equal(REFERENCE_TEXT.place.sheet, 'Place sheet');
  assert.equal(REFERENCE_TEXT.outfit.sheet, 'Outfit sheet');
});

test('a character may wear the outfits linked to them and those linked to nobody', () => {
  const outfits = [{ slug: 'coat', wearer_id: null }, { slug: 'suit', wearer_id: 'ch_1' }, { slug: 'gown', wearer_id: 'ch_2' }];
  assert.deepEqual(outfitChoices(outfits, { character_id: 'ch_1' }).map((o) => o.slug), ['coat', 'suit']);
  assert.deepEqual(outfitChoices(outfits, { character_id: 'ch_3' }).map((o) => o.slug), ['coat']);
  assert.deepEqual(outfitChoices(undefined, { character_id: 'ch_1' }), []);
});

test('a shot cast pick keeps the outfit its character wears, so saving the shots never drops it', () => {
  const picks = castPicks(['pip', { character: 'wren', version: 2, outfit: 'coat', outfit_version: 3 },
    { character: 'moss', outfit: 'suit' }]);
  assert.deepEqual(picks, [
    { character: 'pip', version: null },
    { character: 'wren', version: 2, outfit: 'coat', outfit_version: 3 },
    { character: 'moss', version: null, outfit: 'suit' },
  ]);
  assert.deepEqual(castEntries(picks), [
    'pip', { character: 'wren', version: 2, outfit: 'coat', outfit_version: 3 }, { character: 'moss', outfit: 'suit' },
  ]);
  assert.deepEqual(castEntries(setCastOutfit(picks, 'pip', 'coat')),
    [{ character: 'pip', outfit: 'coat' }, picks[1], { character: 'moss', outfit: 'suit' }]);
  assert.deepEqual(castEntries(setCastOutfit(picks, 'wren', null))[1], { character: 'wren', version: 2 },
    'clearing the outfit drops its version and keeps the character version');
  assert.deepEqual(castEntries(setCastOutfit(picks, 'moss', '')).slice(2), ['moss']);
  assert.equal(samePicks(picks, setCastOutfit(picks, 'moss', 'coat')), false);
  const shots = [{ shot_id: 'S01', cast: picks, allow_text: null }];
  assert.equal(shotCastChanges(shots, {}, {}), null);
  assert.equal(shotCastChanges(shots, { S01: castPicks(castEntries(picks)) }, {}), null, 'a round trip changes nothing');
  assert.deepEqual(shotCastChanges(shots, { S01: toggleCast(picks, 'pip') }, {}).shots.S01,
    [{ character: 'wren', version: 2, outfit: 'coat', outfit_version: 3 }, { character: 'moss', outfit: 'suit' }],
    'removing another character keeps the outfits of the rest');
});
