import type { Page } from '@playwright/test';
import { test, expect } from './e2e-cleanup';
import path from 'node:path';

/**
 * ONE end-to-end dry-run episode through the studio UI against the real backend
 * (playwright.e2e.config.ts: Temporal dev server + production worker + FastAPI, DRY_RUN).
 * No page.route mocks: every click goes through the API and the workflow.
 */

const E2E_USER = 'e2e@test.local';
const E2E_PASSWORD = 'e2e-test-password';
const FIXTURES = path.join(__dirname, 'fixtures', 'e2e');
const EPISODE = 'ep71';
const API = 'http://localhost:8000';

async function expectMessage(page: Page, re: RegExp) {
  await expect(page.getByTestId('run-message')).toHaveText(re);
}

/** Production details (raw run state, credits, moderation, QC) is collapsed by default: open it to use it. */
async function openProductionDetails(page: Page) {
  const details = page.getByTestId('production-details');
  if (!(await details.evaluate((el) => (el as HTMLDetailsElement).open))) await details.locator('summary').click();
  await expect(details).toHaveAttribute('open', '');
}

test('full dry-run episode: new episode -> G1 -> per-shot G2 -> clip retry -> cap -> final cut', async ({ page }) => {
  // --- auth: the middleware refuses /studio without a valid signed session ---
  await page.goto('/studio/episodes/new');
  await expect(page).toHaveURL(/\/login\?from=/);
  await page.context().addCookies([{ name: 'studio_admin_token', value: 'v1.9999999999.forgedforgedforgedforged.AAAA', url: 'http://localhost:3000' }]);
  await page.goto('/studio/episodes/new');
  await expect(page).toHaveURL(/\/login\?.*reason=invalid/);
  await page.context().clearCookies();

  // Login with test admin user
  await page.goto('/login?from=/studio/episodes/new');
  await page.locator('#email').fill(E2E_USER);
  await page.locator('#password').fill(E2E_PASSWORD);
  await page.getByRole('button', { name: 'Sign In', exact: true }).first().click();
  await expect(page).toHaveURL(/\/studio\/episodes\/new$/);

  // --- new episode: a bad shots.json is caught by preflight and Start stays disabled ---
  await page.getByTestId('episode-id').fill(EPISODE);
  await page.getByTestId('beatmap-file').setInputFiles(path.join(FIXTURES, 'BEATMAP.md'));
  await page.getByTestId('shots-file').setInputFiles(path.join(FIXTURES, 'bad-shots.json'));
  await page.getByTestId('refs-file').setInputFiles(path.join(FIXTURES, 'refs.json'));
  await page.getByTestId('prompt_kit-file').setInputFiles(path.join(FIXTURES, 'prompt_kit.json'));
  await page.getByTestId('validate-button').click();
  await expect(page.getByTestId('preflight-verdict')).toContainText('errors');
  await expect(page.getByTestId('preflight-shot-S01')).toContainText('3 to 15 seconds');
  await expect(page.getByTestId('start-button')).toBeDisabled();

  // --- fixed shots.json: lint + preflight pass, cost estimate shown, start the dry run ---
  await page.getByTestId('shots-file').setInputFiles(path.join(FIXTURES, 'shots.json'));
  await page.getByTestId('validate-button').click();
  await expect(page.getByTestId('preflight-verdict')).toContainText('all shots pass');
  await expect(page.getByTestId('lint-report')).toContainText('pass');
  await expect(page.getByTestId('cost-estimate')).toContainText('$1.24');
  await expect(page.getByTestId('dry-run')).toBeChecked();
  await page.getByTestId('start-button').click();
  await expect(page).toHaveURL(new RegExp(`/studio/episodes/${EPISODE}$`));

  // --- G1 ---
  await expect(page.getByTestId('current-gate')).toHaveText('G1_SHOT_PLAN');
  await page.getByTestId('approve-g1').click();
  await expectMessage(page, /^Shot plan approved\.$/);

  // --- G2: per-shot decisions on the real workflow (approve one, reject one with a reason) ---
  await expect(page.getByTestId('current-gate')).toHaveText('G2_SCENE_STILLS');
  await expect(page.getByTestId('shot-S01-still')).toHaveText('done');
  await expect(page.getByTestId('shot-S02-still')).toHaveText('done');
  await openProductionDetails(page);
  await expect(page.getByTestId('moderation-none')).toBeVisible();
  await expect(page.getByTestId('stall-banner')).toHaveCount(0);
  await page.getByTestId('approve-shot-S01').click();
  await expectMessage(page, /^Picture S01 approved\.$/);
  await expect(page.getByTestId('shot-S01-decision')).toHaveText('approved');
  await expect(page.getByTestId('reject-shot-S02')).toBeDisabled(); // a reason is required
  await page.getByTestId('reject-reason-S02').fill('framing too loose');
  await page.getByTestId('reject-shot-S02').click();
  await expectMessage(page, /^Redo requested for picture S02\.$/);
  await expect(page.getByTestId('shot-S02-decision')).toHaveText('rejected');

  // --- the redo takes that note with it, for a price shown before anything is made ---
  await expect(page.getByTestId('reject-reason-S02')).toHaveValue('framing too loose');
  await page.getByTestId('retry-shot-S02').click();
  await expect(page.getByTestId('redo-price-S02')).toHaveText('1 new picture: free');
  await expect(page.getByTestId('redo-estimate-S02-line')).toHaveText('A test run, so nothing is charged.');
  await expect(page.getByTestId('redo-note-S02')).toHaveText('Your note goes with it: “framing too loose”');
  await page.getByTestId('redo-confirm-S02').click();
  await expectMessage(page, /^Making picture S02 again with your note\.$/);
  await expect(page.getByTestId('redo-estimate-S02')).toHaveCount(0);
  await expect(page.getByTestId('audit-trail')).toContainText(
    "Shot S02 retry requested; prompt_append='Change requested: framing too loose.'; approved_usd_micros=60000");
  await expect(page.getByTestId('still-chip-S02')).toHaveText('Ready to review', { timeout: 60_000 });
  await expect(page.getByTestId('reject-reason-S02')).toHaveValue('');
  // turned down again, so the rest of the run goes on as before
  await page.getByTestId('reject-reason-S02').fill('framing too loose');
  await page.getByTestId('reject-shot-S02').click();
  await expectMessage(page, /^Redo requested for picture S02\.$/);
  await expect(page.getByTestId('shot-S02-decision')).toHaveText('rejected');
  await page.getByTestId('approve-g2').click();
  await expectMessage(page, /^Scene pictures approved\./);

  // --- clips -> picture assembly -> delivery -> G_FINAL_CUT, QC verdicts from the workflow ---
  await expect(page.getByTestId('current-gate')).toHaveText('G_FINAL_CUT', { timeout: 120_000 });
  await expect(page.getByTestId('assembly-qc-verdict')).toHaveText('DRY_RUN');
  await expect(page.getByTestId('assembly-qc-blocking')).toHaveText('not blocking');
  await expect(page.getByTestId('delivery-qc-verdict')).toHaveText('DRY_RUN');
  await expect(page.getByTestId('delivery-qc-blocking')).toHaveText('not blocking');
  // dry run renders no media: the authenticated file route reports it instead of a broken player
  await expect(page.getByTestId('preview-master_subs-missing')).toBeVisible();
  await expect(page.getByTestId('preview-phone-missing')).toBeVisible();

  // --- credit cap raise is applied to the ledger by the workflow ---
  await openProductionDetails(page);
  await expect(page.getByTestId('credit-cap')).toHaveText('500');
  await page.getByTestId('new-cap').fill('650');
  await page.getByTestId('raise-cap').click();
  await expectMessage(page, /^Credit cap raised\.$/);
  await expect(page.getByTestId('credit-cap')).toHaveText('650');
  await page.getByTestId('new-cap').fill('600');
  await page.getByTestId('raise-cap').click();
  await expectMessage(page, /^Couldn't raise the cap: /);
  await expect(page.getByTestId('run-message')).toHaveAttribute('data-status', '409');

  // --- clip retry at the final gate, then reject the cut with a reason (gate stays held) ---
  await page.getByTestId('clip-reason-S01').fill('motion too fast');
  await page.getByTestId('retry-clip-S01').click();
  await expectMessage(page, /^Making the clip for S01 again\.$/);
  await expect(page.getByTestId('shot-S01')).toContainText('clip retries: 1');

  // --- the server default allows one paid clip retry per shot per round; this episode is given two ---
  await expect(page.getByTestId('shot-S01')).not.toContainText('clip retry running');
  await expect(page.getByTestId('episode-limits')).toHaveText(
    'Round cap: $10.00 • Picture redos per shot: 1 • Paid retries per shot per round: 1');
  await expect(page.getByTestId('episode-own-limits')).toHaveCount(0);
  await page.getByTestId('clip-reason-S01').fill('still too fast');
  await page.getByTestId('retry-clip-S01').click();
  await expectMessage(page, /^Couldn't redo the clip for S01: .*max paid clip retries per shot per round \(1\) reached/);
  const own = await page.request.post(`${API}/api/budget/${EPISODE}/limits`, {
    data: { limits: { max_paid_retries_per_shot_per_round: 2 }, reason: 'e2e: this episode may redo a clip twice' },
  });
  expect(own.status(), await own.text()).toBe(200);
  await expect(page.getByTestId('episode-own-limits')).toHaveText(
    "This episode's own limits: paid retries per shot per round 2 (server 1)");
  await page.getByTestId('clip-reason-S01').fill('still too fast');
  await page.getByTestId('retry-clip-S01').click();
  await expectMessage(page, /^Making the clip for S01 again\.$/);
  await expect(page.getByTestId('shot-S01')).toContainText('clip retries: 2');
  await expect(page.getByTestId('audit-trail')).toContainText('Shot S01 clip retry 2');
  await page.getByTestId('final-reject-reason').fill('pacing needs another pass');
  await page.getByTestId('reject-final').click();
  await expectMessage(page, /^Final cut sent back with your notes\.$/);
  await expect(page.getByTestId('final-rejections')).toContainText('pacing needs another pass');
  await expect(page.getByTestId('current-gate')).toHaveText('G_FINAL_CUT');

  // --- approve the final cut once nothing blocks ---
  await expect(page.getByTestId('final-blockers')).toHaveCount(0);
  await page.getByTestId('approve-final').click();
  await expectMessage(page, /^Final cut approved\.$/);
  await expect(page.getByTestId('final-approved')).toBeVisible();
  await expect(page.getByTestId('passed-gates')).toContainText('G_FINAL_CUT');

  // --- the run completes: the page says so (no Start again) and actions on it get a 409 ---
  await expect(page.getByTestId('run-ended-title')).toHaveText('Your preview is finished');
  await expect(page.getByTestId('run-ended-reason')).toHaveCount(0);
  await expect(page.getByTestId('start-again')).toHaveCount(0);
  await expect(page.getByTestId('run-finished')).toHaveText('Finished');
  await expect(page.getByTestId('current-gate')).toHaveCount(0);
  await expect(page.getByTestId('approve-final')).toHaveCount(0);
  await openProductionDetails(page);
  await page.getByTestId('new-cap').fill('700');
  await page.getByTestId('raise-cap').click();
  await expectMessage(page, /^Couldn't raise the cap: This run has ended \(completed\)\. Reopen the episode to change it\.$/);
  await expect(page.getByTestId('run-message')).toHaveAttribute('data-status', '409');
});
