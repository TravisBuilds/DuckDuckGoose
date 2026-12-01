import { test, expect } from './e2e-cleanup';
import path from 'node:path';
import zlib from 'node:zlib';

/**
 * Places and outfits in the cast library against the real backend (playwright.e2e.config.ts, DRY_RUN):
 * the Characters / Places / Outfits tabs, a place made from its description through the same sheet steps
 * as a character (free stand-in pictures in preview mode) and locked, an outfit added with a photo and
 * linked to one character, then both picked on a shot in the shot plan. Nothing here starts an episode run.
 */

const E2E_USER = 'e2e@test.local';
const E2E_PASSWORD = 'e2e-test-password';
const FIXTURES = path.join(__dirname, 'fixtures', 'e2e');
const API = 'http://localhost:8000';
const EPISODE = 'ep77';

function crc32(data: Buffer): number {
  let c = ~0;
  for (const byte of data) {
    c ^= byte;
    for (let k = 0; k < 8; k++) c = (c >>> 1) ^ (0xedb88320 & -(c & 1));
  }
  return ~c >>> 0;
}

function pngChunk(type: string, data: Buffer): Buffer {
  const length = Buffer.alloc(4);
  length.writeUInt32BE(data.length);
  const body = Buffer.concat([Buffer.from(type, 'ascii'), data]);
  const crc = Buffer.alloc(4);
  crc.writeUInt32BE(crc32(body));
  return Buffer.concat([length, body, crc]);
}

/** A generated test photo (a plain coloured block on a light background), never a real person. */
function testPhoto(width: number, height: number, colour: [number, number, number]): Buffer {
  const header = Buffer.alloc(13);
  header.writeUInt32BE(width, 0);
  header.writeUInt32BE(height, 4);
  header[8] = 8; // bit depth
  header[9] = 2; // RGB
  const stride = width * 3 + 1;
  const raw = Buffer.alloc(stride * height);
  for (let y = 0; y < height; y++) {
    for (let x = 0; x < width; x++) {
      const block = Math.abs(x - width / 2) < width / 4 && y > height / 8 && y < (height * 7) / 8;
      raw.set(block ? colour : [235, 240, 245], y * stride + 1 + x * 3);
    }
  }
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    pngChunk('IHDR', header),
    pngChunk('IDAT', zlib.deflateSync(raw)),
    pngChunk('IEND', Buffer.alloc(0)),
  ]);
}

test('places and outfits: the library tabs, a locked place sheet, an outfit for one character, both on a shot', async ({ page }) => {
  page.on('dialog', (dialog) => dialog.accept());

  await page.goto('/login?from=/studio/episodes/new');
  await page.locator('#email').fill(E2E_USER);
  await page.locator('#password').fill(E2E_PASSWORD);
  await page.getByRole('button', { name: 'Sign In', exact: true }).first().click();
  await expect(page).toHaveURL(/\/studio\/episodes\/new$/);

  // Validate uploads the episode files; the run is never started here.
  await page.getByTestId('episode-id').fill(EPISODE);
  await page.getByTestId('beatmap-file').setInputFiles(path.join(FIXTURES, 'BEATMAP.md'));
  await page.getByTestId('shots-file').setInputFiles(path.join(FIXTURES, 'shots.json'));
  await page.getByTestId('refs-file').setInputFiles(path.join(FIXTURES, 'refs.json'));
  await page.getByTestId('prompt_kit-file').setInputFiles(path.join(FIXTURES, 'prompt_kit.json'));
  await page.getByTestId('validate-button').click();
  await expect(page.getByTestId('preflight-verdict')).toContainText('all shots pass');

  await page.goto(`/studio/episodes/${EPISODE}`);
  const message = page.getByTestId('cast-message');
  const tabs = page.getByTestId('cast-tabs');
  await expect(page.getByTestId('cast-tab-characters')).toHaveAttribute('aria-selected', 'true');
  await expect(tabs).toContainText('Characters0');
  await expect(tabs).toContainText('Places0');
  await expect(tabs).toContainText('Outfits0');

  // --- a character, so an outfit can be linked to someone ---
  await page.getByTestId('cast-add-name').fill('Mara');
  await page.getByTestId('cast-add-description').fill(
    'a tall woman in her thirties with short silver hair, a round face and green boots');
  await page.getByTestId('cast-add-button').click();
  await expect(message).toHaveText('Mara joined the cast.');
  await expect(tabs).toContainText('Characters1');

  // --- a place from its description; the arrow keys move between the tabs ---
  await page.getByTestId('cast-tab-characters').focus();
  await page.keyboard.press('ArrowRight');
  await expect(page.getByTestId('cast-tab-places')).toHaveAttribute('aria-selected', 'true');
  await expect(page.getByTestId('cast-tab-places')).toBeFocused();
  const places = page.getByTestId('cast-tabpanel-places');
  await expect(places).toContainText('No places yet.');
  await expect(page.getByTestId('cast-character-mara')).toHaveCount(0);
  await expect(page.getByTestId('cast-add-place-button')).toBeDisabled();
  await page.getByTestId('cast-add-place-name').fill('Harbour');
  await page.getByTestId('cast-add-place-description').fill(
    'a stone quay with moored fishing boats, a lamp post and a red crane');
  await expect(page.getByTestId('cast-add-place-button')).toHaveText('Add the place');
  await page.getByTestId('cast-add-place-button').click();
  await expect(message).toHaveText('Harbour added.');
  await expect(tabs).toContainText('Places1');
  const harbour = page.getByTestId('cast-place-harbour');
  await expect(page.getByTestId('cast-kind-harbour')).toHaveText('Place');
  await expect(harbour).toContainText('Not locked yet');

  // --- its sheet: options of the wide view, pick one, the other views, approve and lock ---
  const sheet = page.getByTestId('cast-sheet-harbour');
  await expect(sheet).toHaveAttribute('data-step', 'start');
  await expect(sheet).toContainText('Place sheet');
  await page.getByTestId('cast-check-options-harbour').click();
  await expect(page.getByTestId('cast-estimate-harbour')).toContainText('3 pictures: free');
  await page.getByTestId('cast-generate-harbour').click();
  await expect(sheet).toHaveAttribute('data-step', 'pick', { timeout: 120_000 });
  await expect(sheet.getByRole('button', { name: 'Use this one' })).toHaveCount(3);
  await sheet.getByRole('button', { name: 'Use this one' }).first().click();
  await expect(message).toHaveText('Wide view picked.');
  await expect(sheet).toHaveAttribute('data-step', 'turnaround');
  await expect(sheet).toContainText('Now make the other views: medium view, detail view and another time of day.');

  await page.getByTestId('cast-check-turnaround-harbour').click();
  await expect(page.getByTestId('cast-estimate-harbour')).toContainText('3 pictures: free');
  await page.getByTestId('cast-generate-harbour').click();
  await expect(sheet).toHaveAttribute('data-step', 'approve', { timeout: 120_000 });
  for (const view of ['Wide view', 'Medium view', 'Detail view', 'Another time of day']) {
    await expect(sheet.getByRole('img', { name: view, exact: true })).toBeVisible();
  }
  await page.getByTestId('cast-approve-harbour').click();
  await expect(message).toHaveText('Harbour is locked.');
  await expect(page.getByTestId('cast-locked-harbour')).toHaveText('Locked');
  await expect(sheet).toHaveAttribute('data-step', 'locked');

  const cast = await (await page.request.get(`${API}/api/episodes/${EPISODE}/cast`)).json();
  expect(cast.characters.map((c: { slug: string }) => c.slug)).toEqual(['mara']);
  const lockedPlace = cast.places[0].versions[0];
  expect([cast.places[0].kind, lockedPlace.locked]).toEqual(['place', true]);
  expect(lockedPlace.lock_hash).toMatch(/^[0-9a-f]{64}$/);
  expect(lockedPlace.images.filter((i: { status: string; role: string }) => i.status === 'active' && i.role !== 'master_option')
    .map((i: { role: string }) => i.role).sort()).toEqual(['master', 'view_detail', 'view_medium', 'view_other_time']);

  // --- an outfit with a photo, linked to Mara: the rights answer comes first ---
  await page.getByTestId('cast-tab-outfits').click();
  await expect(page.getByTestId('cast-tabpanel-outfits')).toContainText('No outfits yet.');
  await page.getByTestId('cast-add-outfit-name').fill('Gala suit');
  await page.getByTestId('cast-add-outfit-wearer').selectOption({ label: 'Only Mara' });
  await page.getByTestId('cast-add-outfit-description').fill('a navy three-piece suit with brass buttons');
  await page.getByTestId('cast-add-outfit-file').setInputFiles({
    name: 'suit.png', mimeType: 'image/png', buffer: testPhoto(600, 800, [30, 40, 110]) });
  await expect(page.getByTestId('cast-add-outfit-problem')).toContainText('whose picture this is');
  await expect(page.getByTestId('cast-add-outfit-button')).toBeDisabled();
  await page.getByTestId('cast-add-outfit-rights-original').check();
  await expect(page.getByTestId('cast-add-outfit-button')).toHaveText('Add the outfit with its photo');
  await page.getByTestId('cast-add-outfit-button').click();
  await expect(message).toHaveText('Gala suit added with its photo.');
  await expect(tabs).toContainText('Outfits1');
  await expect(page.getByTestId('cast-kind-gala-suit')).toHaveText('Outfit worn only by Mara');
  await expect(page.getByTestId('cast-outfit-gala-suit')).toContainText('Not locked yet');

  // --- the shot plan: the locked place and Mara in her outfit on S01 ---
  await expect(page.getByTestId('shot-plan-editor')).toBeVisible();
  await page.getByTestId('plan-place-S01-harbour').click();
  await expect(page.getByTestId('plan-place-S01-harbour')).toHaveAttribute('aria-pressed', 'true');
  await page.getByTestId('plan-cast-S01-mara').click();
  const outfit = page.getByTestId('plan-outfit-S01-mara');
  await expect(outfit).toHaveValue('');
  await expect(outfit.locator('option')).toHaveText(['The clothes of their look', 'Gala suit (not locked yet)']);
  await outfit.selectOption('gala-suit');
  await expect(page.getByTestId('plan-changed-S01')).toHaveText('Not saved yet');
  await page.getByTestId('plan-save').click();
  await expect(page.getByTestId('plan-message')).toContainText('Saved 1 shot');
  await expect(page.getByTestId('plan-changed-S01')).toHaveCount(0);
  await expect(page.getByTestId('plan-refs-S01')).toContainText('Made with: ');
  await expect(page.getByTestId('plan-refs-S01')).toContainText('Harbour');
  await expect(page.getByTestId('plan-refs-S01')).toContainText('Gala suit');

  type PlanShot = { shot_id: string; place?: string; cast?: unknown[]; errors: string[] };
  const plan = await (await page.request.get(`${API}/api/episodes/${EPISODE}/shot-plan`)).json();
  const s01 = plan.shots.find((s: PlanShot) => s.shot_id === 'S01');
  expect(s01.place).toBe('harbour');
  expect(s01.cast).toEqual([{ character: 'mara', outfit: 'gala-suit' }]);
  expect(s01.errors).toEqual([]);
  expect(plan.shots.find((s: PlanShot) => s.shot_id === 'S02').place ?? null).toBeNull();

  // The Cast panel's own list of who is in each shot keeps the outfit after a reload.
  await page.reload();
  await expect(page.getByTestId('cast-shot-outfit-S01-mara')).toHaveValue('gala-suit');
});
