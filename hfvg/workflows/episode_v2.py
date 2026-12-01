"""EpisodeWorkflow V2: Handbook-compliant workflow with steps 0-7 and project owner approval points."""

import asyncio
import math
from datetime import datetime, timedelta, timezone
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError

with workflow.unsafe.imports_passed_through():
    from hfvg.plan_resync import clip_fields, plan_replan, plan_resync  # GAP-28 (pure, deterministic)
    from hfvg.aspect import PORTRAIT, episode_aspect  # pure
    from hfvg import budget
    from hfvg.episode_limits import MAX_RETRY_SETTING
    from hfvg.config import config  # Non-deterministic module with os.getenv
    from hfvg.activities import (
        generate_music,
        generate_sfx,
        generate_voiceover,
        load_gate_policy_activity,
        mix_audio,
        parse_beatmap_activity,
        recheck_refs_activity,
        render_edit,
        trim_clips,
    )
    from hfvg.activities.media import assemble_mute_edit
    from hfvg.activities.qc import check_assembly_qc
    from hfvg.activities.audio import check_delivery_qc, load_audio_plan, mix_and_deliver
    from hfvg.activities.credit_activities import update_credit_cap_activity
    from hfvg.activities.studio_generation import check_live_mode_and_g108
    from hfvg.activities.g1_plan import compute_g1_plan_activity
    from hfvg.studio_db import list_anchor_stills, approve_g2_shots
    from hfvg.models import EpisodeState, PipelineStage
    from hfvg.workflows.posting import PostingWorkflow
    from hfvg.episode_parser import build_prompt_from_shot
    from hfvg.pre_approved import pre_approved_still_map
    # ShotWorkflow is referenced by name string, not imported


def amend_prompt(base: str, prompt_append: str) -> tuple[str, str]:
    """(amended prompt, normalised amendment) for a G2 re-roll's prompt_append (GAP-13)."""
    amendment = " ".join(prompt_append.split())
    return f"{base.rstrip()} {amendment}", amendment


def retry_limit_problem(limit: Any) -> str | None:
    """Why the episode's own retry limit sent with retry_shot / retry_clip is invalid (None = valid,
    or not sent: the worker's default applies)."""
    if limit is None or (isinstance(limit, int) and not isinstance(limit, bool)
                         and 0 <= limit <= MAX_RETRY_SETTING):
        return None
    return f"the episode's retry limit must be a whole number from 0 to {MAX_RETRY_SETTING}, got {limit!r}"


# GAP-68: start_to_close cap (minutes) for assemble_mute_edit; RIFE retimes run on the CPU.
ASSEMBLY_RIFE_CAP_MIN = 180

# retry_shot records one marker per update, "<this>:<update id>": patched() is memoized per run
# (GAP-69), so one fixed id would answer False for every later retry of a run that replayed a
# retry recorded without it.
RETRY_SHOT_LIMIT_PATCH = "retry-shot-limit-in-validator"
# At G2 approval, a judge-failed still a person kept gets keep_qc_failed_still before stills_approved
# (docs/QC-JUDGES.md); a run released before that existed replays without the signal.
QC_FAIL_KEEP_PATCH = "g2-keep-qc-failed-still-v1"
# approve_g2_shots also gets the shots a person kept, so their rows are approved whatever status an
# earlier decision left (Bug 29); a G2 approval recorded before that replays with its old arguments.
G2_KEPT_ROWS_PATCH = "g2-approve-kept-rows-v1"
# resync_shot_plans also takes the revised words of a locked cast look ("<this>:<update id>", one
# marker per update like RETRY_SHOT_LIMIT_PATCH); a resync recorded before that replays refused.
CAST_REVISION_RESYNC_PATCH = "g2-resync-cast-revision-v1"
# resync_shot_plans also takes the new sheet pictures of a locked look (the cast-library ref keys,
# hfvg.plan_resync.sheet_ref_change), one marker per update; a resync recorded before that replays refused.
SHEET_REF_RESYNC_PATCH = "g2-resync-cast-sheet-refs-v1"


def enrich_shot_prompts_with_beat_context(shot: dict) -> dict:
    """
    Enrich still and clip prompts with beat context when beat fields are present.
    Idempotent: skips prompts that already contain the beat context suffix.
    
    Args:
        shot: Shot dict that may contain beat_purpose and beat_emotional_tone
        
    Returns:
        Shot dict with enriched prompt and clip_prompt (if beat fields present)
    """
    if shot.get("beat_purpose") and shot.get("beat_emotional_tone"):
        beat_context = f" ({shot['beat_purpose']}, {shot['beat_emotional_tone']} tone)"
        
        # Idempotent: only append if not already present
        if "prompt" in shot and beat_context not in shot["prompt"]:
            shot["prompt"] = shot["prompt"] + beat_context
        if shot.get("clip_prompt") and beat_context not in shot["clip_prompt"]:
            shot["clip_prompt"] = shot["clip_prompt"] + beat_context
    return shot

@workflow.defn
class EpisodeWorkflowV2:
    """
    Episode workflow following project handbook v1.1.
    
    Steps 0-7 with 15 project owner approval points:
    0. Bible (asset registry, playbook)
    1. Story (pitch pick, beatmap, credit plan)
    2. Stills (refs, drafts, finals with character locks)
    3. Video (clips with the identity gate of the locked cast)
    4. Mute (trim, QC, picture lock)
    5. Script (VO script lock)
    6. Audio (VO, music, SFX, mix, final approval)
    7. Delivery (encode, Drive, Grower handoff - HOLD by default)
    """
    
    def __init__(self):
        self.state = EpisodeState(
            episode_id="",
            stage=PipelineStage.INFO_GATHERING,
            idea="",
        )
        self.policy = None
        self.pre_approved_stills: dict = {}  # {shot_id: spec} (hfvg.pre_approved)
        self.passed_gates: list[str] = []  # Track which gates have been passed
        
        # Three human gates (collapsed from 15)
        self.approved_g1_shot_plan = False  # G1: Beatmap + credit plan
        self.approved_g2_scene_stills = False  # G2: All stills + refs
        self.approved_g_final_cut = False  # G_FINAL: After edit
        
        self.shot_results: dict[str, dict] = {}
        self.parsed_beatmap: dict[str, Any] | None = None
        self.missing_refs: dict[str, list[str]] = {}  # shot_id -> refs not on disk
        self.end_backfills: dict[str, int] = {}  # shot_id -> retry_end_still children started
        self.background_tasks: list = []
        # G-GATE-1 / G-RETRY-1 / G-BUD-1 state
        self.rejection_reasons: dict[str, str] = {}  # shot_id -> reason (G2 reject_shot)
        self.launched_shot_plans: dict[str, dict] = {}  # shot_id -> plan of the latest still child
        self.shot_outcomes: dict[str, dict] = {}  # shot_id -> result of the latest finished child
        self.assembly_shots: list[dict] = []  # shot plans in edit order (set when clips are done)
        self.assembly_sig: list | None = None  # clip outcomes the current mute edit was built from
        self.assembly_version: int = 0
        self.clip_retries: dict[str, int] = {}  # shot_id -> paid clip retries started (G3 round)
        self.pending_clip_retries: dict[str, str] = {}  # shot_id -> clip-retry workflow id
        self.clip_review_acceptances: dict[str, dict] = {}  # shot_id -> reviewer keep of a needs_review clip
        self.clip_retry_log: list[dict] = []  # audit: one row per clip retry started
        # GAP-18: every landed clip take per shot (0 = the clip before retry 1, n = clip retry n), so
        # the reviewer can keep an EARLIER take when a paid retry came out worse
        self.clip_takes: dict[str, dict[int, dict]] = {}
        # GAP-21: post-G2 recompose of one shot (new still prompt + explicit refs). The new still parks
        # for a human decision (e.g. a headcount check) before any clip spend.
        self.recompose_counts: dict[str, int] = {}  # shot_id -> recomposes started
        self.recompose_versions: dict[str, int] = {}  # shot_id -> highest version used by a recompose
        self.pending_recompose: dict[str, dict] = {}  # shot_id -> {workflow_id, n, version, still_ready, decision}
        self.recompose_handles: dict[str, Any] = {}
        self.recompose_plans: dict[str, dict] = {}
        self.recompose_log: list[dict] = []
        # GAP-49: the accepted outcome a recompose replaced (shot_id -> {outcome, plan, clip_takes,
        # acceptance, replaced_by}), so a failed recompose clip can be backed out to it
        self.pre_recompose_outcomes: dict[str, dict] = {}
        self.outcome_restore_log: list[dict] = []
        # GAP-74: the outcome the LATEST approved recompose replaced, whatever its status (GAP-49 saves
        # only a completed one and keeps an older save otherwise, so a restore could jump back two
        # compositions). shot_id -> {outcome, plan, clip_takes, acceptance, replaced_by, restored}
        self.recompose_replaced: dict[str, dict] = {}
        # GAP-39: reviewer-granted extra recomposes past MAX_RECOMPOSES_PER_SHOT (shot_id -> grants)
        self.recompose_grants: dict[str, int] = {}
        self.recompose_grant_log: list[dict] = []
        # GAP-73: G3_CLIPS per-shot limit lifts used by granted recompose clips (shot_id -> [rc n, ...]);
        # one lifted clip per grant, one per granted recompose
        self.g3_clip_lifts: dict[str, list[int]] = {}
        # GAP-44: reuse slots (edit_plan reuse) adopted as workflow shots so they can be re-shot
        self.adopted_reuse_log: list[dict] = []
        # GAP-22: reviewer edit overrides at G_FINAL_CUT: shot_id -> {"drop": True} or {"trim_in", "trim_out"}
        self.edit_overrides: dict[str, dict] = {}
        self.edit_override_log: list[dict] = []
        self.final_cut_refusals: list[str] = []  # final-cut approvals ignored (clip retry pending)
        self.final_cut_rejections: list[dict] = []  # G_FINAL_CUT reviewer rejections (reason, versions)
        self.delivery_rebuilds: list[dict] = []  # reviewer-requested delivery rebuilds (audio plan edits)
        self.edit_rebuilds: list[dict] = []  # GAP-29: reviewer-requested mute-edit rebuilds (edit_plan.json edits)
        self.assembly_rebuilds: list[dict] = []  # assembly rebuild requests (if distinct from edit_rebuilds)
        self.delivery_sig: list | None = None  # picture (edit version + path) the delivery was built from
        self.delivery_version: int = 0
        self.delivery_phase: str | None = None  # audio / final_mix / delivery / done
        # GAP-26: every still child per shot and version, so a G2 reviewer can keep an EARLIER still
        # version (select_still_version) when the latest re-roll came out worse. Rebuilt on replay
        # (set where the children are started). Non-kept versions get still_superseded at G2.
        self.still_version_children: dict[str, list[dict]] = {}  # shot -> [{version, workflow_id, kind}]
        self.still_version_handles: dict[str, Any] = {}  # child workflow id -> handle
        self.still_version_plans: dict[str, dict] = {}   # child workflow id -> plan it was started with
        self.still_child_status: dict[str, str] = {}     # child workflow id -> "running" / final status
        self.still_selections: dict[str, dict] = {}      # shot -> {version, workflow_id, reason, previous}
        self.still_selection_log: list[dict] = []
        # Stills the QC judge failed, each waiting at G2 for a person (child workflow id -> {shot_id,
        # version, reason, issues, decided}). G2 approval is refused while the kept still of a shot
        # carries a flag no one decided on since it was raised (_undecided_still_flags).
        self.qc_failed_stills: dict[str, dict] = {}
        # Stills made with the words of a cast lock that a G2 resync then revised, each waiting for a
        # person like a judge-failed still (child workflow id -> {shot_id, version, characters, decided}),
        # and the revised words now in force ("<character>:<version>" -> clause) for later recomposes.
        self.old_lock_stills: dict[str, dict] = {}
        self.cast_clause_revisions: dict[str, str] = {}
        # GAP-28: corrected package re-synced at G2 (text fields only; see hfvg.plan_resync)
        self._beatmap_path: str | None = None
        self._dry_run: bool = True
        self.clip_plan_updates: dict[str, dict] = {}  # shot_id -> {clip_prompt, qc_fail_if} now in force
        self.resync_log: list[dict] = []
        # Shot plan edits at G1, before approval (prompts and the shots' cast, props and place; see
        # hfvg.plan_resync.plan_replan): re-parsed, re-checked and re-priced before they are in force
        self._shots_subset: list[str] | None = None
        self._replanning = False
        self.replan_log: list[dict] = []
        # GAP-41: reopen of a COMPLETED episode at G_FINAL_CUT (new run, same workflow id, state restored
        # from the closed run's reopen_snapshot query): one row per reopen
        self.reopen_log: list[dict] = []
        self.ref_jobs_log: list[dict] = []   # GAP-42
        self.ref_jobs_running = False
        # Story shaping state
        self.story_shape: dict | None = None
        self.story_shape_critique: dict | None = None
        self.story_shape_revision: dict | None = None
        self.approved_story_shape = False
        self.story_shape_log: list[dict] = []
    
    @workflow.run
    async def run(
        self, 
        episode_id: str, 
        beatmap_path: str | None = None, 
        dry_run: bool = True,
        shots_subset: list[str] | None = None,
        credit_cap: int | None = None,
        attempt_overrides: dict[str, int] | None = None,
        reopen_from: dict | None = None,
        enable_story_shaping: bool = False,
        genre_brief: dict | None = None,
    ) -> dict:
        """
        Execute full episode pipeline following handbook steps.
        
        Args:
            episode_id: Episode identifier (e.g., 'ep04')
            beatmap_path: Path to BEATMAP.md (optional, uses fixture if None)
            dry_run: If True, use DRY_RUN mode (default True for testing)
            shots_subset: Optional list of shot IDs to run (e.g., ['A01', 'A02'] for canary)
            credit_cap: Optional credit cap for this run (overrides episode line cap)
            attempt_overrides: Optional shot_id -> attempt number mapping for testing retries (e.g., {'A02': 2})
            genre_brief: Optional create-wizard brief, plain data resolved by the API (the workflow never
                reads the preset registry): {"idea", "archetype_id", "target_duration_s", "preset"}
        
        Returns:
            dict with episode results
        """
        self.state.episode_id = episode_id
        if genre_brief:
            self.state.idea = str(genre_brief.get("idea") or "")
            self.state.archetype_id = genre_brief.get("archetype_id")
            self.state.target_duration_s = genre_brief.get("target_duration_s")
            self.state.genre_preset = genre_brief.get("preset")
        
        # Store attempt overrides in state (these don't count against retry budget)
        if attempt_overrides:
            for shot_id, attempt in attempt_overrides.items():
                self.state.shot_attempt_overrides[shot_id] = attempt
        
        # In live mode, check for required files before acquiring lock
        if not dry_run:
            workflow.logger.info(f"Verifying required files in live mode...")
            try:
                await workflow.execute_activity(
                    "verify_episode_files_activity",
                    args=[episode_id],
                    start_to_close_timeout=timedelta(seconds=10),
                    retry_policy=RetryPolicy(maximum_attempts=1),
                )
            except Exception as e:
                workflow.logger.error(f"File verification failed: {e}")
                return {
                    "episode_id": episode_id,
                    "status": "failed",
                    "error": f"Missing required files in live mode: {str(e)}",
                }
        
        # Acquire account-level run lock
        workflow.logger.info(f"Acquiring run lock for {episode_id}...")
        try:
            await workflow.execute_activity(
                "acquire_run_lock",
                args=[episode_id, workflow.info().workflow_id, "default"],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
        except Exception as e:
            workflow.logger.error(f"Failed to acquire run lock: {e}")
            return {
                "episode_id": episode_id,
                "status": "failed",
                "error": f"Run lock acquisition failed: {str(e)}",
            }
        
        dropped_by_worker = False
        try:
            if reopen_from is not None:
                # GAP-41: a reopened episode goes straight back to G_FINAL_CUT with the restored state
                return await self._run_reopened(episode_id, reopen_from)
            result = await self._run_with_lock(
                episode_id, beatmap_path, dry_run, False, shots_subset, credit_cap, enable_story_shaping
            )
            return result
        except GeneratorExit:
            # A stopping worker drops its cached runs without evicting them, and the garbage collector
            # later closes this coroutine on whatever thread it is on, possibly during another
            # workflow's activation: a workflow call made now would land in that other workflow.
            # The run itself releases its lock when it ends on a worker that replays it.
            dropped_by_worker = True
            raise
        finally:
            if not dropped_by_worker:
                # Always release lock on exit
                workflow.logger.info(f"Releasing run lock for {episode_id}...")
                try:
                    await workflow.execute_activity(
                        "release_run_lock",
                        args=[episode_id],
                        start_to_close_timeout=timedelta(seconds=10),
                        retry_policy=RetryPolicy(maximum_attempts=3),
                    )
                except Exception as e:
                    workflow.logger.error(f"Failed to release run lock: {e}")
    
    async def _run_with_lock(
        self, episode_id: str, beatmap_path: str | None, dry_run: bool,
        is_canary: bool, shots_subset: list[str] | None, credit_cap: int | None,
        enable_story_shaping: bool = False
    ) -> dict:
        """Execute workflow with run lock held."""
        
        # Upsert episode row (sets live_mode = not dry_run)
        workflow.logger.info(f"Upserting episode {episode_id} (live_mode={not dry_run})")
        await workflow.execute_activity(
            "upsert_episode_activity",
            args=[episode_id, beatmap_path, dry_run],
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
        
        # Initialize credit ledger line with credit_cap (lower of credit_cap and env cap)
        workflow.logger.info(f"Initializing credit ledger for {episode_id} with cap: {credit_cap}")
        await workflow.execute_activity(
            "init_episode_credit_line_activity",
            args=[episode_id, credit_cap],
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
        
        # Initialize budget ledger lines (L1/L2/L3/L4/L7) from gate policy
        workflow.logger.info(f"Initializing budget lines for {episode_id}")
        budget_result = await workflow.execute_activity(
            "init_episode_budget_lines_activity",
            args=[episode_id],
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
        workflow.logger.info(f"Budget lines created: {budget_result.get('lines', [])}")
        
        # Verify all required budget lines exist (fail clearly if missing)
        from hfvg.budget import REQUIRED_BUDGET_LINES
        created_lines = set(budget_result.get('lines', []))
        missing_lines = [line for line in REQUIRED_BUDGET_LINES if line not in created_lines]
        if missing_lines:
            raise ValueError(
                f"Budget initialization failed: missing required lines {missing_lines}. "
                f"Created: {list(created_lines)}"
            )
        
        # Load gate policy via activity (not deterministic in workflow)
        policy_data = await workflow.execute_activity(
            load_gate_policy_activity,
            args=[],
            start_to_close_timeout=timedelta(seconds=10),
        )
        # Store policy data as dict (we only need the data, not GatePolicy methods)
        self.policy = policy_data
        
        workflow.logger.info(f"Starting episode {episode_id} (dry_run={dry_run}, story_shaping={enable_story_shaping})")
        
        # ================================================================
        # STORY SHAPING: Generate story structure before stills (OPT-IN)
        # ================================================================
        if enable_story_shaping:
            workflow.logger.info("=== STORY SHAPING STAGE ===")
            self.state.stage = PipelineStage.SCRIPT
            
            # The wizard brief (run arg genre_brief) sets idea / preset / length; other starts keep the
            # placeholder idea, no preset and the 120 s default
            story_idea = self.state.idea or f"Episode {episode_id}"
            genre_preset = self.state.genre_preset
            target_duration = float(self.state.target_duration_s or 120.0)
            
            workflow.logger.info(f"Generating story shape for: {story_idea}")
            story_result = await workflow.execute_activity(
                "generate_story_shape_activity",
                args=[episode_id, story_idea, genre_preset, target_duration, dry_run],
                start_to_close_timeout=timedelta(minutes=3),
                retry_policy=RetryPolicy(maximum_attempts=2),
            )
            
            self.story_shape = story_result["story_shape"]
            self.story_shape_log.append({
                "action": "generated",
                "dry_run": story_result.get("dry_run", dry_run),
                "model": story_result.get("model_used"),
            })
            workflow.logger.info(f"Story shape generated: {self.story_shape['logline']}")
            
            # Critique the story shape
            workflow.logger.info("Critiquing story shape...")
            critique_result = await workflow.execute_activity(
                "critique_story_shape_activity",
                args=[self.story_shape],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
            
            self.story_shape_critique = critique_result["critique"]
            needs_revision = critique_result["needs_revision"]
            
            workflow.logger.info(
                f"Critique score: {self.story_shape_critique['score']}/100, "
                f"needs_revision: {needs_revision}"
            )
            
            # Automatic revision (max 1 attempt)
            if needs_revision:
                workflow.logger.info("Attempting automatic revision...")
                revision_result = await workflow.execute_activity(
                    "revise_story_shape_activity",
                    args=[self.story_shape, self.story_shape_critique, dry_run],
                    start_to_close_timeout=timedelta(minutes=3),
                    retry_policy=RetryPolicy(maximum_attempts=1),
                )
                
                self.story_shape = revision_result["story_shape"]
                self.story_shape_revision = revision_result
                self.story_shape_log.append({
                    "action": "revised",
                    "changes": revision_result["changes_made"],
                })
                
                # Re-critique
                critique_result = await workflow.execute_activity(
                    "critique_story_shape_activity",
                    args=[self.story_shape],
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(maximum_attempts=1),
                )
                self.story_shape_critique = critique_result["critique"]
                workflow.logger.info(
                    f"Revised critique score: {self.story_shape_critique['score']}/100"
                )
            
            # Wait for story shape approval
            workflow.logger.info("Story shape ready for approval...")
            await workflow.wait_condition(lambda: self.approved_story_shape)
            self.story_shape_log.append({"action": "approved"})
            workflow.logger.info("[APPROVED] Story shape locked")
        else:
            # Story shaping disabled - auto-approve
            self.approved_story_shape = True
            workflow.logger.info("Story shaping disabled (enable_story_shaping=False)")
        
        # ================================================================
        # GATE 1: SHOT PLAN (Beatmap + Credit Plan)
        # ================================================================
        workflow.logger.info("=== GATE 1: SHOT PLAN ===")
        self.state.stage = PipelineStage.SCRIPT
        
        # Parse beatmap via activity (filesystem I/O not allowed in workflow)
        workflow.logger.info("Parsing BEATMAP.md...")
        
        self._beatmap_path = beatmap_path  # GAP-28: a G2 resync re-parses the same package
        self._dry_run = dry_run
        self._shots_subset = list(shots_subset) if shots_subset else None
        self.parsed_beatmap = await workflow.execute_activity(
            parse_beatmap_activity,
            args=[beatmap_path, episode_id, not dry_run],
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
        
        shots = self.parsed_beatmap.get("shots", [])
        workflow.logger.info(f"Parsed {len(shots)} shots from beatmap")
        
        # Assign shots to story beats (only if story shaping is enabled)
        if enable_story_shaping and self.story_shape:
            workflow.logger.info("Assigning shots to story beats...")
            assignment_result = await workflow.execute_activity(
                "assign_shots_to_beats_activity",
                args=[self.story_shape, shots],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
            self.story_shape = assignment_result["story_shape"]
            # Use enriched shots with beat_id and beat_purpose for stills/clips/storyboard
            shots = assignment_result["enriched_shots"]
            # Also update parsed_beatmap shots so storyboard/prompts use enriched data
            self.parsed_beatmap["shots"] = shots
            workflow.logger.info(
                f"Assigned {len(assignment_result['assignments'])} shots to beats; "
                f"shots now carry beat_id and beat_purpose"
            )
        
        # Filter shots by shots_subset if provided
        if shots_subset:
            # Validate all subset IDs exist
            shot_ids = {s["shot_id"] for s in shots}
            unknown_ids = [sid for sid in shots_subset if sid not in shot_ids]
            if unknown_ids:
                raise ValueError(f"Unknown shot IDs in subset: {unknown_ids}")
            
            # Filter to subset
            shots = [s for s in shots if s["shot_id"] in shots_subset]
            workflow.logger.info(f"Filtered to shots_subset: {shots_subset} ({len(shots)} shots)")
        
        # Preflight validation: check ALL inputs before any spend
        workflow.logger.info("Running preflight validation (all inputs)...")
        await workflow.execute_activity(
            "preflight_validate_episode_activity",
            args=[episode_id, shots_subset, not dry_run],
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
        workflow.logger.info("Preflight validation passed")
        
        # Compute G1 credit plan (per-shot and total estimates)
        workflow.logger.info("Computing G1 credit plan from provider estimates...")
        self.state.g1_plan = await workflow.execute_activity(
            compute_g1_plan_activity,
            args=[episode_id, shots, dry_run],
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=RetryPolicy(maximum_attempts=2),
        )
        workflow.logger.info(
            f"G1 plan computed: {self.state.g1_plan['total_credits']} credits, "
            f"${self.state.g1_plan['total_usd']}"
        )
        if self.state.g1_plan.get("preflight_errors"):
            # An approval sent before the plan existed never covers a plan that breaks model limits
            self.approved_g1_shot_plan = False
            workflow.logger.warning(
                f"G1 preflight: {len(self.state.g1_plan['preflight_errors'])} model-limit error(s); "
                "G1 approval is refused until the shots are fixed"
            )
        
        # Calculate total credits from brief (no separate CREDIT-PLAN needed)
        total_video_credits = sum(s.get("video_credits", 0) for s in shots)
        total_still_credits = sum(s.get("still_credits", 0) for s in shots)
        total_credits = total_video_credits + total_still_credits
        
        workflow.logger.info(
            f"Credit plan: {total_credits} credits estimated "
            f"(video: {total_video_credits}, stills: {total_still_credits})"
        )
        
        # Wait for G1_SHOT_PLAN approval
        workflow.logger.info("G1_SHOT_PLAN: Awaiting approval...")
        self.state.current_gate = "G1_SHOT_PLAN"
        await workflow.wait_condition(lambda: self.approved_g1_shot_plan)
        self.passed_gates.append("G1_SHOT_PLAN")
        workflow.logger.info(f"[APPROVED G1] Shot plan locked: {len(shots)} shots")
        
        # G1 approval implies G1.08 credit plan approval (single source of truth)
        if not dry_run:
            workflow.logger.info("Approving G1.08 credit plan (derived from G1_SHOT_PLAN approval)")
            await workflow.execute_activity(
                "approve_g108_activity",
                args=[episode_id],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
        
        # ================================================================
        # Generate Reference Images (Character Sheets, Lineup, etc.)
        # ================================================================
        workflow.logger.info("=== REFERENCE GENERATION ===")
        
        # Load refs to generate from refs.json, filtered by shots_subset
        # In live mode, this will fail if refs.json is missing or needed refs unavailable
        refs_to_generate = await workflow.execute_activity(
            "load_refs_to_generate_activity",
            args=[episode_id, shots_subset, not dry_run],
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
        
        if refs_to_generate:
            workflow.logger.info(f"Generating {len(refs_to_generate)} reference images...")
            
            for ref_spec in refs_to_generate:
                ref_key = ref_spec["key"]
                prompt = ref_spec["prompt"]
                output_path = ref_spec["output_path"]
                version = ref_spec.get("version", 1)
                
                workflow.logger.info(f"Generating ref {ref_key} v{version}")
                
                if ref_spec.get("edit_from"):
                    # Ref edit: a NEW ref made from an existing ref image through the still model
                    # (L1_refs, provider estimate). Only entries with edit_from take this branch,
                    # so histories without it replay unchanged.
                    ref_result = await workflow.execute_activity(
                        "generate_ref_edit_activity",
                        args=[episode_id, ref_key, prompt, output_path, version, ref_spec["edit_from"]],
                        start_to_close_timeout=timedelta(minutes=12),
                        heartbeat_timeout=timedelta(minutes=2),
                        retry_policy=RetryPolicy(
                            maximum_attempts=2,
                            non_retryable_error_types=["QCFailedError", "ValueError"],
                        ),
                    )
                else:
                    ref_result = await workflow.execute_activity(
                        "generate_ref_activity",
                        args=[episode_id, ref_key, prompt, output_path, version],
                        start_to_close_timeout=timedelta(minutes=5),
                        retry_policy=RetryPolicy(
                            maximum_attempts=2,
                            non_retryable_error_types=["QCFailedError"],  # QC failures surface to gate
                        ),
                    )
                
                workflow.logger.info(
                    f"Ref {ref_key} completed: {ref_result['status']}, "
                    f"credits: {ref_result['credits_used']}"
                )
        else:
            workflow.logger.info("No refs to generate")
        
        # ================================================================
        # Generate Stills (before G2)
        # ================================================================
        workflow.logger.info("=== STILLS GENERATION ===")
        self.state.stage = PipelineStage.STILL_GENERATION
        
        # Check for missing refs (internal check, not a human gate)
        if self._needs_new_refs(shots):
            self.missing_refs = self._collect_missing_refs(shots)
            workflow.logger.info(f"Missing refs detected: {self.missing_refs}")
            
            # In live mode, re-check refs after they're uploaded
            if not dry_run:
                rechecked = await workflow.execute_activity(
                    recheck_refs_activity,
                    args=[episode_id, {s["shot_id"]: s.get("ref_keys", []) for s in shots}],
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(maximum_attempts=1),
                )
                shots = self._merge_rechecked_refs(shots, rechecked)
                self.missing_refs = self._collect_missing_refs(shots)
        
        # Get list of anchor shots to skip (they're already approved)
        anchor_stills = await workflow.execute_activity(
            list_anchor_stills,
            args=[episode_id],
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(maximum_attempts=2),
        )
        # Pre-approved start stills (shots.json pre_approved_still, or the anchor shot of an anchor
        # row): launched like every other shot, minus the still spend (hfvg.pre_approved). Before
        # the patch anchor shots were skipped entirely (no clip, no clip-only retry).
        if workflow.patched("pre-approved-stills-v1"):
            self.pre_approved_stills = pre_approved_still_map(shots, anchor_stills)
            shots_to_generate = list(shots)
            if self.pre_approved_stills:
                workflow.logger.info(
                    f"Pre-approved start stills (no still spend): {sorted(self.pre_approved_stills)}")
        else:
            self.pre_approved_stills = {}
            anchor_shot_ids = {a["anchor_shot_id"] for a in anchor_stills}
            shots_to_generate = [s for s in shots if s["shot_id"] not in anchor_shot_ids]
        workflow.logger.info(f"Launching {len(shots_to_generate)} shot workflows...")
        shot_workflow_handles = []
        shot_completion_status = {}  # Track completion: {shot_id: {"done": bool, "success": bool, "error": str?}}
        
        # Track background tasks that monitor child completion (store as instance var for retry access)
        import asyncio
        self.background_tasks = []
        
        async def track_child_completion(shot_id: str, handle, is_retry: bool = False):
            """Background task to await child and record result in state."""
            try:
                result = await handle
                if self._note_still_child_end(handle, result):
                    return  # GAP-26: a superseded still version: not the shot's outcome
                self.shot_outcomes[shot_id] = result if isinstance(result, dict) else {"status": "unknown"}
                # Clear pending_retries if this was a retry child
                if is_retry and shot_id in self.state.pending_retries:
                    self.state.pending_retries.pop(shot_id, None)
                    workflow.logger.info(f"Retry child {shot_id} completed, cleared from pending_retries")
                
                # Check if result indicates failure (Issue B: shot returns failed dict instead of raising)
                if isinstance(result, dict) and result.get("status") in ("failed", "blocked"):
                    # "blocked" = content block escalated to human review (G-REC-1): no asset landed
                    error_detail = result.get("error", "Unknown error")
                    shot_completion_status[shot_id] = {"done": True, "success": False, "error": error_detail}
                    self.state.failed_shots.append({
                        "shot_id": shot_id,
                        "status": "needs_review" if result.get("needs_review") else "failed",
                        "reason": error_detail
                    })
                    workflow.logger.error(f"Shot {shot_id} failed: {error_detail}")
                else:
                    shot_completion_status[shot_id] = {"done": True, "success": True, "result": result}
                    workflow.logger.info(f"Shot {shot_id} completed successfully")
            except Exception as e:
                # Child raised an exception
                error_detail = str(e)
                self.shot_outcomes[shot_id] = {"status": "failed", "error": error_detail}
                
                # Clear pending_retries if this was a retry child
                if is_retry and shot_id in self.state.pending_retries:
                    self.state.pending_retries.pop(shot_id, None)
                    workflow.logger.info(f"Retry child {shot_id} failed with exception, cleared from pending_retries")
                
                shot_completion_status[shot_id] = {"done": True, "success": False, "error": error_detail}
                workflow.logger.error(f"Shot {shot_id} failed: {error_detail}")
                # Record in state for API/query exposure
                self.state.failed_shots.append({
                    "shot_id": shot_id,
                    "status": "failed",
                    "reason": error_detail,
                })
        
        for shot in shots_to_generate:
            shot_plan = shot.copy()
            shot_plan["dry_run"] = dry_run
            if "prompt" not in shot_plan:
                shot_plan["prompt"] = build_prompt_from_shot(shot)
            
            # Enrich prompt with beat context when story shaping is enabled
            shot_plan = enrich_shot_prompts_with_beat_context(shot_plan)
            
            # Apply attempt override if provided (for testing retry behavior)
            shot_id = shot["shot_id"]
            override = self.state.shot_attempt_overrides.get(shot_id, 0)
            
            # Initialize shot_attempts: seed with override if present, else 1 for first-time shots
            if shot_id not in self.state.shot_attempts:
                if override > 0:
                    # Override seeds shot_attempts so retry limits are enforced correctly
                    self.state.shot_attempts[shot_id] = override
                else:
                    self.state.shot_attempts[shot_id] = 1
            
            actual_attempts = self.state.shot_attempts[shot_id]
            
            # Total attempt number for job_id/version
            total_attempt = actual_attempts
            shot_plan["attempt"] = total_attempt
            shot_plan["version"] = total_attempt
            workflow.logger.info(
                f"Starting {shot_id} with attempt={total_attempt} (shot_attempts={actual_attempts}, override={override})"
            )
            
            # Pre-approved start still (or none): the child skips the still submit when set
            if shot_id in self.pre_approved_stills:
                shot_plan["pre_approved_still"] = dict(self.pre_approved_stills[shot_id])
            else:
                shot_plan.pop("pre_approved_still", None)

            # Add parent workflow ID to shot_plan for retry_still_ready signaling
            shot_plan["parent_workflow_id"] = workflow.info().workflow_id
            
            handle = await workflow.start_child_workflow(
                "ShotWorkflow",
                args=[episode_id, shot_plan],
                id=f"{episode_id}-shot-{shot['shot_id']}",
                task_queue=workflow.info().task_queue,
            )
            self.launched_shot_plans[shot_id] = shot_plan
            shot_workflow_handles.append(handle)
            self.shot_results[shot["shot_id"]] = handle
            self._register_still_child(shot_id, total_attempt, f"{episode_id}-shot-{shot['shot_id']}",
                                       handle, shot_plan, "initial")
            
            # Start background task to track completion (is_retry=False for original shots)
            task = asyncio.create_task(track_child_completion(shot["shot_id"], handle, is_retry=False))
            self.background_tasks.append(task)
        
        workflow.logger.info(f"Launched {len(shot_workflow_handles)} shot workflows with background tracking")
        
        # ================================================================
        # GATE 2: SCENE STILLS (All stills + reference sheets)
        # ================================================================
        workflow.logger.info("=== GATE 2: SCENE STILLS ===")
        self.state.current_gate = "G2_SCENE_STILLS"
        
        # Wait for approval OR any child failure
        # Note: This wait returns quickly when any shot fails
        await workflow.wait_condition(
            lambda: self.approved_g2_scene_stills or
            any(status.get("success") == False for status in shot_completion_status.values())
        )
        
        # If we exited because of failures (not approval), surface them
        if not self.approved_g2_scene_stills and len(self.state.failed_shots) > 0:
            failure_msg = f"Gate 2: {len(self.state.failed_shots)} shot(s) failed (approval still required):\n" + "\n".join(
                f"  - {s['shot_id']}: {s['reason']}" for s in self.state.failed_shots
            )
            workflow.logger.error(failure_msg)
        
        # Track shots waiting on hold (succeeded stills but waiting for G2 approval before clips)
        shots_on_hold = []
        for shot in shots:
            shot_id = shot["shot_id"]
            completion = shot_completion_status.get(shot_id)
            if completion and completion.get("done") and completion.get("success"):
                shots_on_hold.append(shot_id)
        
        self.state.shots_on_hold = shots_on_hold
        workflow.logger.info(f"Gate 2: {len(shots_on_hold)} shot(s) waiting on hold for approval")
        
        # Wait for G2 approval (background tasks will clear pending_retries automatically)
        await workflow.wait_condition(lambda: self.approved_g2_scene_stills)
        
        self.passed_gates.append("G2_SCENE_STILLS")
        workflow.logger.info("[APPROVED G2] Scene stills approved")
        
        # Mark the kept shots as approved in the database (G-GATE-1: rejected shots excluded)
        rejected_ids = sorted(
            sid for sid, decision in self.state.shot_decisions.items() if decision == "rejected"
        )
        # A shot a person kept (approved, or a version selected) is approved whatever its row says
        kept_ids = sorted(
            sid for sid in self.shot_results if self.state.shot_decisions.get(sid) != "rejected"
            and (self.state.shot_decisions.get(sid) == "approved" or sid in self.still_selections)
        ) if workflow.patched(G2_KEPT_ROWS_PATCH) else []
        approved_count = await workflow.execute_activity(
            approve_g2_shots,
            args=[episode_id] + ([rejected_ids, kept_ids] if kept_ids else [rejected_ids] if rejected_ids else []),
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(maximum_attempts=2),
        )
        workflow.logger.info(f"Marked {approved_count} shot(s) as approved after G2")
        
        # Clear hold state after approval (shots will be released to clips)
        self.state.shots_on_hold = []
        if self.qc_failed_stills and workflow.patched(QC_FAIL_KEEP_PATCH):
            await self._keep_qc_failed_stills()
        
        # ================================================================
        # Generate Clips
        # ================================================================
        workflow.logger.info("=== CLIP GENERATION ===")
        self.state.stage = PipelineStage.CLIP_GENERATION
        
        # Signal all shot workflows to proceed with clips - except REJECTED stills, which get
        # still_rejected and end without a clip (G-GATE-1: never animated, never charged).
        for shot in shots:
            handle = self.shot_results.get(shot["shot_id"])
            if handle:
                try:
                    if self.state.shot_decisions.get(shot["shot_id"]) != "rejected":
                        await handle.signal("stills_approved")
                    else:
                        await handle.signal(
                            "still_rejected", self.rejection_reasons.get(shot["shot_id"], "rejected at G2")
                        )
                except ApplicationError as e:
                    # Bug #1: If a shot already finished (failed, not retried), signaling it
                    # from inside the workflow fails with ApplicationError of type
                    # "ExternalWorkflowExecutionNotFound" (there is no RPCError in workflow
                    # code). This is normal - just log it. Re-raise anything else.
                    if e.type != "ExternalWorkflowExecutionNotFound":
                        raise
                    workflow.logger.info(
                        f"Could not signal {shot['shot_id']} (already finished): {e}"
                    )
        if workflow.patched("g2-supersede-still-versions-v1"):
            # GAP-26: every other still child of a shot (older re-rolls parked at G2, or the newer
            # one when an earlier version was selected) ends now without a DB write or a clip.
            await self._supersede_unkept_still_versions()
        
        # Safety design: G2 approval validator now refuses while retries are pending,
        # so pending_retries is guaranteed empty here. No 30s timeout wait needed.
        
        workflow.logger.info("Awaiting all clip completions...")
        results = []
        collected: list[tuple[str, object]] = []
        # Use shot_results to get latest handle (includes retries)
        for shot in shots:
            shot_id = shot["shot_id"]
            
            # Rejected shots were sent still_rejected (no clip): no clip result to collect
            if self.state.shot_decisions.get(shot_id) == "rejected":
                workflow.logger.info(f"Skipping clip generation for rejected shot {shot_id}")
                continue
            
            handle = self.shot_results.get(shot["shot_id"])
            if not handle:
                continue
            # Process credit cap raise before each handle check
            await self._process_cap_raise()
            
            result = await handle
            results.append(result)
            collected.append((shot_id, result))
        
        workflow.logger.info(f"All {len(results)} clips completed")
        if workflow.patched("assembly-latest-outcomes-v1"):
            # The background tracker records the same result, but may run after this coroutine
            # resumes: record it here so the first edit already includes the last shot to finish
            # (before, the first G_FINAL_CUT edit could miss it and was only rebuilt as stale).
            for shot_id, result in collected:
                self.shot_outcomes[shot_id] = result if isinstance(result, dict) else {"status": "unknown"}
        
        # ================================================================
        # Picture Assembly (Round 3): mute 9:16 edit of the approved clips + QC
        # ================================================================
        workflow.logger.info("=== PICTURE ASSEMBLY ===")
        self.assembly_shots = list(shots)
        await self._run_picture_assembly(episode_id)
        # Audio + delivery (Round 4): mix under the locked mute picture, deliverables + delivery QC
        if self._delivery_due():
            await self._run_delivery(episode_id)
        
        # ================================================================
        # GATE 3: FINAL CUT
        # ================================================================
        workflow.logger.info("=== GATE 3: FINAL CUT ===")
        # Clip retries (G-RETRY-1) may run while parked here; approval only counts once none is pending,
        # the mute edit is up to date with the latest clips (a landed retry rebuilds it) and its QC is
        # not blocking (FAIL / NEEDS_REVIEW hold the gate until a passing rebuild or a human accept).
        return await self._final_cut_gate_and_report(episode_id, len(shots))

    async def _final_cut_gate_and_report(self, episode_id: str, shots_count: int) -> dict:
        """G_FINAL_CUT loop + run report (shared by a normal run and a GAP-41 reopened run)."""
        self.state.current_gate = "G_FINAL_CUT"
        while True:
            await workflow.wait_condition(
                lambda: self.state.new_credit_cap > 0 or (not (self.pending_clip_retries or self.pending_recompose) and (
                    self._assembly_stale() or self._delivery_due() or (
                        self.approved_g_final_cut and not self._assembly_blocking()
                        and not self._delivery_blocking())
                ))
            )
            if self.state.new_credit_cap > 0:
                # A clip retry parked at the credit cap must be resumable here too (else the gate deadlocks)
                await self._process_cap_raise()
                continue
            if self._assembly_stale():
                workflow.logger.info("[PICTURE LOCK] clips changed since the last edit; re-assembling")
                await self._run_picture_assembly(episode_id)
                continue
            if self._delivery_due():
                workflow.logger.info("[DELIVERY] picture changed or was accepted; rebuilding the delivery")
                await self._run_delivery(episode_id)
                continue
            break
        self.passed_gates.append("G_FINAL_CUT")
        workflow.logger.info("[APPROVED G_FINAL] Final cut approved")
        
        # ================================================================
        # Generate Run Report
        # ================================================================
        workflow.logger.info("=== GENERATING RUN REPORT ===")
        end_time = workflow.now()
        
        # Calculate workflow duration
        from datetime import datetime
        start_time_dt = datetime.fromisoformat(workflow.info().start_time.isoformat())
        end_time_dt = datetime.fromisoformat(end_time.isoformat())
        
        # Collect stage info
        stages = [
            {"stage_name": "SCRIPT", "status": "complete"},
            {"stage_name": "STILL_GENERATION", "status": "complete"},
            {"stage_name": "CLIP_GENERATION", "status": "complete"},
            {"stage_name": "MUTE_EDIT", "status": "complete"},
            {"stage_name": "DELIVERY", "status": "complete",
             "verdict": (self.state.delivery_qc or {}).get("verdict")},
        ]
        
        try:
            report_result = await workflow.execute_activity(
                "generate_run_report",
                args=[
                    episode_id,
                    False,  # is_canary
                    start_time_dt.isoformat(),
                    end_time_dt.isoformat(),
                    None,  # credits_spent: read from the credit ledger by the activity (real value)
                    None,  # credits_cap: read from the credit ledger by the activity (real value)
                    False,  # paused_for_cap
                    shots_count,  # shots_count
                    stages,
                    "complete",  # status
                    None,  # error
                    {
                        "clip_retries": dict(self.clip_retries),
                        "clip_retry_log": [dict(r) for r in self.clip_retry_log],
                        "still_attempts": dict(self.state.shot_attempts),
                        "rejected_at_g2": sorted(
                            s for s, d in self.state.shot_decisions.items() if d == "rejected"
                        ),
                    },
                ],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
            workflow.logger.info(f"Run report saved: {report_result}")
        except Exception as e:
            workflow.logger.warning(f"Failed to generate run report: {e}")
        
        workflow.logger.info(f"✅ Episode {episode_id} complete")
        
        return {
            "episode_id": episode_id,
            "shots": shots_count,
            "status": "complete",
            "passed_gates": self.passed_gates,
            "approvals": {
                "g1_shot_plan": self.approved_g1_shot_plan,
                "g2_scene_stills": self.approved_g2_scene_stills,
                "g_final_cut": self.approved_g_final_cut,
            },
        }
    
    @staticmethod
    def _collect_missing_refs(shots: list[dict]) -> dict[str, list[str]]:
        return {s["shot_id"]: list(s["missing_refs"]) for s in shots if s.get("missing_refs")}

    def _needs_new_refs(self, shots: list[dict]) -> bool:
        """G2.01 is needed when any shot references a ref that is not on disk (planned new ref)."""
        return bool(self._collect_missing_refs(shots))
    
    # Update handlers for gates
    @workflow.update
    async def approve_story_shape(self) -> dict:
        """Approve story shape before shot planning.
        
        Returns:
            dict with status: "approved", score, and story shape summary
        """
        self.approved_story_shape = True
        return {
            "status": "approved",
            "logline": self.story_shape.get("logline") if self.story_shape else None,
            "score": self.story_shape_critique.get("score") if self.story_shape_critique else None,
        }
    
    @approve_story_shape.validator
    def validate_story_shape_approval(self):
        """Validator for story shape approval: checks critique exists and has passing score."""
        if not self.story_shape:
            raise ApplicationError(
                "Cannot approve story shape: story shape not generated yet",
                non_retryable=True,
            )
        if not self.story_shape_critique:
            raise ApplicationError(
                "Cannot approve story shape: critique not run yet",
                non_retryable=True,
            )
    
    @workflow.update
    async def update_story_shape(self, story_shape_dict: dict) -> dict:
        """Update story shape and re-critique.
        
        Args:
            story_shape_dict: Updated StoryShape as dict
            
        Returns:
            dict with updated story_shape, critique, and needs_revision
        """
        result = await workflow.execute_activity(
            "update_story_shape_activity",
            args=[self.state.episode_id, story_shape_dict],
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
        
        self.story_shape = result["story_shape"]
        self.story_shape_critique = result["critique"]
        self.story_shape_log.append({
            "action": "updated",
            "needs_revision": result["needs_revision"],
        })
        
        return result
    
    @update_story_shape.validator
    def validate_story_shape_update(self, story_shape_dict: dict):
        """Validator for story shape update: checks that story shape exists."""
        if not self.story_shape:
            raise ApplicationError(
                "Cannot update story shape: story shape not generated yet",
                non_retryable=True,
            )
        
    @workflow.update
    async def approve_g1_shot_plan(self, override_unavailable_estimates: bool = False) -> dict:
        """Approve shot plan (G1_SHOT_PLAN): Beatmap + credit plan.
        
        Args:
            override_unavailable_estimates: If True, allow approval even when estimates_available=False in live mode
            
        Returns:
            dict with status: "approved"
            
        Raises:
            ApplicationError: If approval is refused (estimates unavailable in live mode without override)
        """
        if override_unavailable_estimates and self.state.g1_plan:
            estimates_available = self.state.g1_plan.get("estimates_available", True)
            if not estimates_available:
                workflow.logger.warning(
                    "G1 approved with override_unavailable_estimates=True despite estimates_available=False"
                )
        
        self.approved_g1_shot_plan = True
        return {"status": "approved"}
    
    @approve_g1_shot_plan.validator
    def validate_g1_approval(self, override_unavailable_estimates: bool = False):
        """Validator for G1 approval: refuses while preflight errors exist (no override: a shot that
        breaks a documented model limit must be fixed, not approved), then checks estimates in live mode."""
        if self._replanning:
            raise ApplicationError(
                "Cannot approve G1 while a shot plan change is being checked; approve again when it is done",
                non_retryable=True,
            )
        preflight_errors = (self.state.g1_plan or {}).get("preflight_errors") or []
        if preflight_errors:
            raise ApplicationError(
                f"Cannot approve G1: {len(preflight_errors)} shot(s) break a model limit. Fix them and "
                "restart the plan:\n" + "\n".join(preflight_errors),
                type="PreflightError",
                non_retryable=True,
            )
        # In live mode, block approval if estimates are unavailable unless explicitly overridden
        # Only check if g1_plan has been computed
        if self.state.g1_plan:
            estimates_available = self.state.g1_plan.get("estimates_available", True)
            dry_run = self.state.g1_plan.get("dry_run", False)  # Default False to be safe
            
            if not dry_run and not estimates_available and not override_unavailable_estimates:
                raise ApplicationError(
                    "Cannot approve G1 in live mode when estimates are unavailable. "
                    "Provider estimate requests failed. Pass override_unavailable_estimates=True to proceed anyway.",
                    non_retryable=True
                )

    def _replan_problem(self, reason: str, running: bool = False) -> str | None:
        """Why replan_shots is not allowed right now (None = allowed). No side effects. ``running``:
        the re-check of the re-plan in progress (its own flag is set)."""
        if self.state.current_gate != "G1_SHOT_PLAN":
            return f"not at G1 gate (current: {self.state.current_gate})"
        if self.approved_g1_shot_plan or "G1_SHOT_PLAN" in self.passed_gates:
            return "G1 already approved; the shot plan is locked"
        if self._replanning and not running:
            return "another shot plan change is being checked; try again in a moment"
        if not (reason or "").strip():
            return "a reason is required"
        return None

    @workflow.update
    async def replan_shots(self, reason: str) -> dict:
        """Put an edited shot plan in force at G1, before approval, without spend: re-parse the
        package (same parser and path as at start), check the difference (plan_replan: the prompts
        and the shots' cast, props and place may change, nothing structural), run the preflight and
        the G1 plan on the result and only then apply it, so the plan waiting for approval, its
        estimates and its preflight errors describe the shots that will run. G1 approval is refused
        while this runs; a refusal changes nothing."""
        problem = self._replan_problem(reason)
        if problem:
            raise ApplicationError(f"Cannot change the shot plan: {problem}", non_retryable=True)
        self._replanning = True
        try:
            episode_id = self.state.episode_id
            try:
                parsed = await workflow.execute_activity(
                    parse_beatmap_activity,
                    args=[self._beatmap_path, episode_id, not self._dry_run],
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(maximum_attempts=1),
                )
                res = plan_replan(self.parsed_beatmap.get("shots", []), parsed.get("shots", []))
                if res["problems"]:
                    raise ApplicationError("Cannot change the shot plan: " + "; ".join(res["problems"][:20]),
                                           non_retryable=True)
                await workflow.execute_activity(
                    "preflight_validate_episode_activity",
                    args=[episode_id, self._shots_subset, not self._dry_run],
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(maximum_attempts=1),
                )
                candidate = [{**s, **res["changes"].get(s["shot_id"], {})}
                             for s in self.parsed_beatmap.get("shots", [])
                             if not self._shots_subset or s["shot_id"] in self._shots_subset]
                g1_plan = await workflow.execute_activity(
                    compute_g1_plan_activity,
                    args=[episode_id, candidate, self._dry_run],
                    start_to_close_timeout=timedelta(minutes=5),
                    retry_policy=RetryPolicy(maximum_attempts=2),
                )
            except ActivityError as e:
                raise ApplicationError(f"Cannot change the shot plan: {e.cause or e}", non_retryable=True) from None
            problem = self._replan_problem(reason, running=True)
            if problem:
                raise ApplicationError(f"Cannot change the shot plan: {problem}", non_retryable=True)
            for shot in self.parsed_beatmap.get("shots", []):
                change = res["changes"].get(shot["shot_id"])
                if change:
                    shot.update(change)
            self.state.g1_plan = g1_plan
            entry = {"reason": reason, "changed": {k: sorted(v) for k, v in res["changes"].items()},
                     "preflight_errors": list(g1_plan.get("preflight_errors") or [])}
            self.replan_log.append(entry)
        finally:
            self._replanning = False
        workflow.logger.info(f"G1 re-plan: {len(entry['changed'])} shot(s) changed ({reason})")
        return {"success": True, "action": "replan_shots", **entry}

    @replan_shots.validator
    def validate_replan_shots(self, reason: str):
        problem = self._replan_problem(reason)
        if problem:
            raise ApplicationError(f"Cannot change the shot plan: {problem}", non_retryable=True)

    @workflow.update
    async def approve_g2_scene_stills(self):
        """Approve scene stills (G2_SCENE_STILLS): All stills + refs."""
        self.approved_g2_scene_stills = True
    
    @approve_g2_scene_stills.validator
    def validate_approve_g2_scene_stills(self):
        """Validator for G2 approval - refuses if any retry is still pending."""
        # Safety: unreviewed retry stills must never go to paid clips
        # If a retry is pending, its new still hasn't been produced and reviewed yet
        if self.state.pending_retries:
            pending_list = ", ".join(self.state.pending_retries.keys())
            raise ApplicationError(
                f"Cannot approve G2 while retry is pending for: {pending_list}. "
                f"Wait for the retry still to complete and be reviewed first.",
                non_retryable=True
            )
        # A flagged still (judge FAIL) is never approved by G2 on its own: a person decides on it first
        undecided = self._undecided_still_flags()
        if undecided:
            raise ApplicationError(
                "Cannot approve G2 before a person decides on "
                + "; ".join(f"{sid} ({why})" for sid, why in sorted(undecided.items()))
                + ". Keep the still (approve the shot or select its version), make it again or reject it.",
                non_retryable=True,
            )

    def _current_still_wid(self, shot_id: str) -> str | None:
        """The workflow id of the shot's current child (the still G2 keeps for it)."""
        return getattr(self.shot_results.get(shot_id), "id", None)

    def _still_flags(self, workflow_id: str | None) -> dict[str, dict]:
        """The flags on one still child's still a person must decide on: {"qc_failed": {...},
        "old_lock": {...}}."""
        flags = {}
        if workflow_id in self.qc_failed_stills:
            flags["qc_failed"] = self.qc_failed_stills[workflow_id]
        if workflow_id in self.old_lock_stills:
            flags["old_lock"] = self.old_lock_stills[workflow_id]
        return flags

    def _still_decided(self, workflow_id: str | None) -> None:
        """A person decided on this child's still (kept, selected or rejected it): its flags are answered."""
        for flag in self._still_flags(workflow_id).values():
            flag["decided"] = True

    def _undecided_still_flags(self) -> dict[str, str]:
        """{shot_id: why} for each shot whose kept still (current child, still waiting at G2) carries a
        flag no person decided on since it was raised."""
        why_for = {"qc_failed": "the QC judge failed its still",
                   "old_lock": "its still was made before a cast lock it shows was revised"}
        out = {}
        for shot_id in self.shot_results:
            wid = self._current_still_wid(shot_id)
            if wid is None or self.still_child_status.get(wid, "running") != "running":
                continue
            open_flags = [why_for[k] for k, f in self._still_flags(wid).items() if not f.get("decided")]
            if open_flags:
                out[shot_id] = " and ".join(open_flags)
        return out

    @workflow.signal
    def still_qc_failed(self, info: dict):
        """From a G2 still child: the QC judge FAILED its still, which now waits at G2 for a person (keep
        it with approve_shot or select_still_version; or retry_shot / reject_shot). A decision made on
        the shot before this verdict does not count for it."""
        info = info if isinstance(info, dict) else {}
        wid, shot_id = str(info.get("workflow_id") or ""), str(info.get("shot_id") or "")
        if not wid or not shot_id:
            return
        issues = [str(i) for i in info.get("issues") or []][:10]
        self.qc_failed_stills[wid] = {"shot_id": shot_id, "version": info.get("version"),
                                      "reason": str(info.get("reason") or "; ".join(issues)),
                                      "issues": issues, "decided": False}
        workflow.logger.info(f"G2: the QC judge failed {shot_id} v{info.get('version')} ({wid}); waiting for a person")

    async def _keep_qc_failed_stills(self) -> None:
        """At G2 approval: each shot that keeps a judge-failed still (a person approved or selected it)
        tells its child, before stills_approved, so the child takes it to a clip."""
        for shot_id in self.shot_results:
            wid = self._current_still_wid(shot_id)
            flag = self.qc_failed_stills.get(wid or "")
            if (not flag or not flag.get("decided") or self.state.shot_decisions.get(shot_id) == "rejected"
                    or self.still_child_status.get(wid, "running") != "running"):
                continue
            try:
                await self.shot_results[shot_id].signal("keep_qc_failed_still")
            except ApplicationError as e:
                if e.type != "ExternalWorkflowExecutionNotFound":
                    raise
                workflow.logger.info(f"Could not tell {wid} its judge-failed still is kept (already finished): {e}")

    def _reject_problem(self, shot_id: str) -> str | None:
        """Why reject_shot(shot_id) is not allowed right now (None = allowed). No side effects."""
        if self.state.current_gate != "G2_SCENE_STILLS":
            return f"not at G2 gate (current: {self.state.current_gate})"
        if self.approved_g2_scene_stills or "G2_SCENE_STILLS" in self.passed_gates:
            return "G2 already approved, clips may be in progress"
        if shot_id not in self.shot_results:
            return "unknown shot (not launched in this episode)"
        if shot_id in self.state.pending_retries:
            return "a retry is pending for this shot; review its new still first"
        return None

    @workflow.update
    async def reject_shot(self, shot_id: str, reason: str) -> dict:
        """
        Reject a shot's still at G2 review (G-GATE-1).

        The rejected shot's child is sent ``still_rejected`` instead of ``stills_approved`` when G2
        is approved, so its still is never animated and no clip is paid for. The shot can be
        retried via retry_shot (clears the rejection; the new still is reviewed at G2 again).

        Args:
            shot_id: Shot ID to reject
            reason: Rejection reason
            
        Returns:
            dict with success status and message
        """
        problem = self._reject_problem(shot_id)
        if problem:  # re-check: state may have moved since the validator ran
            raise ApplicationError(f"Cannot reject {shot_id}: {problem}", non_retryable=True)
        self.state.shot_decisions[shot_id] = "rejected"
        self.rejection_reasons[shot_id] = reason or ""
        self._still_decided(self._current_still_wid(shot_id))
        workflow.logger.info(f"Shot {shot_id} rejected at G2: {reason}")
        
        return {
            "success": True,
            "shot_id": shot_id,
            "action": "rejected",
            "reason": reason,
            "message": f"Shot {shot_id} rejected and will not progress to clips"
        }

    @reject_shot.validator
    def validate_reject_shot(self, shot_id: str, reason: str):
        problem = self._reject_problem(shot_id)
        if problem:
            raise ApplicationError(f"Cannot reject {shot_id}: {problem}", non_retryable=True)

    @workflow.update
    async def approve_shot(self, shot_id: str) -> dict:
        """Per-shot G2 decision "approve" (G-GATE-1 map): record the shot as approved, undoing an earlier
        reject_shot of the same still. Same preconditions as reject_shot (parked at G2, G2 not yet
        approved, no retry pending for the shot). G2 approval itself is still approve_g2_scene_stills."""
        problem = self._reject_problem(shot_id)
        if problem:
            raise ApplicationError(f"Cannot approve {shot_id}: {problem}", non_retryable=True)
        self.state.shot_decisions[shot_id] = "approved"
        self.rejection_reasons.pop(shot_id, None)
        self._still_decided(self._current_still_wid(shot_id))
        workflow.logger.info(f"Shot {shot_id} approved at G2")
        return {"success": True, "shot_id": shot_id, "action": "approved",
                "message": f"Shot {shot_id} approved (goes to clips when G2 is approved)"}

    @approve_shot.validator
    def validate_approve_shot(self, shot_id: str):
        problem = self._reject_problem(shot_id)
        if problem:
            raise ApplicationError(f"Cannot approve {shot_id}: {problem}", non_retryable=True)

    # ---------------------------------------------------------------- GAP-26: still version select

    def _register_still_child(self, shot_id: str, version, workflow_id: str, handle, plan: dict,
                              kind: str) -> None:
        """Remember every still child (pure state, rebuilt on replay where children are started)."""
        try:
            version = int(version) if version is not None else None
        except (TypeError, ValueError):
            version = None
        rows = self.still_version_children.setdefault(shot_id, [])
        rows.append({"version": version, "workflow_id": workflow_id, "kind": kind})
        self.still_version_handles[workflow_id] = handle
        self.still_version_plans[workflow_id] = plan
        self.still_child_status[workflow_id] = "running"

    def _note_still_child_end(self, handle, result) -> bool:
        """Record a still child's terminal status; True when it ended superseded (ignore it)."""
        wid = next((w for w, h in self.still_version_handles.items() if h is handle), None)
        status = result.get("status") if isinstance(result, dict) else "unknown"
        if wid:
            self.still_child_status[wid] = status or "unknown"
        return status == "superseded"

    def _version_child(self, shot_id: str, version: int) -> dict | None:
        """The still child that holds `version` of a shot (the latest child started for it)."""
        rows = [r for r in self.still_version_children.get(shot_id, []) if r["version"] == version]
        return rows[-1] if rows else None

    def _current_still_version(self, shot_id: str) -> int | None:
        handle = self.shot_results.get(shot_id)
        for wid, h in self.still_version_handles.items():
            if h is handle:
                row = next((r for r in self.still_version_children.get(shot_id, []) if r["workflow_id"] == wid), None)
                return row["version"] if row else None
        return None

    def _select_still_problem(self, shot_id: str, version, reason: str) -> str | None:
        """Why select_still_version is not allowed right now (None = allowed). No side effects."""
        if self.state.current_gate != "G2_SCENE_STILLS":
            return f"not at G2 gate (current: {self.state.current_gate})"
        if self.approved_g2_scene_stills or "G2_SCENE_STILLS" in self.passed_gates:
            return "G2 already approved, clips may be in progress"
        if shot_id not in self.shot_results:
            return "unknown shot (not launched in this episode)"
        if shot_id in self.state.pending_retries:
            return "a retry is pending for this shot; review its new still first"
        if shot_id in self.pending_recompose:
            return "a recompose is pending for this shot"
        if not (reason or "").strip():
            return "a reason is required (why this version is kept)"
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            return f"version must be a positive integer, got {version!r}"
        row = self._version_child(shot_id, version)
        if row is None:
            known = sorted({r["version"] for r in self.still_version_children.get(shot_id, [])
                            if r["version"] is not None})
            return f"unknown still version v{version} (versions: {', '.join(f'v{v}' for v in known) or 'none'})"
        status = self.still_child_status.get(row["workflow_id"], "running")
        if status != "running":
            return (f"v{version} ({row['workflow_id']}) already ended with status {status!r}; "
                    f"it has no still waiting for G2")
        return None

    @workflow.update
    async def select_still_version(self, shot_id: str, version: int, reason: str) -> dict:
        """G2 decision: keep still `version` of a shot instead of the latest re-roll (GAP-26).

        The selected version's child becomes the shot's child: it gets stills_approved at G2 and its
        own still (+ _end frame) is animated, recorded in the DB, the manifest (shot_outcomes) and the
        ledger (its own job ids). Every other still child of the shot is sent still_superseded at G2 and
        ends without any write. A later retry_shot makes the new re-roll current again. The API checks
        that the version's file is on disk and passed preflight before calling this."""
        problem = self._select_still_problem(shot_id, version, reason)
        if problem:  # re-check: state may have moved since the validator ran
            raise ApplicationError(f"Cannot select {shot_id} v{version}: {problem}", non_retryable=True)
        row = self._version_child(shot_id, version)
        previous = self._current_still_version(shot_id)
        wid = row["workflow_id"]
        self.shot_results[shot_id] = self.still_version_handles[wid]
        self.launched_shot_plans[shot_id] = self.still_version_plans[wid]
        # a selection is a NEW decision on the shot's still: any rejection of the other version is void
        if self.state.shot_decisions.get(shot_id) == "rejected":
            self.state.shot_decisions.pop(shot_id, None)
            self.rejection_reasons.pop(shot_id, None)
        self.still_selections[shot_id] = {"version": version, "workflow_id": wid, "reason": reason,
                                          "previous_version": previous}
        self._still_decided(wid)
        self.still_selection_log.append({"shot_id": shot_id, "version": version, "workflow_id": wid,
                                         "previous_version": previous, "reason": reason})
        workflow.logger.info(f"G2: {shot_id} keeps still v{version} ({wid}) instead of v{previous}: {reason}")
        return {"success": True, "shot_id": shot_id, "action": "select_still_version", "version": version,
                "workflow_id": wid, "previous_version": previous,
                "message": f"{shot_id} will use still v{version} (clip, end frame, manifest, ledger) at G2"}

    @select_still_version.validator
    def validate_select_still_version(self, shot_id: str, version: int, reason: str):
        problem = self._select_still_problem(shot_id, version, reason)
        if problem:
            raise ApplicationError(f"Cannot select {shot_id} v{version}: {problem}", non_retryable=True)

    def _resync_problem(self, reason: str) -> str | None:
        """Why resync_shot_plans is not allowed right now (None = allowed). No side effects."""
        if self.state.current_gate != "G2_SCENE_STILLS":
            return f"not at G2 gate (current: {self.state.current_gate})"
        if self.approved_g2_scene_stills or "G2_SCENE_STILLS" in self.passed_gates:
            return "G2 already approved, clips may be in progress"
        if self.state.pending_retries:
            return f"still retries pending for: {', '.join(sorted(self.state.pending_retries))}"
        if self.pending_recompose:
            return f"a recompose is pending for: {', '.join(sorted(self.pending_recompose))}"
        if not (reason or "").strip():
            return "a reason is required"
        return None

    @workflow.update
    async def resync_shot_plans(self, reason: str) -> dict:
        """GAP-28: re-parse the episode package (same parser, same path as at start) and put its
        corrected TEXT fields in force at G2, without spend: later still re-rolls use the new
        prompt/end_prompt/clip_prompt/qc_fail_if, and every still child still parked at G2 (every
        version, so a later selection is covered) is sent update_clip_plan so its clip submit and
        clip QC use the new clip_prompt/qc_fail_if. Structural changes are refused (new G1), except
        the revised words of a locked cast look (CAST_REVISION_RESYNC_PATCH): later stills and
        recomposes use them, and each still already made with the old words waits for a person; and
        the new sheet pictures of a locked look (SHEET_REF_RESYNC_PATCH): later still re-rolls send
        them as identity refs (stills already made keep their flags, none are added)."""
        problem = self._resync_problem(reason)
        if problem:
            raise ApplicationError(f"Cannot resync shot plans: {problem}", non_retryable=True)
        parsed = await workflow.execute_activity(
            parse_beatmap_activity,
            args=[self._beatmap_path, self.state.episode_id, not self._dry_run],
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
        problem = self._resync_problem(reason)  # state may have moved during the parse
        if problem:
            raise ApplicationError(f"Cannot resync shot plans: {problem}", non_retryable=True)
        res = plan_resync(self.parsed_beatmap.get("shots", []), parsed.get("shots", []))
        reworded = False
        if res["problems"]:
            # a revised cast lock rewords shot_meta: taken only from the patch on (older resyncs replay refused)
            revised = plan_resync(self.parsed_beatmap.get("shots", []), parsed.get("shots", []), cast_revisions=True)
            if revised["cast_revisions"] and workflow.patched(
                    f"{CAST_REVISION_RESYNC_PATCH}:{workflow.current_update_info().id}"):
                res = revised
                reworded = True
        if res["problems"]:
            # new sheet pictures of a locked look move its cast ref keys: from this patch on (older resyncs
            # replay refused); with reworded cast words only where the patch above took them
            swapped = plan_resync(self.parsed_beatmap.get("shots", []), parsed.get("shots", []),
                                  cast_revisions=reworded, sheet_ref_revisions=True)
            if not swapped["problems"] and swapped["sheet_ref_revisions"] and workflow.patched(
                    f"{SHEET_REF_RESYNC_PATCH}:{workflow.current_update_info().id}"):
                res = swapped
        if res["problems"]:
            raise ApplicationError("Cannot resync shot plans: " + "; ".join(res["problems"][:20]),
                                   non_retryable=True)
        signalled: list[str] = []
        for sid, ch in res["changes"].items():
            for shot in self.parsed_beatmap.get("shots", []):
                if shot["shot_id"] == sid:
                    shot.update(ch)
            clip = clip_fields(ch)
            if not clip:
                continue
            self.clip_plan_updates[sid] = {**self.clip_plan_updates.get(sid, {}), **clip}
            if sid in self.launched_shot_plans:
                self.launched_shot_plans[sid] = {**self.launched_shot_plans[sid], **clip}
            for row in self.still_version_children.get(sid, []):
                wid = row["workflow_id"]
                if wid in self.still_version_plans:
                    self.still_version_plans[wid] = {**self.still_version_plans[wid], **clip}
                h = self.still_version_handles.get(wid)
                if h is None or self.still_child_status.get(wid, "running") != "running":
                    continue
                try:
                    await h.signal("update_clip_plan", clip)
                    signalled.append(wid)
                except ApplicationError as e:
                    if e.type != "ExternalWorkflowExecutionNotFound":
                        raise
                    workflow.logger.info(f"Could not update clip plan of {wid} (already finished): {e}")
        entry = {"reason": reason, "changed": {k: sorted(v) for k, v in res["changes"].items()},
                 "signalled": signalled}
        if res.get("cast_revisions"):
            for revs in res["cast_revisions"].values():
                for r in revs:
                    self.cast_clause_revisions[f"{r['character']}:{r['version']}"] = r["after"]
            entry["cast_revisions"] = res["cast_revisions"]
            entry["old_lock_stills"] = self._flag_old_lock_stills(sorted(res["cast_revisions"]))
        if res.get("sheet_ref_revisions"):
            entry["sheet_ref_revisions"] = res["sheet_ref_revisions"]
        self.resync_log.append(entry)
        workflow.logger.info(f"G2 resync: {len(res['changes'])} shot(s) changed, {len(signalled)} child(ren) updated")
        return {"success": True, "action": "resync_shot_plans", **entry}

    @resync_shot_plans.validator
    def validate_resync_shot_plans(self, reason: str):
        problem = self._resync_problem(reason)
        if problem:
            raise ApplicationError(f"Cannot resync shot plans: {problem}", non_retryable=True)

    def _flag_old_lock_stills(self, shot_ids: list[str]) -> dict[str, list[str]]:
        """After a resync took revised cast words for these shots: each of their still children still
        waiting at G2 whose plan carries other words for a locked character than the ones in force
        (cast_clause_revisions) waits for a person (old_lock), even one decided on before.
        {shot_id: [workflow ids]}."""
        words = self.cast_clause_revisions
        flagged: dict[str, list[str]] = {}
        for shot_id in shot_ids:
            for row in self.still_version_children.get(shot_id, []):
                wid = row["workflow_id"]
                if self.still_child_status.get(wid, "running") != "running":
                    continue
                meta = (self.still_version_plans.get(wid) or {}).get("shot_meta") or {}
                names = [c.get("name") or c.get("character") for c in meta.get("cast") or []
                         if isinstance(c, dict) and c.get("locked")
                         and words.get(f"{c.get('character')}:{c.get('version')}", c.get("clause")) != c.get("clause")]
                if names:
                    self.old_lock_stills[wid] = {"shot_id": shot_id, "version": row.get("version"),
                                                 "characters": names, "decided": False}
                    flagged.setdefault(shot_id, []).append(wid)
        return flagged

    def _revised_cast_meta(self, shot_meta: dict | None) -> dict | None:
        """shot_meta with the words of each locked cast entry a resync revised (cast_clause_revisions)."""
        words = self.cast_clause_revisions
        if not words or not isinstance(shot_meta, dict) or not isinstance(shot_meta.get("cast"), list):
            return shot_meta
        cast = [{**c, "clause": words[f"{c.get('character')}:{c.get('version')}"]}
                if isinstance(c, dict) and c.get("locked") and f"{c.get('character')}:{c.get('version')}" in words
                else c for c in shot_meta["cast"]]
        return {**shot_meta, "cast": cast}

    @workflow.query
    def clip_plans(self) -> dict:
        """Per launched shot: the clip prompt + qc_fail_if the kept still's clip will use."""
        out = {}
        for sid, plan in self.launched_shot_plans.items():
            out[sid] = {"version": self._current_still_version(sid),
                        "clip_prompt": plan.get("clip_prompt") or plan.get("prompt"),
                        "clip_prompt_is_still_prompt": not plan.get("clip_prompt"),
                        "qc_fail_if": list(plan.get("qc_fail_if") or []),
                        "resynced": sorted(self.clip_plan_updates.get(sid, {}))}
        return out

    async def _supersede_unkept_still_versions(self) -> None:
        for shot_id, rows in self.still_version_children.items():
            kept = self.shot_results.get(shot_id)
            for row in rows:
                wid = row["workflow_id"]
                h = self.still_version_handles.get(wid)
                if h is None or h is kept or self.still_child_status.get(wid) != "running":
                    continue
                sel = self.still_selections.get(shot_id)
                why = (f"G2 kept v{sel['version']} ({sel['workflow_id']})" if sel
                       else "G2 kept the latest still version")
                try:
                    await h.signal("still_superseded", why)
                except ApplicationError as e:
                    if e.type != "ExternalWorkflowExecutionNotFound":
                        raise
                    workflow.logger.info(f"Could not supersede {wid} (already finished): {e}")

    def _max_still_child_version(self, shot_id: str) -> int:
        """GAP-48: highest version any G2 still child (initial or retry, superseded or not) used for this
        shot. A recompose must number past it, or it reuses a retry's version and overwrites that retry's
        outputs/<shot>/still_v<N>.jpg (V04 r8: retry1..3 = v2..v4, recompose took v2 then v3)."""
        return max((int(r.get("version") or 0) for r in self.still_version_children.get(shot_id, [])),
                   default=0)

    @staticmethod
    def seedance_resolution_of(params: dict | None) -> str | None:
        """GAP-50: the Seedance resolution a clip will actually render at (None = tier default / not
        Seedance), so the round-budget pre-check estimates the routed price, not the 1080p default."""
        params = params or {}
        if params.get("model") == "seedance" and params.get("seedance_resolution"):
            return str(params["seedance_resolution"])
        return None

    # GAP-74 cutover: restores decided before this instant keep the GAP-49 behaviour so recorded
    # histories replay unchanged (workflow.now() is deterministic). Not workflow.patched(): the SDK
    # memoizes the first answer per run (GAP-69), which would leave the fix inert in a running episode.
    GAP74_CUTOVER = datetime(2026, 10, 28, 20, 46, 0, tzinfo=timezone.utc)

    def _gap74_active(self) -> bool:
        if not workflow.in_workflow():
            return True
        return workflow.now() >= self.GAP74_CUTOVER

    def _stale_restore(self, shot_id: str) -> dict | None:
        """GAP-74: the shot's last restore brought back an older save than the outcome its latest
        recompose replaced, and the shot still has that restored clip -> the restore entry."""
        target = self.recompose_replaced.get(shot_id) or {}
        last = next((e for e in reversed(self.outcome_restore_log) if e.get("shot_id") == shot_id), None)
        if not target or not last or last.get("replaced_by") == target.get("replaced_by"):
            return None
        if (self.shot_outcomes.get(shot_id) or {}).get("clip_path") != last.get("restored_clip"):
            return None
        return last

    def _restore_outcome_problem(self, shot_id: str, reason: str) -> str | None:
        if not (reason or "").strip():
            return "a reason is required"
        if "G_FINAL_CUT" in self.passed_gates:
            return "final cut already approved"
        if shot_id in self.pending_recompose:
            return "a recompose is pending for this shot"
        if shot_id in self.pending_clip_retries:
            return "a clip retry is pending for this shot"
        if self._gap74_active():
            target = self.recompose_replaced.get(shot_id)
            if not target or target.get("restored"):
                return "no accepted pre-recompose outcome recorded for this shot"
            if ((self.shot_outcomes.get(shot_id) or {}).get("status") == "completed"
                    and self._stale_restore(shot_id) is None):
                return "the current outcome is accepted (completed); restore only backs out an unaccepted recompose"
            return None
        saved = self.pre_recompose_outcomes.get(shot_id)
        if not saved:
            return "no accepted pre-recompose outcome recorded for this shot"
        if (self.shot_outcomes.get(shot_id) or {}).get("status") == "completed":
            return "the current outcome is accepted (completed); restore only backs out an unaccepted recompose"
        return None

    @workflow.update
    async def restore_pre_recompose_outcome(self, shot_id: str, reason: str) -> dict:
        """GAP-49: back out a recompose whose clip failed review: the shot's outcome, plan and clip takes
        return to the accepted ones the recompose replaced, so the edit uses the accepted clip again
        (before, the shot dropped out of the edit as needs_review with no route back). No spend."""
        problem = self._restore_outcome_problem(shot_id, reason)
        if problem:
            raise ApplicationError(f"Cannot restore {shot_id}: {problem}", non_retryable=True)
        if self._gap74_active():
            # GAP-74: back out to exactly what the latest recompose replaced (any status; a non-completed
            # one leaves the shot out of the edit so its edit_plan reuse clip applies again), or correct a
            # stale GAP-49 restore of an older save
            stale = self._stale_restore(shot_id)
            saved = self.recompose_replaced[shot_id]
            saved["restored"] = True
            if (self.pre_recompose_outcomes.get(shot_id) or {}).get("replaced_by") == saved.get("replaced_by"):
                self.pre_recompose_outcomes.pop(shot_id, None)
        else:
            stale = None
            saved = self.pre_recompose_outcomes.pop(shot_id)
        replaced = self.shot_outcomes.get(shot_id) or {}
        self.shot_outcomes[shot_id] = dict(saved["outcome"])
        if saved.get("plan"):
            self.launched_shot_plans[shot_id] = dict(saved["plan"])
        self.clip_takes[shot_id] = dict(saved.get("clip_takes") or {})
        if saved.get("acceptance"):
            self.clip_review_acceptances[shot_id] = saved["acceptance"]
        elif stale is not None:
            self.clip_review_acceptances.pop(shot_id, None)
        self.state.failed_shots = [fs for fs in self.state.failed_shots if fs.get("shot_id") != shot_id]
        entry = {"shot_id": shot_id, "reason": reason.strip(), "replaced_by": saved.get("replaced_by"),
                 "backed_out_clip": replaced.get("clip_url"), "restored_clip": saved["outcome"].get("clip_path")}
        if self._gap74_active():
            entry["restored_status"] = saved["outcome"].get("status")
            if stale is not None:
                entry["corrects_stale_restore"] = stale.get("replaced_by")
        self.outcome_restore_log.append(entry)
        workflow.logger.warning(f"Outcome of {shot_id} restored to its pre-recompose clip: {reason}")
        return {"success": True, "action": "outcome_restored", **entry}

    @restore_pre_recompose_outcome.validator
    def validate_restore_pre_recompose_outcome(self, shot_id: str, reason: str):
        problem = self._restore_outcome_problem(shot_id, reason)
        if problem:
            raise ApplicationError(f"Cannot restore {shot_id}: {problem}", non_retryable=True)

    @workflow.query
    def still_versions(self) -> dict:
        """Per shot: every still child (version, workflow id, status), the current one and any selection."""
        out = {}
        for shot_id, rows in self.still_version_children.items():
            out[shot_id] = {
                "current_version": self._current_still_version(shot_id),
                "selection": self.still_selections.get(shot_id),
                "versions": [{**r, "status": self.still_child_status.get(r["workflow_id"], "running"),
                              "flags": sorted(self._still_flags(r["workflow_id"]))}
                             for r in rows],
            }
        return out

    def _still_flags_view(self) -> dict[str, dict]:
        """Per shot whose kept still carries flags: {"workflow_id", <flag>: {..., "decided"}}."""
        out = {}
        for shot_id in self.shot_results:
            wid = self._current_still_wid(shot_id)
            flags = self._still_flags(wid)
            if flags:
                out[shot_id] = {"workflow_id": wid, **{k: dict(v) for k, v in flags.items()}}
        return out

    @workflow.query
    def still_version_plan(self, shot_id: str, version: int) -> dict | None:
        """The plan a still version's child was started with (prompt, refs, shot_meta, params)."""
        row = self._version_child(shot_id, int(version))
        if row is None:
            return None
        plan = self.still_version_plans.get(row["workflow_id"]) or {}
        return {"shot_id": shot_id, "version": row["version"], "workflow_id": row["workflow_id"],
                "status": self.still_child_status.get(row["workflow_id"], "running"),
                "prompt": plan.get("prompt"), "refs": plan.get("refs", []),
                "shot_meta": plan.get("shot_meta"), "params": plan.get("params", {}),
                "end_prompt": plan.get("end_prompt"), "missing_refs": plan.get("missing_refs")}
    
    def _clip_review_problem(self, shot_id: str, reason: str, clip_path: str | None,
                             take: int | None = None, failed_retry_take: bool = True) -> str | None:
        """Why accept_clip_review must be refused (None = allowed).

        GAP-67 (ep05v2 r12 V22): a clip retry that LANDED NOTHING (refused or failed in the child, no
        clip_url) leaves the shot 'failed'; the shot then dropped out of the edit and its earlier
        landed takes could not be kept. With ``take`` given, a 'failed' outcome WITHOUT a clip is now
        accepted too (keep an earlier landed take); a failed outcome that has a clip still is not."""
        if not (reason or "").strip():
            return "a reason is required"
        if self.assembly_sig is None:
            return "clips are not collected yet (accept after the first edit is assembled)"
        if "G_FINAL_CUT" in self.passed_gates:
            return "final cut already approved"
        if shot_id in self.pending_clip_retries:
            return "a clip retry is pending for this shot"
        outcome = self.shot_outcomes.get(shot_id)
        if not outcome:
            return "no clip outcome for this shot"
        if self.state.shot_decisions.get(shot_id) == "rejected":
            return "still was rejected at G2"
        # A clip that LANDED (paid) but failed a technical clip QC check ("QC failed: ...", e.g. a
        # provider returning 720x1276 for 720x1280) is terminal without escalation; a reviewer may
        # keep it the same way as a needs_review clip instead of paying for a retry.
        fail_reason = str(outcome.get("error") or next(
            (fs.get("reason") or fs.get("error") or "" for fs in self.state.failed_shots
             if isinstance(fs, dict) and fs.get("shot_id") == shot_id), ""))
        landed_qc_fail = outcome.get("status") == "failed" and fail_reason.startswith("QC failed:")
        retry_landed_nothing = (failed_retry_take and take is not None and outcome.get("status") == "failed"
                                and not outcome.get("clip_url"))
        if outcome.get("status") != "needs_review" and not landed_qc_fail and not retry_landed_nothing:
            return f"shot status is {outcome.get('status')!r}, not 'needs_review'"
        if not outcome.get("clip_url") and not retry_landed_nothing:
            return "no clip landed for this shot"
        if take is not None:
            takes = self.clip_takes.get(shot_id) or {}
            chosen = takes.get(int(take))
            if chosen is None:
                return f"no clip take {take} for this shot (takes: {sorted(takes)})"
            # GAP-79b: a take rebuilt from saved state (reopen-from-saved) carries no clip_url (the
            # provider URL died with the history) but its local file is the accepted clip of record
            landed = chosen.get("clip_url") or (chosen.get("restored_from") == "saved_state"
                                                and chosen.get("status") == "completed")
            if not (landed and chosen.get("clip_path")):
                return f"clip take {take} has no landed clip with a local file"
            return None
        if not (outcome.get("clip_path") or clip_path):
            return "no local clip file recorded for this shot"
        return None

    @workflow.update
    async def accept_clip_review(self, shot_id: str, reason: str, clip_path: str | None = None,
                                 take: int | None = None) -> dict:
        """Human review of a clip escalated as needs_review (e.g. qc_fail_if rows with no checker):
        keep the clip as is. The shot becomes completed with the reviewer's reason recorded, the
        edit goes stale and is re-assembled with it at G_FINAL_CUT. No spend. ``clip_path`` (the
        local file, resolved by the API from the shot child) is only used when the outcome has none."""
        problem = self._clip_review_problem(
            shot_id, reason, clip_path, take,
            failed_retry_take=take is not None and workflow.patched("gap67-accept-take-after-failed-retry-v1"))
        if problem:
            raise ApplicationError(f"Cannot accept clip for {shot_id}: {problem}", non_retryable=True)
        outcome = dict(self.shot_outcomes[shot_id])
        previous_status = outcome.get("status")
        if take is not None:
            # GAP-18: keep an EARLIER take (e.g. the original when the paid retry came out worse)
            outcome = dict(self.clip_takes[shot_id][int(take)])
            clip_path = None
        review = {"reason": reason.strip(), "previous_status": previous_status,
                  "qc_constraints": outcome.get("qc_constraints"), "clip_url": outcome.get("clip_url"),
                  "take": take}
        outcome["status"] = "completed"
        outcome["clip_path"] = outcome.get("clip_path") or clip_path
        outcome["clip_review"] = review
        self.shot_outcomes[shot_id] = outcome
        self.clip_review_acceptances[shot_id] = review
        self.state.failed_shots = [fs for fs in self.state.failed_shots if fs.get("shot_id") != shot_id]
        workflow.logger.warning(f"Clip {shot_id} kept by reviewer (was needs_review): {reason}")
        return {"success": True, "shot_id": shot_id, "action": "clip_accepted",
                "clip_path": outcome["clip_path"],
                "message": f"Clip {shot_id} accepted; the edit is rebuilt with it"}

    @accept_clip_review.validator
    def validate_accept_clip_review(self, shot_id: str, reason: str, clip_path: str | None = None,
                                    take: int | None = None):
        problem = self._clip_review_problem(shot_id, reason, clip_path, take)
        if problem:
            raise ApplicationError(f"Cannot accept clip for {shot_id}: {problem}", non_retryable=True)

    # ---------------------------------------------------------------- picture assembly helpers
    def _assembly_plan(self) -> tuple[list[dict], dict[str, str], list[str], list[dict]]:
        """Edit plan from the LATEST shot outcomes, in shot order: completed, non-rejected shots with
        their trims. Returns (entries, clip_paths, completed shots without a local clip, excluded)."""
        entries: list[dict] = []
        paths: dict[str, str] = {}
        missing: list[str] = []
        excluded: list[dict] = []
        for shot in self.assembly_shots:
            sid = shot["shot_id"]
            outcome = self.shot_outcomes.get(sid) or {}
            if self.state.shot_decisions.get(sid) == "rejected" or outcome.get("status") == "rejected":
                excluded.append({"shot_id": sid, "status": "rejected"})
                continue
            override = self.edit_overrides.get(sid) or {}
            if override.get("drop"):
                excluded.append({"shot_id": sid, "status": "dropped", "reason": override.get("reason")})
                continue
            if outcome.get("status") != "completed":
                excluded.append({"shot_id": sid, "status": outcome.get("status") or "missing"})
                continue
            path = outcome.get("clip_path")
            if not path:
                missing.append(sid)
                continue
            params = shot.get("params") or {}
            duration = float(params.get("duration", 5.0))
            trim = shot.get("trim") or {}
            entries.append({
                "shot_id": sid,
                "duration": duration,
                "trim_in": float(override.get("trim_in", trim.get("in", 0.0))),
                "trim_out": float(override.get("trim_out", trim.get("out", duration))),
            })
            paths[sid] = path
        return entries, paths, missing, excluded

    def _canvas_args(self) -> list[str]:
        """Trailing canvas_aspect argument of assemble_mute_edit / mix_and_deliver: the aspect most
        of the edit's shots are generated in. Empty for 9:16 and for a workflow without shot plans,
        so those calls keep their old inputs."""
        shots = getattr(self, "assembly_shots", None) or []
        canvas = episode_aspect((s.get("params") or {}).get("aspect_ratio") for s in shots)
        return [] if canvas == PORTRAIT else [canvas]

    def _assembly_signature(self) -> list:
        sig = []
        for shot in self.assembly_shots:
            o = self.shot_outcomes.get(shot["shot_id"]) or {}
            row = [shot["shot_id"], o.get("status"), o.get("clip_url"), o.get("clip_path"),
                   self.state.shot_decisions.get(shot["shot_id"])]
            if shot["shot_id"] in self.edit_overrides:  # GAP-22 (absent: same signature as before)
                row.append(dict(self.edit_overrides[shot["shot_id"]]))
            sig.append(row)
        # GAP-29: an edit-plan change (reused clip, dissolve) is not visible in the clip outcomes; a
        # reviewer rebuild request bumps the signature (absent: same signature as before).
        if self.edit_rebuilds:
            sig = sig + [["edit_rebuilds", len(self.edit_rebuilds)]]
        if self.assembly_rebuilds:
            sig = sig + [["rebuilds", len(self.assembly_rebuilds)]]
        return sig

    @workflow.signal
    def request_edit_rebuild(self, reason: str):
        """GAP-29: re-assemble the mute edit for unchanged clips after an edit_plan.json change (a
        reused clip or a dissolve added). Picture only, no spend; the delivery follows the new edit.
        Ignored without a reason, before the first edit, or after G_FINAL_CUT."""
        if not (reason or "").strip():
            self.final_cut_refusals.append("edit rebuild ignored: a reason is required")
            return
        if "G_FINAL_CUT" in self.passed_gates:
            self.final_cut_refusals.append("edit rebuild ignored: G_FINAL_CUT already passed")
            return
        if self.assembly_sig is None:
            self.final_cut_refusals.append("edit rebuild ignored: no edit assembled yet")
            return
        self.edit_rebuilds.append({"reason": reason.strip(), "after_edit_version": self.assembly_version})
        workflow.logger.warning(f"[PICTURE LOCK] edit rebuild requested by reviewer: {reason}")

    def _assembly_stale(self) -> bool:
        """The clips changed (e.g. a clip retry landed) since the edit was last assembled."""
        return self.assembly_sig is not None and self._assembly_signature() != self.assembly_sig

    @workflow.signal
    def request_assembly_rebuild(self, reason: str):
        """Re-assemble the mute edit from the same clips after an edit-recipe change (e.g. a longer
        SH10 tail hold to absorb VO drift). No generation spend. The new edit's QC hold and the
        delivery run again. Ignored without a reason, before the first edit or after G_FINAL_CUT."""
        if not (reason or "").strip():
            self.final_cut_refusals.append("assembly rebuild ignored: a reason is required")
            return
        if "G_FINAL_CUT" in self.passed_gates or self.assembly_sig is None:
            self.final_cut_refusals.append("assembly rebuild ignored: no edit yet or G_FINAL_CUT passed")
            return
        self.assembly_rebuilds.append({"reason": reason.strip(), "after_assembly_version": self.assembly_version})
        workflow.logger.warning(f"[PICTURE LOCK] re-assembly requested by reviewer: {reason}")

    def _assembly_blocking(self) -> bool:
        qc = self.state.assembly_qc or {}
        return bool(qc.get("blocking")) and self.state.assembly_acceptance is None

    async def _run_picture_assembly(self, episode_id: str) -> None:
        """Assemble the mute edit from the approved clips, run its QC and record both in state.

        Never silently skipped: a completed shot without a local clip, an assembly error or a QC that
        cannot verify (e.g. no headcount counter) end in a blocking NEEDS_REVIEW verdict; a still-only
        shot or a headcount mismatch is a blocking FAIL. WATCH is recorded for the
        reviewer. NO_CLIPS (every shot rejected/failed, each already escalated) and DRY_RUN
        (placeholder clips) are recorded verdicts, not passes on pixels, and do not block."""
        self.state.stage = PipelineStage.MUTE_EDIT
        self.assembly_sig = self._assembly_signature()
        self.assembly_version += 1
        self.state.assembly_acceptance = None  # an acceptance applies to one edit only
        entries, paths, missing, excluded = self._assembly_plan()
        for sid, path in paths.items():
            self.state.output_paths.setdefault(sid, {})["clip"] = path
        qc: dict
        result: dict | None = None
        if missing:
            qc = {"verdict": "NEEDS_REVIEW",
                  "reason": f"completed shot(s) without a local clip file: {', '.join(missing)}"}
        elif not entries:
            # Every shot was rejected or failed (each already escalated per shot in failed_shots):
            # nothing to edit. Recorded and shown at G_FINAL_CUT; not a QC verdict on pixels.
            qc = {"verdict": "NO_CLIPS",
                  "reason": "no approved clips to assemble (all shots rejected/failed; see failed_shots)"}
        else:
            workflow.logger.info(f"Assembling {len(entries)} clips into the mute edit")
            try:
                # GAP-68 (ep05v2 r12): a RIFE retime of ~800 frames runs ~4-5 s/frame on the CPU box,
                # i.e. over an hour for one assembly, so the 30-min attempt cap killed every attempt
                # mid-shot (the per-shot cache survives, but each attempt lost its partial shot).
                # Heartbeats (2 min) still catch a hung attempt; the cap now only bounds a live one.
                # GAP-69 (r12): no workflow.patched() here. The Python SDK memoizes patched() per run,
                # so in a run whose history already scheduled this activity (replayed without a marker)
                # it stays False for every later rebuild and the 180-min cap never applied (548 was
                # scheduled with 1800 s). Activity timeouts are not part of replay determinism (only the
                # command type / activity type are matched), so the cap is plain and applies to every
                # assembly scheduled from now on; already-scheduled attempts keep their recorded timeout.
                assembly_cap = ASSEMBLY_RIFE_CAP_MIN
                result = await workflow.execute_activity(
                    assemble_mute_edit,
                    args=[episode_id, entries, paths, None, *self._canvas_args()],
                    start_to_close_timeout=timedelta(minutes=assembly_cap),
                    heartbeat_timeout=timedelta(minutes=2),
                    retry_policy=RetryPolicy(maximum_attempts=3, initial_interval=timedelta(seconds=1),
                                             maximum_interval=timedelta(seconds=10)),
                )
                self.state.assembly_path = result["assembly_path"]
                self.state.assembly_manifest = result["manifest"]
                metas = {}
                for shot in self.assembly_shots:
                    if shot["shot_id"] in paths:
                        metas[shot["shot_id"]] = shot.get("shot_meta") or {}
                # Per-episode continuity_hard_checks (shots.json); absent -> the 4-arg call as before
                hard_checks = ((self.parsed_beatmap or {}).get("episode_options") or {}).get("continuity_hard_checks")
                qc = await workflow.execute_activity(
                    check_assembly_qc,
                    args=[result["assembly_path"], result["manifest"], episode_id, metas]
                    + ([hard_checks] if hard_checks is not None else []),
                    start_to_close_timeout=timedelta(minutes=15),
                    heartbeat_timeout=timedelta(minutes=2),
                    retry_policy=RetryPolicy(maximum_attempts=3, initial_interval=timedelta(seconds=1),
                                             maximum_interval=timedelta(seconds=10)),
                )
            except ActivityError as e:
                qc = {"verdict": "NEEDS_REVIEW", "reason": f"mute edit / QC failed: {e.cause or e}"}
        qc = dict(qc)
        qc["blocking"] = qc["verdict"] in ("FAIL", "NEEDS_REVIEW")
        qc["escalate"] = qc["verdict"] == "NEEDS_REVIEW" or bool(qc.get("escalate"))
        qc["excluded_shots"] = excluded
        qc["clip_watch_shots"] = sorted(
            sid for sid in paths
            if ((self.shot_outcomes.get(sid) or {}).get("clip_motion") or {}).get("verdict") == "WATCH"
        )
        qc["edit_version"] = self.assembly_version
        self.state.assembly_qc = qc
        if qc["blocking"]:
            workflow.logger.error(f"[PICTURE LOCK] mute edit QC {qc['verdict']}: {qc['reason']} (G_FINAL_CUT held)")
            if self.approved_g_final_cut:  # an approval sent before this verdict does not count
                self.approved_g_final_cut = False
                self.final_cut_refusals.append(
                    f"approval withdrawn: assembly QC {qc['verdict']}: {qc['reason']}")
        else:
            if qc["verdict"] == "WATCH" or qc["clip_watch_shots"]:
                workflow.logger.warning(f"[PICTURE LOCK] mute edit QC WATCH (review): {qc.get('reason')}")
            self.state.stage = PipelineStage.PICTURE_LOCK
            workflow.logger.info(f"[PICTURE LOCK] mute edit QC {qc['verdict']}")

    def _picture_seconds(self) -> float:
        """Mute-picture length: the rendered edit's total_duration, else the sum of the manifest's
        trimmed segments (dry assembly), else the planned trim windows. Never a flat default."""
        manifest = self.state.assembly_manifest or {}
        total = float(manifest.get("total_duration") or 0.0)
        if total > 0:
            return round(total, 3)
        segs = [float(c.get("seg_s") or 0.0) for c in manifest.get("clips") or []]
        if segs and sum(segs) > 0:
            return round(sum(segs), 3)
        planned = 0.0
        for shot in self.assembly_shots:
            duration = float((shot.get("params") or {}).get("duration", 5.0))
            trim = shot.get("trim") or {}
            planned += max(0.0, float(trim.get("out", duration)) - float(trim.get("in", 0.0)))
        return round(planned, 3)

    def _assembly_view(self) -> dict:
        return {
            "path": self.state.assembly_path,
            "picture_seconds": self._picture_seconds() if self.assembly_sig is not None else None,
            "manifest": dict(self.state.assembly_manifest or {}),
            "qc": dict(self.state.assembly_qc or {}),
            "acceptance": dict(self.state.assembly_acceptance) if self.state.assembly_acceptance else None,
            "blocking": self._assembly_blocking(),
            "stale": self._assembly_stale(),
            "edit_version": self.assembly_version,
        }

    # ---------------------------------------------------------------- audio + delivery (Round 4)
    def _delivery_signature(self) -> list:
        # A reviewer rebuild request (request_delivery_rebuild) bumps the signature so the current
        # picture is delivered again with the edited audio plan; [v, path] is unchanged without one.
        sig = [self.assembly_version, self.state.assembly_path]
        return sig + [len(self.delivery_rebuilds)] if self.delivery_rebuilds else sig

    @workflow.signal
    def request_delivery_rebuild(self, reason: str):
        """Rebuild the delivery for the current picture after an audio-plan edit (logo, subtitles,
        phone encode). Generated audio is reused by content hash; a new TTS/SFX/music call happens
        only if the plan's generation inputs changed (still guarded). Ignored after G_FINAL_CUT."""
        if not (reason or "").strip():
            self.final_cut_refusals.append("delivery rebuild ignored: a reason is required")
            return
        if "G_FINAL_CUT" in self.passed_gates:
            self.final_cut_refusals.append("delivery rebuild ignored: G_FINAL_CUT already passed")
            return
        self.delivery_rebuilds.append({"reason": reason.strip(), "after_delivery_version": self.delivery_version})
        workflow.logger.warning(f"[DELIVERY] rebuild requested by reviewer: {reason}")

    def _delivery_due(self) -> bool:
        """A delivery is (re)built for each usable picture: current (not stale), not blocking (or
        accepted by a reviewer), and not already delivered for this edit version."""
        if self.assembly_sig is None or self._assembly_stale() or self._assembly_blocking():
            return False
        return self.delivery_sig != self._delivery_signature()

    def _delivery_blocking(self) -> bool:
        qc = self.state.delivery_qc or {}
        return bool(qc.get("blocking")) and self.state.delivery_acceptance is None

    async def _resolve_audio_inputs(self, episode_id: str, plan: dict, picture_s: float) -> dict:
        """Locked / library files or ElevenLabs generation for every VO line, SFX cue and music bed."""
        policy = RetryPolicy(maximum_attempts=3, initial_interval=timedelta(seconds=1),
                             maximum_interval=timedelta(seconds=10))
        plan = dict(plan)
        
        # Fetch episode owner's user_id once for all audio jobs (cheap activity call).
        # Replay compatibility: old histories skip this and fall back to legacy user attribution.
        user_id = None
        if workflow.patched("audio-user-id-lookup"):
            from hfvg.activities import get_episode_user_id_activity
            user_id = await workflow.execute_activity(
                get_episode_user_id_activity,
                args=[episode_id],
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=policy,
            )
        
        dry_inputs: list[str] = []
        vo = dict(plan.get("vo") or {})
        lines = []
        for line in vo.get("lines") or []:
            res = await workflow.execute_activity(
                "generate_voiceover",
                args=[episode_id, line.get("text") or "", line.get("voice_id") or vo.get("voice_id") or "",
                      vo.get("model") or "eleven_v3", line["id"], line.get("path"), 1, user_id],
                start_to_close_timeout=timedelta(minutes=5), heartbeat_timeout=timedelta(minutes=1),
                retry_policy=policy,
            )
            if res.get("dry_run"):
                dry_inputs.append(f"vo:{line['id']}")
            lines.append({**line, "path": res["path"]})
        vo["lines"] = lines
        plan["vo"] = vo
        cues = []
        for cue in plan.get("sfx") or []:
            res = await workflow.execute_activity(
                "generate_sfx",
                args=[episode_id, cue.get("prompt") or "", min(30.0, max(0.5, float(cue["dur"]))), cue["id"],
                      cue.get("path"), user_id],
                start_to_close_timeout=timedelta(minutes=5), heartbeat_timeout=timedelta(minutes=1),
                retry_policy=policy,
            )
            if res.get("dry_run"):
                dry_inputs.append(f"sfx:{cue['id']}")
            cues.append({**cue, "path": res["path"]})
        plan["sfx"] = cues
        if plan.get("music"):
            music = dict(plan["music"])
            length = min(300.0, max(3.0, picture_s - float(music.get("offset_s", 0.0))))
            res = await workflow.execute_activity(
                "generate_music",
                args=[episode_id, music.get("prompt") or "", length, music.get("model") or "music_v1",
                      music.get("id") or "music", music.get("path"), user_id],
                start_to_close_timeout=timedelta(minutes=10), heartbeat_timeout=timedelta(minutes=2),
                retry_policy=policy,
            )
            if res.get("dry_run"):
                dry_inputs.append("music")
            music["path"] = res["path"]
            plan["music"] = music
        plan["dry_inputs"] = dry_inputs
        return plan

    async def _run_delivery(self, episode_id: str) -> None:
        """Audio round + delivery for the current picture, then delivery QC.

        A missing plan / input file, a mix error or an unverifiable QC is a blocking NEEDS_REVIEW;
        a measured miss (loudness, true peak, duration, streams, subs, size) is a blocking FAIL.
        Both hold G_FINAL_CUT until a passing rebuild or a human accept_delivery_qc(reason).
        DRY_RUN (stand-in picture or inputs) is recorded and does not block."""
        # state.stage stays PICTURE_LOCK (the picture is locked while audio is built); the audio
        # round's own phase is reported in get_state()["delivery"]["phase"].
        self.delivery_phase = PipelineStage.AUDIO.value
        self.delivery_sig = self._delivery_signature()
        self.delivery_version += 1
        self.state.delivery_acceptance = None  # an acceptance applies to one delivery only
        self.state.delivery_manifest = {}
        self.state.delivery_paths = {}
        aqc = self.state.assembly_qc or {}
        path = self.state.assembly_path
        qc: dict
        if aqc.get("verdict") == "NO_CLIPS" or not path:
            qc = {"verdict": "NO_PICTURE", "reason": "no assembled picture to deliver (see assembly QC)"}
        else:
            picture_s = self._picture_seconds()
            # Dry: the planned length drives the stand-in picture and the music bed. Live: the
            # rendered picture is probed (None keeps the 4-arg semantics unchanged).
            picture_arg = picture_s if (self.state.assembly_manifest or {}).get("dry_run") else None
            policy = RetryPolicy(maximum_attempts=3, initial_interval=timedelta(seconds=1),
                                 maximum_interval=timedelta(seconds=10))
            try:
                plan = await workflow.execute_activity(
                    load_audio_plan, args=[episode_id, None],
                    start_to_close_timeout=timedelta(minutes=1), retry_policy=policy,
                )
                plan = await self._resolve_audio_inputs(episode_id, plan, picture_s)
                self.delivery_phase = PipelineStage.FINAL_MIX.value
                manifest = await workflow.execute_activity(
                    mix_and_deliver, args=[episode_id, path, plan, picture_arg, *self._canvas_args()],
                    start_to_close_timeout=timedelta(minutes=60), heartbeat_timeout=timedelta(minutes=2),
                    retry_policy=policy,
                )
                self.state.delivery_manifest = manifest
                self.state.delivery_paths = dict(manifest.get("paths") or {})
                self.delivery_phase = PipelineStage.DELIVERY.value
                qc = await workflow.execute_activity(
                    check_delivery_qc, args=[episode_id, manifest, plan, picture_arg],
                    start_to_close_timeout=timedelta(minutes=15), heartbeat_timeout=timedelta(minutes=2),
                    retry_policy=policy,
                )
            except ActivityError as e:
                qc = {"verdict": "NEEDS_REVIEW", "reason": f"audio / delivery failed: {e.cause or e}"}
        qc = dict(qc)
        self.delivery_phase = "done"
        qc["blocking"] = qc["verdict"] in ("FAIL", "NEEDS_REVIEW")
        qc["delivery_version"] = self.delivery_version
        qc["edit_version"] = self.assembly_version
        qc.setdefault("reason", ", ".join(qc.get("failed") or []) or None)
        self.state.delivery_qc = qc
        for name, out in (self.state.delivery_paths or {}).items():
            if name in ("master_subs", "nosubs", "phone", "mix_wav"):
                self.state.output_paths.setdefault("delivery", {})[name] = out
        if qc["blocking"]:
            workflow.logger.error(f"[DELIVERY] QC {qc['verdict']}: {qc['reason']} (G_FINAL_CUT held)")
            if self.approved_g_final_cut:  # an approval sent before this verdict does not count
                self.approved_g_final_cut = False
                self.final_cut_refusals.append(
                    f"approval withdrawn: delivery QC {qc['verdict']}: {qc['reason']}")
        else:
            workflow.logger.info(f"[DELIVERY] QC {qc['verdict']}")

    def _delivery_view(self) -> dict:
        return {
            "paths": dict(self.state.delivery_paths or {}),
            "manifest": dict(self.state.delivery_manifest or {}),
            "qc": dict(self.state.delivery_qc or {}),
            "acceptance": dict(self.state.delivery_acceptance) if self.state.delivery_acceptance else None,
            "blocking": self._delivery_blocking(),
            "due": self._delivery_due(),
            "delivery_version": self.delivery_version,
            "phase": self.delivery_phase,
        }

    @workflow.signal
    def accept_delivery_qc(self, reason: str):
        """Human review of a blocking delivery QC verdict (FAIL / NEEDS_REVIEW): accept it with a
        reason so G_FINAL_CUT can be approved. Applies to the current delivery only."""
        qc = self.state.delivery_qc or {}
        if not (reason or "").strip():
            self.final_cut_refusals.append("delivery QC acceptance ignored: a reason is required")
            return
        if not qc.get("blocking"):
            self.final_cut_refusals.append("delivery QC acceptance ignored: no blocking verdict to accept")
            return
        self.state.delivery_acceptance = {
            "reason": reason.strip(), "verdict": qc.get("verdict"), "delivery_version": self.delivery_version,
        }
        workflow.logger.warning(f"Delivery QC {qc.get('verdict')} accepted by reviewer: {reason}")

    @workflow.signal
    async def approve_g_final_cut(self):
        """Approve final cut (G_FINAL_CUT): After edit.

        Ignored (and recorded in final_cut_refusals) while a clip retry is still running: the
        reviewer has not seen the replacement clip yet. Send the approval again once it landed.
        """
        if self.pending_clip_retries:
            pending = ", ".join(sorted(self.pending_clip_retries))
            self.final_cut_refusals.append(f"clip retry pending for: {pending}")
            workflow.logger.warning(f"Final cut approval ignored: clip retry pending for {pending}")
            return
        if self.pending_recompose:
            pending = ", ".join(sorted(self.pending_recompose))
            self.final_cut_refusals.append(f"recompose pending for: {pending}")
            workflow.logger.warning(f"Final cut approval ignored: recompose pending for {pending}")
            return
        if self._assembly_blocking():
            qc = self.state.assembly_qc
            refusal = f"assembly QC {qc.get('verdict')}: {qc.get('reason')}"
            self.final_cut_refusals.append(refusal)
            workflow.logger.warning(f"Final cut approval ignored: {refusal}")
            return
        if self._delivery_blocking():
            dqc = self.state.delivery_qc
            refusal = f"delivery QC {dqc.get('verdict')}: {dqc.get('reason')}"
            self.final_cut_refusals.append(refusal)
            workflow.logger.warning(f"Final cut approval ignored: {refusal}")
            return
        self.approved_g_final_cut = True

    @workflow.signal
    def reject_g_final_cut(self, reason: str):
        """Reviewer rejects the final cut at G_FINAL_CUT: recorded with the edit / delivery versions it
        applies to; any earlier approval is withdrawn and the gate stays held. The fix is a clip retry
        (rebuilds the edit and the delivery) or a new delivery; then approve again."""
        if self.state.current_gate != "G_FINAL_CUT" or "G_FINAL_CUT" in self.passed_gates:
            self.final_cut_refusals.append("final cut rejection ignored: not parked at G_FINAL_CUT")
            return
        if not (reason or "").strip():
            self.final_cut_refusals.append("final cut rejection ignored: a reason is required")
            return
        self.approved_g_final_cut = False
        self.final_cut_rejections.append({
            "reason": reason.strip(), "edit_version": self.assembly_version,
            "delivery_version": self.delivery_version,
        })
        workflow.logger.warning(f"Final cut rejected by reviewer: {reason}")

    @workflow.signal
    def accept_assembly_qc(self, reason: str):
        """Human review of a blocking mute-edit QC verdict (FAIL / NEEDS_REVIEW): accept it with a
        reason so G_FINAL_CUT can be approved. Applies to the current edit only (a rebuild resets it)."""
        qc = self.state.assembly_qc or {}
        if not (reason or "").strip():
            self.final_cut_refusals.append("assembly QC acceptance ignored: a reason is required")
            return
        if not qc.get("blocking"):
            self.final_cut_refusals.append("assembly QC acceptance ignored: no blocking verdict to accept")
            return
        self.state.assembly_acceptance = {
            "reason": reason.strip(), "verdict": qc.get("verdict"), "edit_version": self.assembly_version,
        }
        workflow.logger.warning(f"Assembly QC {qc.get('verdict')} accepted by reviewer: {reason}")
    
    @workflow.signal
    def raise_credit_cap(self, new_cap: int):
        """
        Raise credit cap and resume paused run.
        
        Signal handler just sets flags - actual work done in main loop.
        """
        self.state.credit_cap_raised = True
        self.state.new_credit_cap = new_cap
    
    async def _process_cap_raise(self) -> None:
        """Apply a pending raise_credit_cap: update the ledger cap, resume every shot child (including
        clip-retry children) parked at the cap. Called from the clip loop and the G_FINAL_CUT loop."""
        while self.state.credit_cap_raised and self.state.new_credit_cap > 0:
            new_cap = self.state.new_credit_cap
            workflow.logger.info(f"Processing credit cap raise to {new_cap}")
            await workflow.execute_activity(
                update_credit_cap_activity,
                args=[self.state.episode_id, new_cap],
                start_to_close_timeout=timedelta(seconds=30),
            )
            handles = dict(self.shot_results)
            for retry_shot_id, retry_wf_id in self.pending_clip_retries.items():
                handles[f"{retry_shot_id}-clipretry"] = workflow.get_external_workflow_handle(retry_wf_id)
            for rc_shot_id, rc in self.pending_recompose.items():
                handles[f"{rc_shot_id}-recompose"] = workflow.get_external_workflow_handle(rc["workflow_id"])
            for cap_shot_id, shot_handle in handles.items():
                try:
                    await shot_handle.signal("resume_after_cap_raise")
                    workflow.logger.info(f"Signaled cap raise to shot {cap_shot_id}")
                except Exception as e:
                    workflow.logger.warning(f"Failed to signal shot {cap_shot_id}: {e}")
            if self.state.new_credit_cap == new_cap:  # a newer raise that arrived meanwhile loops again
                self.state.new_credit_cap = 0

    @workflow.signal
    async def resume_balance(self):
        """Resume all shot children after balance top-up when paused_insufficient_balance."""
        workflow.logger.info("Processing balance resume signal")
        handles = dict(self.shot_results)
        for retry_shot_id, retry_wf_id in self.pending_clip_retries.items():
            handles[f"{retry_shot_id}-clipretry"] = workflow.get_external_workflow_handle(retry_wf_id)
        for rc_shot_id, rc in self.pending_recompose.items():
            handles[f"{rc_shot_id}-recompose"] = workflow.get_external_workflow_handle(rc["workflow_id"])
        for shot_id, shot_handle in handles.items():
            try:
                await shot_handle.signal("resume_balance")
                workflow.logger.info(f"Signaled balance resume to shot {shot_id}")
            except Exception as e:
                workflow.logger.warning(f"Failed to signal shot {shot_id}: {e}")

    @workflow.signal
    def retry_still_ready(self, shot_id: str, attempt: int):
        """
        Signal from retry child: its still has landed (produced and available for review).
        
        This signal clears pending_retries for this shot, allowing G2 approval.
        The design: G2 approval requires all retry stills to be produced and reviewed.
        The retry child sends this after producing its still(s) and BEFORE waiting for
        stills_approved. G2 approval then counts as reviewing that still.
        
        Args:
            shot_id: Shot ID whose retry still is ready
            attempt: Attempt number (for logging/verification)
        """
        rc = self.pending_recompose.get(shot_id)
        if rc is not None and int(attempt) == int(rc["version"]):
            # GAP-21: the recompose still landed; it now waits for recompose_decision
            rc["still_ready"] = True
            workflow.logger.info(f"Recompose still ready for {shot_id} (v{attempt}); awaiting decision")
            return
        if shot_id in self.state.pending_retries:
            workflow.logger.info(f"Retry still ready for {shot_id} (attempt {attempt}), clearing pending_retries")
            self.state.pending_retries.pop(shot_id, None)
        else:
            workflow.logger.warning(f"retry_still_ready called for {shot_id} but not in pending_retries")
    
    @workflow.update
    async def retry_shot(self, shot_id: str, prompt_append: str | None = None,
                         max_retries: int | None = None) -> dict:
        """
        Retry a failed shot (only valid while parked at G1/G2 for a shot in failed_shots).

        ``prompt_append`` (optional, owner/Studio wording) is appended to this retry's prompt only
        (still and its later clip); the base shot plan is unchanged. It is recorded on the launched
        plan as ``prompt_amendments`` and in the update result.
        
        Re-runs only that shot's still child, respects credit/USD cap and smoke gate,
        enforces the retry limit in the validator (see validate_retry_shot): ``max_retries``, the
        episode's own limit sent by the caller, else MAX_SHOT_RETRIES from config,
        uses NEW idempotency key per attempt, moves shot from failed_shots back to running
        then to done or failed, and records attempts in episode state.
        
        Args:
            shot_id: Shot ID to retry
            
        Returns:
            dict with status: "queued" | "refused", reason if refused
        
        Raises:
            ApplicationError: If retry is refused (validation failed)
        """
        # Workers before the validator applied MAX_SHOT_RETRIES here, inside the history: an update
        # they recorded (no marker) replays against the limit of that time. A newer update passed
        # the validator, so its replay does not depend on MAX_SHOT_RETRIES at all.
        recorded_before_validator = not workflow.patched(
            f"{RETRY_SHOT_LIMIT_PATCH}:{workflow.current_update_info().id}")
        refusal = self._retry_shot_refusal(
            shot_id, prompt_append, config.LEGACY_MAX_SHOT_RETRIES if recorded_before_validator else None)
        if refusal:  # re-check: state may have moved since the validator ran
            workflow.logger.error(refusal)
            raise ApplicationError(refusal, non_retryable=True)

        attempt_count = self.state.shot_attempts.get(shot_id, 0)
        failed_shot = next((fs for fs in self.state.failed_shots if fs["shot_id"] == shot_id), None)
        
        # Remove from failed_shots and increment attempt count
        self.state.failed_shots = [fs for fs in self.state.failed_shots if fs["shot_id"] != shot_id]
        self.state.shot_attempts[shot_id] = attempt_count + 1
        
        workflow.logger.info(f"Retrying {shot_id} (attempt {self.state.shot_attempts[shot_id]})")
        
        # Find the shot plan from parsed beatmap
        shot_plan = None
        for shot in self.parsed_beatmap.get("shots", []):
            if shot["shot_id"] == shot_id:
                shot_plan = shot.copy()
                break
        
        if not shot_plan:
            workflow.logger.error(f"Cannot retry {shot_id}: not found in beatmap")
            raise ApplicationError(
                f"Cannot retry {shot_id}: shot not found in beatmap",
                non_retryable=True
            )
        
        # Pre-approved start still: a retry after a failure (e.g. file fixed) reuses it; a retry
        # after the owner REJECTED it at G2 generates a new still (normal paid path).
        if shot_id in self.pre_approved_stills and self.state.shot_decisions.get(shot_id) != "rejected":
            shot_plan["pre_approved_still"] = dict(self.pre_approved_stills[shot_id])
        else:
            shot_plan.pop("pre_approved_still", None)

        # Pass attempt number and version into shot_plan
        actual_attempts = self.state.shot_attempts[shot_id]
        shot_plan["attempt"] = actual_attempts
        shot_plan["version"] = actual_attempts
        
        # Build prompt if missing
        if "prompt" not in shot_plan:
            from hfvg.episode_parser import build_prompt_from_shot
            shot_plan["prompt"] = build_prompt_from_shot(shot_plan)
        if prompt_append is not None:
            shot_plan["prompt"], amendment = amend_prompt(shot_plan["prompt"], prompt_append)
            shot_plan["prompt_amendments"] = list(shot_plan.get("prompt_amendments", [])) + [amendment]
            workflow.logger.info(f"Retry {shot_id}: prompt amended (+{len(amendment)} chars)")
        
        # Enrich with beat context (must happen after prompt building and amendments)
        shot_plan = enrich_shot_prompts_with_beat_context(shot_plan)
        
        # Launch new still child with NEW idempotency key (include attempt number)
        # Original = attempt 1, first retry = attempt 2 (-r1), second retry = attempt 3 (-r2)
        # Workflow ID uses retry number (attempts - 1): retry1, retry2, etc.
        retry_num = self.state.shot_attempts[shot_id] - 1
        workflow_id = f"{self.state.episode_id}-shot-{shot_id}-retry{retry_num}"
        
        # Add parent workflow ID to shot_plan for retry_still_ready signaling
        shot_plan_with_parent = dict(shot_plan)
        shot_plan_with_parent["parent_workflow_id"] = workflow.info().workflow_id
        
        try:
            handle = await workflow.start_child_workflow(
                "ShotWorkflow",
                args=[self.state.episode_id, shot_plan_with_parent],
                id=workflow_id,
                task_queue=workflow.info().task_queue,
            )
            
            # Update shot_results to track latest handle
            self.shot_results[shot_id] = handle
            self.launched_shot_plans[shot_id] = shot_plan_with_parent
            self._register_still_child(shot_id, shot_plan_with_parent.get("version"), workflow_id,
                                       handle, shot_plan_with_parent, "retry")
            self.still_selections.pop(shot_id, None)  # a new re-roll is the current version again
            # A retried still is a NEW still: any G2 rejection of the old one no longer applies
            self.state.shot_decisions.pop(shot_id, None)
            self.rejection_reasons.pop(shot_id, None)
            
            # Track pending retry in workflow state for deterministic checking
            # Completion will be checked via background task that clears pending_retries
            self.state.pending_retries[shot_id] = workflow_id
            
            # Create background task to track retry completion and clear pending_retries
            # Use the track_child_completion function from the main shot loop (redefine locally)
            import asyncio
            
            async def track_retry_completion():
                """Background task to await retry child and clear pending_retries."""
                try:
                    result = await handle
                    if self._note_still_child_end(handle, result):
                        self.state.pending_retries.pop(shot_id, None)
                        return  # GAP-26: superseded still version: not the shot's outcome
                    self.shot_outcomes[shot_id] = result if isinstance(result, dict) else {"status": "unknown"}
                    # Clear pending_retries when retry completes
                    self.state.pending_retries.pop(shot_id, None)
                    workflow.logger.info(f"Retry child {shot_id} completed, cleared from pending_retries")
                    
                    # Check if result indicates failure
                    if isinstance(result, dict) and result.get("status") in ("failed", "blocked"):
                        error_detail = result.get("error", "Unknown error")
                        self.state.failed_shots.append({
                            "shot_id": shot_id,
                            "status": "needs_review" if result.get("needs_review") else "failed",
                            "reason": error_detail
                        })
                        workflow.logger.error(f"Retry shot {shot_id} failed: {error_detail}")
                except Exception as e:
                    # Retry child raised an exception
                    error_detail = str(e)
                    self.state.pending_retries.pop(shot_id, None)
                    workflow.logger.info(f"Retry child {shot_id} failed with exception, cleared from pending_retries")
                    self.state.failed_shots.append({
                        "shot_id": shot_id,
                        "status": "failed",
                        "reason": f"Retry child error: {error_detail}"
                    })
                    workflow.logger.error(f"Retry shot {shot_id} failed: {error_detail}")
            
            # Start the background task
            retry_task = asyncio.create_task(track_retry_completion())
            self.background_tasks.append(retry_task)
            
            workflow.logger.info(f"Retry child started for {shot_id}: {workflow_id}")
            
            return {"status": "queued", "workflow_id": workflow_id,
                    "prompt_amendments": shot_plan.get("prompt_amendments", [])}
            
        except Exception as e:
            workflow.logger.error(f"Failed to start retry child for {shot_id}: {e}")
            # Re-add to failed_shots if it was there before
            if failed_shot:
                self.state.failed_shots.append(failed_shot)
            raise ApplicationError(
                f"Failed to start retry for {shot_id}: {str(e)}",
                non_retryable=True
            )

    @retry_shot.validator
    def validate_retry_shot(self, shot_id: str, prompt_append: str | None = None,
                            max_retries: int | None = None):
        # A refusal here is not recorded in the history, so the limit can change for running
        # episodes: the episode's own limit (sent with the update), else the worker's MAX_SHOT_RETRIES.
        problem = retry_limit_problem(max_retries)
        refusal = f"Cannot retry {shot_id}: {problem}" if problem else self._retry_shot_refusal(
            shot_id, prompt_append, config.MAX_SHOT_RETRIES if max_retries is None else max_retries)
        if refusal:
            raise ApplicationError(refusal, non_retryable=True)

    def _retry_shot_refusal(self, shot_id: str, prompt_append: str | None,
                            max_retries: int | None) -> str | None:
        """Why retry_shot(shot_id, prompt_append) is refused right now (None = allowed), checked in the
        order the handler has always used (recorded refusals replay through it). ``max_retries`` None
        skips the retry limit. No side effects."""
        if prompt_append is not None:
            if not isinstance(prompt_append, str) or not prompt_append.strip():
                return f"Cannot retry {shot_id}: prompt_append must be non-empty text"
            if len(prompt_append) > 1000:
                return f"Cannot retry {shot_id}: prompt_append over 1000 characters"
        # Must be parked at G1 or G2, and G2 must not be approved yet (clips have started)
        if self.state.current_gate not in ("G1_SHOT_PLAN", "G2_SCENE_STILLS"):
            return f"Cannot retry {shot_id}: not at G1 or G2 gate (current: {self.state.current_gate})"
        if "G2_SCENE_STILLS" in self.passed_gates:
            return f"Cannot retry {shot_id}: G2 already approved, too late to retry stills"
        # Immediate duplicates first, so a double click reads "already in progress", not the limit
        if shot_id in self.state.pending_retries:
            return f"Cannot retry {shot_id}: retry already in progress"
        if max_retries is not None:
            # shot_attempts counts the original too: max_retries retries = max_retries + 1 attempts
            attempt_count = self.state.shot_attempts.get(shot_id, 0)
            if attempt_count > max_retries:  # Already exceeded retry limit
                return f"Max retries ({max_retries}) exceeded for shot {shot_id}"
        if shot_id not in self.state.shot_attempts and not any(
                fs["shot_id"] == shot_id for fs in self.state.failed_shots):
            return f"Cannot retry {shot_id}: shot not in failed_shots"
        return None
    
    def _end_backfill_problem(self, shot_id: str) -> str | None:
        """Why retry_end_still(shot_id) is not allowed right now (None = allowed). No side effects."""
        if self.state.current_gate != "G2_SCENE_STILLS":
            return f"not parked at G2 (current: {self.state.current_gate})"
        if self.approved_g2_scene_stills or "G2_SCENE_STILLS" in self.passed_gates:
            return "G2 already approved"
        if shot_id in self.state.pending_retries:
            return "a retry/backfill is already pending"
        failed = next((fs for fs in self.state.failed_shots if fs["shot_id"] == shot_id), None)
        if not failed:
            return "shot not in failed_shots"
        if not str(failed.get("reason", "")).startswith("End still failed"):
            return f"shot failed for another reason ({failed.get('reason')!r}); use retry_shot"
        plan = next((s for s in (self.parsed_beatmap or {}).get("shots", []) if s["shot_id"] == shot_id), None)
        if not plan:
            return "shot not found in the shot plan"
        if not (plan.get("params") or {}).get("end_frame"):
            return "shot has no end frame"
        return None

    @workflow.update
    async def retry_end_still(self, shot_id: str, end_prompt: str | None = None) -> dict:
        """Backfill ONLY the _end still of a shot whose start still landed but whose _end failed.

        Unlike retry_shot this never resubmits the start: it resolves the start still that already
        landed for the current attempt (free status lookup), then starts a ShotWorkflow child
        {ep}-shot-{shot}-end{n} with the SAME attempt/version and reuse_start_still, so the only paid
        call is the _end still (lead ref = that start still; deterministic job id
        still-{ep}-{shot}_end-r{attempt-1}-lead<sha8>[...]). The shot then goes through the normal
        review -> retry_still_ready -> wait-for-G2 path; G2 stays a human decision. Refused if an _end
        with a lead ref was already submitted for this attempt (no retries).
        """
        problem = self._end_backfill_problem(shot_id)
        if problem:   # re-check: state may have moved since the validator ran
            raise ApplicationError(f"Cannot backfill {shot_id}_end: {problem}", non_retryable=True)
        attempt = self.state.shot_attempts.get(shot_id, 1)
        plan = next(s for s in self.parsed_beatmap.get("shots", []) if s["shot_id"] == shot_id)
        n = self.end_backfills.get(shot_id, 0) + 1
        workflow_id = f"{self.state.episode_id}-shot-{shot_id}-end{n}"
        self.state.pending_retries[shot_id] = workflow_id   # blocks G2 and duplicate calls meanwhile
        pre_approved = self.pre_approved_stills.get(shot_id)
        start = None
        if not pre_approved:
            try:
                start = await workflow.execute_activity(
                    "resolve_landed_start_still",
                    args=[self.state.episode_id, shot_id, attempt, attempt],
                    start_to_close_timeout=timedelta(seconds=60),
                    retry_policy=RetryPolicy(maximum_attempts=1),
                )
            except Exception as e:
                self.state.pending_retries.pop(shot_id, None)
                cause = getattr(e, "cause", None) or e
                raise ApplicationError(f"Cannot backfill {shot_id}_end: {cause}", non_retryable=True)

        shot_plan = dict(plan)
        if "prompt" not in shot_plan:
            from hfvg.episode_parser import build_prompt_from_shot
            shot_plan["prompt"] = build_prompt_from_shot(shot_plan)
        if end_prompt:
            shot_plan["end_prompt"] = end_prompt
        shot_plan["attempt"] = attempt
        shot_plan["version"] = attempt
        shot_plan["parent_workflow_id"] = workflow.info().workflow_id
        
        # Enrich with beat context
        shot_plan = enrich_shot_prompts_with_beat_context(shot_plan)
        if pre_approved:
            # the pre-approved start is free to re-prepare; only the _end still is paid
            shot_plan["pre_approved_still"] = dict(pre_approved)
        else:
            shot_plan.pop("pre_approved_still", None)
            shot_plan["reuse_start_still"] = {"url": start["url"], "job_id": start["job_id"]}
        failed_before = [fs for fs in self.state.failed_shots if fs["shot_id"] == shot_id]
        try:
            handle = await workflow.start_child_workflow(
                "ShotWorkflow",
                args=[self.state.episode_id, shot_plan],
                id=workflow_id,
                task_queue=workflow.info().task_queue,
            )
        except Exception as e:
            self.state.pending_retries.pop(shot_id, None)
            raise ApplicationError(f"Failed to start _end backfill for {shot_id}: {e}", non_retryable=True)
        self.end_backfills[shot_id] = n
        self.state.failed_shots = [fs for fs in self.state.failed_shots if fs["shot_id"] != shot_id]
        self.shot_results[shot_id] = handle
        self.launched_shot_plans[shot_id] = shot_plan
        self._register_still_child(shot_id, attempt, workflow_id, handle, shot_plan, "end_backfill")
        self.still_selections.pop(shot_id, None)

        async def track_backfill():
            try:
                result = await handle
                if self._note_still_child_end(handle, result):
                    self.state.pending_retries.pop(shot_id, None)
                    return  # GAP-26: superseded still version
                self.shot_outcomes[shot_id] = result if isinstance(result, dict) else {"status": "unknown"}
                self.state.pending_retries.pop(shot_id, None)
                if isinstance(result, dict) and result.get("status") == "failed":
                    self.state.failed_shots.append(
                        {"shot_id": shot_id, "status": "failed", "reason": result.get("error", "Unknown error")})
                    workflow.logger.error(f"_end backfill for {shot_id} failed: {result.get('error')}")
            except Exception as e:
                self.state.pending_retries.pop(shot_id, None)
                self.state.failed_shots.append(
                    {"shot_id": shot_id, "status": "failed", "reason": f"End still failed: backfill child error: {e}"})

        self.background_tasks.append(asyncio.create_task(track_backfill()))
        workflow.logger.info(
            f"_end backfill started for {shot_id}: {workflow_id} (attempt {attempt}, reusing start {start['job_id']}; "
            f"was failed: {failed_before})"
        )
        return {"status": "queued", "workflow_id": workflow_id, "attempt": attempt,
                "start_job_id": start["job_id"], "start_still_url": start["url"]}

    @retry_end_still.validator
    def validate_retry_end_still(self, shot_id: str, end_prompt: str | None = None):
        problem = self._end_backfill_problem(shot_id)
        if problem:
            raise ApplicationError(f"Cannot backfill {shot_id}_end: {problem}", non_retryable=True)

    # GAP-64 (ep05v2 r12): a clip retry / recompose may ask for a different clip length (e.g. a longer
    # take so a slowed slot plays at ~1x instead of 0.5x). Bounded per model; the round-budget estimate
    # and the paid submit both use the new duration. None (default, and every pre-r12 history) = the
    # shot plan's duration, so replays are unchanged.
    CLIP_DURATION_BOUNDS = {"kling": (3, 15), "seedance": (4, 15)}

    @classmethod
    def clip_duration_problem(cls, duration_s, model: str) -> str | None:
        if duration_s is None:
            return None
        if not isinstance(duration_s, int) or isinstance(duration_s, bool):
            return "duration_s must be a whole number of seconds"
        lo, hi = cls.CLIP_DURATION_BOUNDS.get(model, (None, None))
        if lo is None:
            return f"duration_s override not supported for model {model!r}"
        if not lo <= duration_s <= hi:
            return f"duration_s must be {lo}-{hi} s for {model}"
        return None

    def _clip_retry_problem(self, shot_id: str, reason: str, duration_s: int | None = None,
                            clip_route: dict | None = None, limit: float = math.inf) -> str | None:
        """Why retry_clip(shot_id) is not allowed right now (None = allowed). ``limit``: the paid clip
        retries a shot may have (default: no limit). No side effects."""
        if not (self.approved_g2_scene_stills and "G2_SCENE_STILLS" in self.passed_gates):
            return "G2 not approved yet (clips not started); use retry_shot for stills"
        if self.approved_g_final_cut:
            return "final cut already approved"
        if not (reason or "").strip():
            return "a reason is required for a paid clip retry"
        if shot_id not in self.launched_shot_plans:
            return "unknown shot (no still launched in this episode)"
        if self.state.shot_decisions.get(shot_id) == "rejected":
            return "still was rejected at G2; a rejected still is never animated"
        if shot_id in self.pending_clip_retries:
            return "a clip retry is already pending for this shot"
        outcome = self.shot_outcomes.get(shot_id)
        if outcome is None:
            return "the shot's clip has not finished yet"
        if outcome.get("status") == "rejected":
            return "still was rejected at G2; a rejected still is never animated"
        if not outcome.get("still_url"):
            return "no approved still to animate (the shot failed before its still landed)"
        if self.clip_retries.get(shot_id, 0) >= limit:
            return f"max paid clip retries per shot per round ({limit}) reached"
        base_params = self.launched_shot_plans[shot_id].get("params") or {}
        if clip_route is not None:
            # GAP-72: an owner-routed clip-only re-take (same approved still, another clip model)
            route_problem = self.clip_route_problem(clip_route, base_params)
            if route_problem:
                return route_problem
        if duration_s is not None:
            model = self.routed_params(base_params, clip_route).get("model", "kling")
            return self.clip_duration_problem(duration_s, model)
        return None

    @workflow.update
    async def retry_clip(self, shot_id: str, reason: str, prompt_override: str | None = None,
                         duration_s: int | None = None, clip_route: dict | None = None,
                         max_paid_retries: int | None = None) -> dict:
        """G-RETRY-1: re-run ONLY the clip of a shot after G2, reusing its approved still.

        Bounded: at most ``max_paid_retries`` (the episode's own limit, sent by the caller) else
        MAX_PAID_RETRIES_PER_SHOT_PER_ROUND (default 1) paid clip retries per shot in the G3 clip
        round, checked by the validator; the per-round USD cap / episode stop and the episode's
        per-shot limit are checked on the USD ledger (check_round_budget_activity) BEFORE the child
        starts, and the paid submit enforces them again.
        The child {ep}-shot-{shot}-clipretry{n} gets a deterministic job id
        clip-{ep}-{shot}-v{version}-c{n}, so a replayed/retried submit is idempotent. Final-cut
        approval is held back while the retry runs.
        """
        # No limit here: the validator applied it, and this re-check also runs on replay, where a limit
        # lowered since the retry was recorded must not refuse it. The ledger enforces the limit too.
        problem = self._clip_retry_problem(shot_id, reason, duration_s, clip_route)
        if problem:  # re-check: state may have moved since the validator ran
            raise ApplicationError(f"Cannot retry clip for {shot_id}: {problem}", non_retryable=True)
        ep = self.state.episode_id
        n = self.clip_retries.get(shot_id, 0) + 1
        outcome = self.shot_outcomes[shot_id]
        if outcome.get("clip_url"):
            self.clip_takes.setdefault(shot_id, {}).setdefault(n - 1, dict(outcome))
        shot_plan = dict(self.launched_shot_plans[shot_id])
        params = shot_plan.get("params") or {}
        if clip_route:  # GAP-72: routed for this retry only (the launched plan is not changed)
            params = self.routed_params(params, clip_route)
            shot_plan["params"] = params
        if duration_s is not None:  # GAP-64: this retry only (the launched plan is not changed)
            params = {**params, "duration": duration_s}
            shot_plan["params"] = params
        version = shot_plan.get("version", shot_plan.get("attempt", 1))
        job_id = f"clip-{ep}-{shot_id}-v{version}-c{n}"
        workflow_id = f"{ep}-shot-{shot_id}-clipretry{n}"
        self.pending_clip_retries[shot_id] = workflow_id  # blocks duplicates + final cut meanwhile
        try:
            check = await workflow.execute_activity(
                "check_round_budget_activity",
                args=[ep, "G3_CLIPS", shot_id, job_id, params.get("model", "kling"),
                      params.get("duration", 5.0), f"c{n}", self.seedance_resolution_of(params)],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
        except Exception as e:
            self.pending_clip_retries.pop(shot_id, None)
            cause = getattr(e, "cause", None) or e
            raise ApplicationError(
                f"Cannot retry clip for {shot_id}: round budget refused: {cause}",
                type="RoundBudgetError", non_retryable=True,
            )
        if prompt_override:
            shot_plan["prompt"] = prompt_override
            # the override is the prompt for the re-run CLIP: it replaces the shot's clip_prompt too
            # (otherwise clip_prompt would win and the override would be silently ignored)
            shot_plan["clip_prompt"] = prompt_override
        
        # Enrich with beat context (after prompt override, if any)
        shot_plan = enrich_shot_prompts_with_beat_context(shot_plan)
        
        shot_plan["parent_workflow_id"] = workflow.info().workflow_id
        shot_plan["clip_only"] = {
            "n": n,
            "reason": reason,
            "still_url": outcome["still_url"],
            "end_image_url": outcome.get("end_image_url"),
        }
        try:
            handle = await workflow.start_child_workflow(
                "ShotWorkflow",
                args=[ep, shot_plan],
                id=workflow_id,
                task_queue=workflow.info().task_queue,
            )
        except Exception as e:
            self.pending_clip_retries.pop(shot_id, None)
            raise ApplicationError(f"Failed to start clip retry for {shot_id}: {e}", non_retryable=True)
        self.clip_retries[shot_id] = n
        self.shot_results[shot_id] = handle
        self.clip_retry_log.append({
            "round": "G3_CLIPS", "shot_id": shot_id, "n": n, "reason": reason,
            "workflow_id": workflow_id, "job_id": job_id,
            "estimate_usd_micros": (check or {}).get("estimate_usd_micros"),
            **({"duration_s": duration_s} if duration_s is not None else {}),
            **({"clip_route": dict(clip_route)} if clip_route else {}),
        })

        async def track_clip_retry():
            try:
                result = await handle
                self.shot_outcomes[shot_id] = result if isinstance(result, dict) else {"status": "unknown"}
                if isinstance(result, dict) and result.get("clip_url"):
                    self.clip_takes.setdefault(shot_id, {})[n] = dict(result)
            except Exception as e:
                self.shot_outcomes[shot_id] = {
                    "status": "failed", "error": f"Clip retry child error: {e}",
                    "still_url": outcome["still_url"], "end_image_url": outcome.get("end_image_url"),
                }
            finally:
                self.pending_clip_retries.pop(shot_id, None)

        self.background_tasks.append(asyncio.create_task(track_clip_retry()))
        workflow.logger.info(f"Clip retry {n} started for {shot_id}: {workflow_id} ({reason})")
        return {"status": "queued", "workflow_id": workflow_id, "retry": n, "job_id": job_id,
                "estimate_usd_micros": (check or {}).get("estimate_usd_micros")}

    @retry_clip.validator
    def validate_retry_clip(self, shot_id: str, reason: str, prompt_override: str | None = None,
                            duration_s: int | None = None, clip_route: dict | None = None,
                            max_paid_retries: int | None = None):
        # A refusal here is not recorded in the history, so the limit can change for running episodes.
        problem = retry_limit_problem(max_paid_retries) or self._clip_retry_problem(
            shot_id, reason, duration_s, clip_route,
            config.MAX_PAID_RETRIES_PER_SHOT_PER_ROUND if max_paid_retries is None else max_paid_retries)
        if problem:
            raise ApplicationError(f"Cannot retry clip for {shot_id}: {problem}", non_retryable=True)

    # ---------------------------------------------------------------- GAP-21 recompose
    MAX_RECOMPOSES_PER_SHOT = 2
    # GAP-39: reviewer-granted extra recomposes
    MAX_RECOMPOSE_GRANTS_PER_SHOT = 2
    
    # GAP-24: errors raised by the pre-spend gates (prompt lint, moderation lint, preflight): no
    # estimate/reserve/provider call was made, so the attempt does not count toward the max
    PRE_SPEND_REFUSALS = ("PromptLintError", "ModerationLintError", "PreflightError", "RoundBudgetError",
                          "JobIdAlreadyCommitted")

    @classmethod
    def refused_before_spend(cls, result: dict) -> bool:
        """True when a recompose child failed at a pre-spend gate (no still was paid for)."""
        err = str(result.get("error") or "")
        return (result.get("status") == "failed" and not result.get("still_url")
                and any(k in err for k in cls.PRE_SPEND_REFUSALS))

    # GAP-32: the only shot_meta keys a recompose may change (a new composition can change the cast in
    # frame, e.g. one character alone -> two side by side); lint, headcount and clip QC follow the patch.
    # The third key is the legacy adapter's flag-figure key; "flags" carries a show's declared shot
    # flags (hfvg.show_profile: the API checks the names against the episode's profile, this validator
    # only the shape).
    RECOMPOSE_META_KEYS = ("count", "characters", "duck", "flags")
    RECOMPOSE_FLAG_TYPES = (bool, str, int)

    @classmethod
    def recompose_meta_problem(cls, shot_meta: dict | None) -> str | None:
        """GAP-32: validate shot_meta keys for a recompose (only RECOMPOSE_META_KEYS allowed)."""
        if shot_meta is None:
            return None
        if not isinstance(shot_meta, dict):
            return "shot_meta must be an object"
        # Empty dict is allowed (explicit no-change)
        allowed = set(cls.RECOMPOSE_META_KEYS)
        bad = set(shot_meta.keys()) - allowed
        if bad:
            return f"shot_meta keys {sorted(bad)} not allowed; may only change {sorted(allowed)}"
        # Validate count
        if "count" in shot_meta:
            c = shot_meta["count"]
            if isinstance(c, bool) or not isinstance(c, int) or c < 0 or c > 10:
                return "shot_meta.count must be an integer 0-10"
        # Validate characters
        if "characters" in shot_meta:
            chars = shot_meta["characters"]
            if not isinstance(chars, list) or not all(isinstance(s, str) and s.strip() for s in chars):
                return "shot_meta.characters must be a list of non-blank strings"
        # Validate the legacy flag-figure key (a boolean)
        if "duck" in shot_meta:
            d = shot_meta["duck"]
            if not isinstance(d, bool):
                return "shot_meta.duck must be a boolean"
        if "flags" in shot_meta:
            flags = shot_meta["flags"]
            if not isinstance(flags, dict) or not all(
                    isinstance(k, str) and k.strip() and isinstance(v, cls.RECOMPOSE_FLAG_TYPES)
                    for k, v in flags.items()):
                return "shot_meta.flags must be an object of boolean, string or integer values"
        return None

    @staticmethod
    def merged_recompose_flags(base_meta: dict | None, patch: dict) -> dict:
        """A recompose's shot flags: the planned ``shot_meta.flags`` with the patch's flags over them."""
        planned = (base_meta or {}).get("flags")
        return {**(planned if isinstance(planned, dict) else {}), **patch["flags"]}

    # GAP-45: an owner-ordered clip route for the new composition (model and/or Seedance resolution)
    CLIP_ROUTE_KEYS = ("model", "seedance_resolution", "duration_s")  # GAP-64: duration_s
    CLIP_ROUTE_MODELS = ("kling", "seedance")
    SEEDANCE_RESOLUTIONS = ("480p", "720p", "1080p")

    @classmethod
    def clip_route_problem(cls, clip_route, base_params: dict | None = None) -> str | None:
        """Why a recompose clip_route is invalid (None = valid or no route). Pure."""
        if clip_route is None:
            return None
        if not isinstance(clip_route, dict) or not clip_route:
            return "clip_route must be a non-empty object"
        extra = sorted(set(clip_route) - set(cls.CLIP_ROUTE_KEYS))
        if extra:
            return f"clip_route may only set {', '.join(cls.CLIP_ROUTE_KEYS)} (got {', '.join(extra)})"
        model = clip_route.get("model", (base_params or {}).get("model", "kling"))
        if model not in cls.CLIP_ROUTE_MODELS:
            return f"clip_route.model must be one of {', '.join(cls.CLIP_ROUTE_MODELS)}"
        res = clip_route.get("seedance_resolution")
        if res is not None:
            if res not in cls.SEEDANCE_RESOLUTIONS:
                return f"clip_route.seedance_resolution must be one of {', '.join(cls.SEEDANCE_RESOLUTIONS)}"
            if model != "seedance":
                return "clip_route.seedance_resolution needs a seedance clip"
        if "duration_s" in clip_route:
            problem = cls.clip_duration_problem(clip_route["duration_s"], model)
            if problem:
                return f"clip_route.{problem}"
        return None

    @staticmethod
    def routed_params(base_params: dict | None, clip_route: dict | None) -> dict:
        """The new composition's clip params under clip_route (Kling drops any Seedance resolution)."""
        params = dict(base_params or {})
        if not clip_route:
            return params
        if "model" in clip_route:
            params["model"] = clip_route["model"]
        if clip_route.get("seedance_resolution"):
            params["seedance_resolution"] = clip_route["seedance_resolution"]
        if clip_route.get("duration_s") is not None:  # GAP-64
            params["duration"] = clip_route["duration_s"]
        if params.get("model") != "seedance":
            params.pop("seedance_resolution", None)
        return params

    @staticmethod
    def recompose_plate_problem(plate: dict | None) -> str | None:
        """GAP-53: shape check of a recompose start plate {path, sha256, manifest_sha256?, approved_by?}."""
        if plate is None:
            return None
        if not isinstance(plate, dict):
            return "plate must be an object"
        extra = set(plate) - {"path", "sha256", "manifest", "manifest_sha256", "approved_by", "checks"}
        if extra:
            return f"unknown plate keys {sorted(extra)}"
        if not isinstance(plate.get("path"), str) or not plate["path"].strip():
            return "plate.path required"
        sha = plate.get("sha256")
        if not isinstance(sha, str) or len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
            return "plate.sha256 must be 64 lowercase hex chars"
        return None

    def recompose_allowance(self, shot_id: str) -> int:
        """GAP-39: effective recompose limit including grants."""
        return self.MAX_RECOMPOSES_PER_SHOT + int(self.recompose_grants.get(shot_id, 0))

    def _recompose_problem(self, shot_id: str, reason: str, prompt: str, refs: list,
                          shot_meta: dict | None = None, clip_route: dict | None = None) -> str | None:
        """Why recompose_shot is not allowed right now (None = allowed). No side effects."""
        meta_problem = self.recompose_meta_problem(shot_meta)
        if meta_problem:
            return meta_problem
        if clip_route is not None:
            base_params = (self.launched_shot_plans.get(shot_id) or {}).get("params")
            route_problem = self.clip_route_problem(clip_route, base_params)
            if route_problem:
                return route_problem
        if not (self.approved_g2_scene_stills and "G2_SCENE_STILLS" in self.passed_gates):
            return "G2 not approved yet; use retry_shot for stills before G2"
        if self.state.current_gate != "G_FINAL_CUT" or "G_FINAL_CUT" in self.passed_gates:
            return "only while parked at G_FINAL_CUT"
        if self.approved_g_final_cut:
            return "final cut already approved"
        if not (reason or "").strip():
            return "a reason is required for a paid recompose"
        if not (prompt or "").strip():
            return "a new still prompt is required"
        if not isinstance(refs, list) or not refs or not all(isinstance(r, str) and r.strip() for r in refs):
            return "an explicit, non-empty ref list is required"
        if shot_id not in self.launched_shot_plans:
            return "unknown shot (no still launched in this episode)"
        if (self.edit_overrides.get(shot_id) or {}).get("drop"):
            return "shot was dropped from the edit"
        if shot_id in self.pending_clip_retries:
            return "a clip retry is pending for this shot"
        if self.pending_recompose:
            return f"a recompose is already pending for: {', '.join(sorted(self.pending_recompose))}"
        allowed = self.recompose_allowance(shot_id)
        if self.recompose_counts.get(shot_id, 0) >= allowed:
            return (f"max recomposes per shot ({allowed}) reached"
                    + ("" if allowed > self.MAX_RECOMPOSES_PER_SHOT else "; a reviewer can grant one more with grant_recompose"))
        return None

    # ---------------------------------------------------------------- GAP-39 reviewer-granted recompose
    # ep05v2 g3r3: Studio ordered a third V16 still after both recomposes were used. The cap stays the
    # default; a reviewer (reason required) can lift it by exactly one, at most MAX_RECOMPOSE_GRANTS_PER_SHOT
    # times, only at G_FINAL_CUT and only once the shot's allowance is actually used up. Every paid guard
    # (lint, preflight, round budget, unique -rc job id) still applies to the granted recompose.

    def _grant_recompose_problem(self, shot_id: str, reason: str, cap_override_note: str = "") -> str | None:
        if self.state.current_gate != "G_FINAL_CUT" or "G_FINAL_CUT" in self.passed_gates:
            return "only while parked at G_FINAL_CUT"
        if self.approved_g_final_cut:
            return "final cut already approved"
        if not (reason or "").strip():
            return "a reason is required"
        if shot_id not in self.launched_shot_plans:
            return "unknown shot (no still launched in this episode)"
        if self.recompose_counts.get(shot_id, 0) < self.recompose_allowance(shot_id):
            return "the shot still has a recompose left; no grant needed"
        if int(self.recompose_grants.get(shot_id, 0)) >= self.MAX_RECOMPOSE_GRANTS_PER_SHOT:
            # GAP-43: past the grant cap only with an explicit Studio override note (audited)
            if len((cap_override_note or "").strip()) < 10:
                return (f"max recompose grants per shot ({self.MAX_RECOMPOSE_GRANTS_PER_SHOT}) reached; "
                        f"an explicit Studio cap_override_note is required to grant more")
        return None

    @workflow.update
    async def grant_recompose(self, shot_id: str, reason: str, cap_override_note: str = "") -> dict:
        """GAP-39: allow ONE more recompose for a shot whose allowance is used up (reviewer, reason).
        GAP-43: past MAX_RECOMPOSE_GRANTS_PER_SHOT only with an explicit Studio cap_override_note,
        recorded in the grant row (one more recompose per call; every paid guard still applies)."""
        problem = self._grant_recompose_problem(shot_id, reason, cap_override_note)
        if problem:
            raise ApplicationError(f"Cannot grant a recompose for {shot_id}: {problem}", non_retryable=True)
        self.recompose_grants[shot_id] = int(self.recompose_grants.get(shot_id, 0)) + 1
        row = {"shot_id": shot_id, "reason": reason.strip(), "grants": self.recompose_grants[shot_id],
               "allowance": self.recompose_allowance(shot_id), "used": self.recompose_counts.get(shot_id, 0)}
        if self.recompose_grants[shot_id] > self.MAX_RECOMPOSE_GRANTS_PER_SHOT:
            row["cap_override"] = cap_override_note.strip()
        self.recompose_grant_log.append(row)
        workflow.logger.info(f"Recompose grant for {shot_id}: allowance now {row['allowance']} ({reason})")
        return dict(row)

    @grant_recompose.validator
    def validate_grant_recompose(self, shot_id: str, reason: str, cap_override_note: str = ""):
        problem = self._grant_recompose_problem(shot_id, reason, cap_override_note)
        if problem:
            raise ApplicationError(f"Cannot grant a recompose for {shot_id}: {problem}", non_retryable=True)

    # ---------------------------------------------------------------- GAP-42: mid-episode ref jobs
    # Versioned ref EDIT jobs (refs.json to_generate entries with edit_from) run on demand while the
    # episode is parked at G_FINAL_CUT, through the same generate_ref_edit_activity as the start-of-run
    # refs (provider estimate, L1_refs reserve, balance check, QC). One attempt per job: a paid call is
    # never repeated by a Temporal retry; a new try needs a new version in refs.json.
    MAX_REF_JOB_KEYS = 8

    def _ref_jobs_problem(self, keys, reason) -> str | None:
        if not isinstance(reason, str) or not reason.strip():
            return "a reason is required"
        if not isinstance(keys, list) or not keys or not all(isinstance(k, str) and k.strip() for k in keys):
            return "keys must be a non-empty list of refs.json keys"
        if len(set(keys)) != len(keys):
            return "duplicate keys"
        if len(keys) > self.MAX_REF_JOB_KEYS:
            return f"at most {self.MAX_REF_JOB_KEYS} ref jobs per request"
        if self.state.current_gate != "G_FINAL_CUT" or self.approved_g_final_cut:
            return f"ref jobs run only while parked at G_FINAL_CUT (current: {self.state.current_gate})"
        if self.ref_jobs_running:
            return "a ref job request is already running"
        if self.pending_recompose or self.pending_clip_retries:
            return "a recompose or clip retry is in flight"
        return None

    @workflow.update
    async def generate_refs(self, keys: list, reason: str) -> dict:
        """GAP-42: run the named versioned ref-edit jobs from refs.json now (see above)."""
        problem = self._ref_jobs_problem(keys, reason)
        if problem:
            raise ApplicationError(f"Cannot run ref jobs: {problem}", non_retryable=True)
        self.ref_jobs_running = True
        episode_id = self.state.episode_id
        results = []
        try:
            specs = await workflow.execute_activity(
                "load_ref_edit_specs_activity",
                args=[episode_id, list(keys), not self._dry_run],
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
            for spec in specs:
                row = {"key": spec["key"], "version": spec["version"], "reason": reason.strip(),
                       "at": workflow.now().isoformat()}
                try:
                    r = await workflow.execute_activity(
                        "generate_ref_edit_activity",
                        args=[episode_id, spec["key"], spec["prompt"], spec["output_path"], spec["version"],
                              spec["edit_from"], spec["resolution"], spec["quality"], spec["aspect_ratio"],
                              spec.get("extra_refs"), spec.get("lock_meta")],
                        start_to_close_timeout=timedelta(minutes=12),
                        heartbeat_timeout=timedelta(minutes=2),
                        retry_policy=RetryPolicy(maximum_attempts=1),
                    )
                    row.update({k: r.get(k) for k in ("status", "job_id", "output_path", "usd_micros")})
                except ActivityError as e:
                    row.update({"status": "failed", "error": str(e.cause or e)[:500]})
                results.append(row)
                self.ref_jobs_log.append(dict(row))
                workflow.logger.info(f"Ref job {row['key']} v{row['version']}: {row['status']}")
        finally:
            self.ref_jobs_running = False
        return {"results": results}

    @generate_refs.validator
    def validate_generate_refs(self, keys: list, reason: str):
        problem = self._ref_jobs_problem(keys, reason)
        if problem:
            raise ApplicationError(f"Cannot run ref jobs: {problem}", non_retryable=True)

    @workflow.update
    async def recompose_shot(self, shot_id: str, reason: str, prompt: str, refs: list,
                             ref_keys: list | None = None, clip_prompt: str | None = None,
                             shot_meta: dict | None = None, clip_route: dict | None = None,
                             plate: dict | None = None) -> dict:
        """GAP-21: re-shoot one shot after G2 with a NEW composition: a new still prompt (replaces the
        old one, not appended) and an explicit ref list (replaces the planned refs). Runs a normal
        ShotWorkflow child {ep}-shot-{shot}-recompose{n} with a fresh version (new deterministic
        still/clip job ids), so every paid guard applies. Its still PARKS for recompose_decision
        (e.g. a headcount check); the clip is only made after an approve. Final cut is held meanwhile.
        """
        problem = (self._recompose_problem(shot_id, reason, prompt, refs, shot_meta, clip_route)
                   or self.recompose_plate_problem(plate))
        if problem:
            raise ApplicationError(f"Cannot recompose {shot_id}: {problem}", non_retryable=True)
        ep = self.state.episode_id
        # n = child sequence (unique workflow id); the paid-attempt count is tracked separately
        n = sum(1 for r in self.recompose_log if r.get("shot_id") == shot_id) + 1
        base = dict(self.launched_shot_plans[shot_id])
        used = max(int(base.get("version", 1) or 1), int(base.get("attempt", 1) or 1),
                   self.recompose_versions.get(shot_id, 0),
                   # GAP-48, behind a patch: histories recorded before it (ep05v2 V04 recompose1,
                   # 01:22 CET) replay with the old numbering (r9 GAP-54: the unpatched fix was
                   # non-deterministic on the live history)
                   self._max_still_child_version(shot_id) if workflow.patched("gap48-recompose-version-v1") else 0)
        version = used + 1
        plan = dict(base)
        for k in ("clip_only", "pre_approved_still"):
            plan.pop(k, None)
        plan.update({
            "prompt": prompt.strip(), "clip_prompt": (clip_prompt or "").strip() or None,
            "refs": [r.strip() for r in refs], "ref_keys": list(ref_keys or []), "missing_refs": [],
            "attempt": version, "version": version,
            "parent_workflow_id": workflow.info().workflow_id,
            "recompose": {"n": n, "reason": reason.strip()},
        })
        if shot_meta:  # GAP-32: the new composition's cast (lint, headcount and clip QC use it)
            plan["shot_meta"] = {**(base.get("shot_meta") or {}), **shot_meta}
            if "flags" in shot_meta and workflow.patched("recompose-meta-flags"):
                # the patched flags over the planned ones (histories before it never sent "flags")
                plan["shot_meta"]["flags"] = self.merged_recompose_flags(base.get("shot_meta"), shot_meta)
            plan["recompose"]["shot_meta_patch"] = dict(shot_meta)
        if self.cast_clause_revisions and plan.get("shot_meta"):  # the cast words in force (resync)
            plan["shot_meta"] = self._revised_cast_meta(plan["shot_meta"])
        if clip_route:  # GAP-45: owner-ordered clip model / Seedance resolution for the new composition
            plan["params"] = self.routed_params(base.get("params"), clip_route)
            plan["recompose"]["clip_route"] = dict(clip_route)
        if plate:
            # GAP-53: a code-composited start plate (hfvg.plate_composite, manifest checked by the API)
            # is the new composition's start still: no still spend, the still still parks for
            # recompose_decision, and only the clip is paid.  Input-driven, so replay-safe.
            plan["pre_approved_still"] = {"path": plate["path"], "sha256": plate["sha256"],
                                          "approved_by": plate.get("approved_by") or "plate_composite",
                                          "source": "plate_composite"}
            plan["recompose"]["plate"] = dict(plate)
        if self.recompose_grants.get(shot_id):
            # GAP-46: the granted allowance is this shot's paid-recompose limit in the G3_RECOMPOSE round
            plan["recompose"]["allowance"] = self.recompose_allowance(shot_id)
        workflow_id = f"{ep}-shot-{shot_id}-recompose{n}"
        entry = {"workflow_id": workflow_id, "n": n, "version": version, "still_ready": False,
                 "decision": None, "reason": reason.strip()}
        self.pending_recompose[shot_id] = entry
        try:
            handle = await workflow.start_child_workflow(
                "ShotWorkflow", args=[ep, plan], id=workflow_id, task_queue=workflow.info().task_queue)
        except Exception as e:
            self.pending_recompose.pop(shot_id, None)
            raise ApplicationError(f"Failed to start recompose for {shot_id}: {e}", non_retryable=True)
        self.recompose_counts[shot_id] = self.recompose_counts.get(shot_id, 0) + 1
        self.recompose_versions[shot_id] = version
        self.recompose_handles[shot_id] = handle
        self.recompose_plans[shot_id] = plan

        async def track_recompose():
            try:
                result = await handle
            except Exception as e:
                result = {"status": "failed", "error": f"recompose child error: {e}"}
            if not isinstance(result, dict):
                result = {"status": "unknown"}
            decision = entry.get("decision")
            if self.refused_before_spend(result):
                # GAP-24: a lint/preflight refusal happens before any estimate/reserve/provider call,
                # so it does not use up one of the shot's paid recompose attempts
                self.recompose_counts[shot_id] = max(0, self.recompose_counts.get(shot_id, 1) - 1)
            if decision == "approved" and result.get("still_url"):
                prev = self.shot_outcomes.get(shot_id) or {}
                if prev:  # GAP-74: what this recompose replaced, whatever its status
                    self.recompose_replaced[shot_id] = {
                        "outcome": dict(prev), "plan": dict(self.launched_shot_plans.get(shot_id) or {}),
                        "clip_takes": dict(self.clip_takes.get(shot_id) or {}),
                        "acceptance": self.clip_review_acceptances.get(shot_id), "replaced_by": workflow_id}
                if prev.get("status") == "completed" and prev.get("clip_path"):
                    # GAP-49: keep the accepted outcome this composition replaces (restorable)
                    self.pre_recompose_outcomes[shot_id] = {
                        "outcome": dict(prev), "plan": dict(self.launched_shot_plans.get(shot_id) or {}),
                        "clip_takes": dict(self.clip_takes.get(shot_id) or {}),
                        "acceptance": self.clip_review_acceptances.get(shot_id), "replaced_by": workflow_id}
                # the new composition replaces the shot: later clip retries animate the NEW still
                self.shot_outcomes[shot_id] = result
                self.launched_shot_plans[shot_id] = plan
                if shot_meta:  # GAP-32: the edit's QC checks the new cast
                    for row in self.assembly_shots:
                        if row.get("shot_id") == shot_id:
                            row["shot_meta"] = dict(plan["shot_meta"])
                self.clip_takes[shot_id] = {}  # takes restart for the new composition (old ones in recompose_log)
                self.clip_review_acceptances.pop(shot_id, None)
                if result.get("status") == "failed":
                    self.state.failed_shots.append({"shot_id": shot_id, "status": "failed",
                                                    "reason": result.get("error", "recompose clip failed")})
            self.recompose_log.append({
                "shot_id": shot_id, "n": n, "version": version, "workflow_id": workflow_id,
                "reason": entry["reason"], "decision": decision,
                "decision_reason": entry.get("decision_reason"), "status": result.get("status"),
                "still_url": result.get("still_url"), "clip_url": result.get("clip_url"),
                "error": result.get("error"),
            })
            self.pending_recompose.pop(shot_id, None)

        self.background_tasks.append(asyncio.create_task(track_recompose()))
        workflow.logger.info(f"Recompose {n} started for {shot_id}: {workflow_id} v{version} ({reason})")
        return {"status": "queued", "workflow_id": workflow_id, "recompose": n, "version": version,
                "refs": plan["refs"]}

    @recompose_shot.validator
    def validate_recompose_shot(self, shot_id: str, reason: str, prompt: str, refs: list,
                                ref_keys: list | None = None, clip_prompt: str | None = None,
                                shot_meta: dict | None = None, clip_route: dict | None = None,
                                plate: dict | None = None):
        problem = (self._recompose_problem(shot_id, reason, prompt, refs, shot_meta, clip_route)
                   or self.recompose_plate_problem(plate))
        if problem:
            raise ApplicationError(f"Cannot recompose {shot_id}: {problem}", non_retryable=True)

    def g3_clip_lift_limit(self, shot_id: str, n: int) -> int | None:
        """GAP-73 (mirrors GAP-46): the G3_CLIPS per-shot retry limit for the clip of recompose n, or None
        for the default. A recompose that used a GRANTED allowance slot (n > MAX_RECOMPOSES_PER_SHOT) gets
        exactly ONE extra slot (setting + 1; check_round_budget_activity counts it from the episode's own
        setting) for its single clip, and only while the shot has a grant not yet spent on a lifted clip.
        Ungranted recomposes, clip retries and other shots are unaffected."""
        grants = int(self.recompose_grants.get(shot_id, 0))
        used = self.g3_clip_lifts.get(shot_id, [])
        if n <= self.MAX_RECOMPOSES_PER_SHOT or n in used or len(used) >= grants:
            return None
        return int(config.MAX_PAID_RETRIES_PER_SHOT_PER_ROUND) + 1

    def _recompose_decision_problem(self, shot_id: str, reason: str) -> str | None:
        rc = self.pending_recompose.get(shot_id)
        if rc is None:
            return "no recompose pending for this shot"
        if not rc.get("still_ready"):
            return "the recompose still has not landed yet"
        if rc.get("decision"):
            return f"already decided ({rc['decision']})"
        if not (reason or "").strip():
            return "a reason is required"
        return None

    @workflow.update
    async def recompose_decision(self, shot_id: str, approve: bool, reason: str) -> dict:
        """GAP-21: the reviewer's decision on a parked recompose still. approve -> the clip is made
        from the NEW still (round budget pre-checked first) and replaces the shot when it lands;
        reject -> the child ends without a clip (no clip spend) and the shot keeps its current clip."""
        problem = self._recompose_decision_problem(shot_id, reason)
        if problem:
            raise ApplicationError(f"Cannot decide recompose for {shot_id}: {problem}", non_retryable=True)
        rc = self.pending_recompose[shot_id]
        handle = self.recompose_handles[shot_id]
        check = None
        if approve:
            ep = self.state.episode_id
            params = (self.recompose_plans[shot_id].get("params") or {})
            job_id = f"clip-{ep}-{shot_id}-v{rc['version']}"
            lift = self.g3_clip_lift_limit(shot_id, int(rc["n"]))
            try:
                check = await workflow.execute_activity(
                    "check_round_budget_activity",
                    args=[ep, "G3_CLIPS", shot_id, job_id, params.get("model", "kling"),
                          params.get("duration", 5.0), f"rc{rc['n']}", self.seedance_resolution_of(params)]
                    # GAP-73: a granted recompose's ONE clip gets one extra slot in the G3_CLIPS per-shot
                    # limit (input-driven: ungranted decisions keep the old activity args)
                    + ([lift] if lift is not None else []),
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(maximum_attempts=1),
                )
            except Exception as e:
                cause = getattr(e, "cause", None) or e
                raise ApplicationError(f"Cannot approve recompose for {shot_id}: round budget refused: {cause}",
                                       type="RoundBudgetError", non_retryable=True)
            if lift is not None:
                self.g3_clip_lifts.setdefault(shot_id, []).append(int(rc["n"]))
            rc["decision"], rc["decision_reason"] = "approved", reason.strip()
            self.shot_results[shot_id] = handle  # accept-clip / cap raise reach the new child
            await handle.signal("stills_approved")
        else:
            rc["decision"], rc["decision_reason"] = "rejected", reason.strip()
            await handle.signal("still_rejected", reason.strip())
        workflow.logger.info(f"Recompose {rc['n']} for {shot_id} {rc['decision']}: {reason}")
        return {"shot_id": shot_id, "decision": rc["decision"], "workflow_id": rc["workflow_id"],
                "estimate_usd_micros": (check or {}).get("estimate_usd_micros")}

    @recompose_decision.validator
    def validate_recompose_decision(self, shot_id: str, approve: bool, reason: str):
        problem = self._recompose_decision_problem(shot_id, reason)
        if problem:
            raise ApplicationError(f"Cannot decide recompose for {shot_id}: {problem}", non_retryable=True)

    # ---------------------------------------------------------------- GAP-22 edit overrides
    MIN_TRIMMED_SHOT_S = 1.0

    def _shot_edit_problem(self, shot_id: str, reason: str, trim_in: float | None,
                           trim_out: float | None, drop: bool) -> str | None:
        if self.state.current_gate != "G_FINAL_CUT" or "G_FINAL_CUT" in self.passed_gates:
            return "only while parked at G_FINAL_CUT"
        if self.approved_g_final_cut:
            return "final cut already approved"
        if not (reason or "").strip():
            return "a reason is required"
        shot = next((s for s in self.assembly_shots if s["shot_id"] == shot_id), None)
        if shot is None:
            return "unknown shot (not in the edit)"
        if shot_id in self.pending_clip_retries or shot_id in self.pending_recompose:
            return "a clip retry / recompose is pending for this shot"
        if drop:
            if trim_in is not None or trim_out is not None:
                return "drop and trim are exclusive"
            others = [s for s in self.assembly_shots if s["shot_id"] != shot_id
                      and not (self.edit_overrides.get(s["shot_id"]) or {}).get("drop")]
            if not others:
                return "cannot drop the last shot of the edit"
            return None
        if trim_in is None and trim_out is None:
            return None  # clears the override
        duration = float((shot.get("params") or {}).get("duration", 5.0))
        planned = shot.get("trim") or {}
        a = float(trim_in if trim_in is not None else planned.get("in", 0.0))
        b = float(trim_out if trim_out is not None else planned.get("out", duration))
        if not (0.0 <= a < b <= duration + 1e-6):
            return f"trim [{a}, {b}] outside the clip [0, {duration}]"
        if b - a < self.MIN_TRIMMED_SHOT_S:
            return f"trimmed shot would be {b - a:.2f}s < {self.MIN_TRIMMED_SHOT_S}s"
        return None

    @workflow.update
    def set_shot_edit(self, shot_id: str, reason: str, trim_in: float | None = None,
                      trim_out: float | None = None, drop: bool = False) -> dict:
        """GAP-22: reviewer edit at G_FINAL_CUT without hand-editing state: trim a shot (seconds into
        its clip) or drop it from the edit; neither trim nor drop clears an earlier override. The edit
        goes stale and is re-assembled, then the delivery is rebuilt (audio follows the edit when the
        audio plan carries a timeline_ref, GAP-23). No spend."""
        problem = self._shot_edit_problem(shot_id, reason, trim_in, trim_out, drop)
        if problem:
            raise ApplicationError(f"Cannot edit {shot_id}: {problem}", non_retryable=True)
        if drop:
            override: dict | None = {"drop": True, "reason": reason.strip()}
        elif trim_in is None and trim_out is None:
            override = None
        else:
            shot = next(s for s in self.assembly_shots if s["shot_id"] == shot_id)
            duration = float((shot.get("params") or {}).get("duration", 5.0))
            planned = shot.get("trim") or {}
            override = {"trim_in": float(trim_in if trim_in is not None else planned.get("in", 0.0)),
                        "trim_out": float(trim_out if trim_out is not None else planned.get("out", duration)),
                        "reason": reason.strip()}
        if override is None:
            self.edit_overrides.pop(shot_id, None)
        else:
            self.edit_overrides[shot_id] = override
        self.edit_override_log.append({"shot_id": shot_id, "override": override, "reason": reason.strip(),
                                       "edit_version": self.assembly_version})
        workflow.logger.warning(f"Edit override for {shot_id}: {override} ({reason})")
        return {"shot_id": shot_id, "override": override, "stale": self._assembly_stale()}

    @set_shot_edit.validator
    def validate_set_shot_edit(self, shot_id: str, reason: str, trim_in: float | None = None,
                               trim_out: float | None = None, drop: bool = False):
        problem = self._shot_edit_problem(shot_id, reason, trim_in, trim_out, drop)
        if problem:
            raise ApplicationError(f"Cannot edit {shot_id}: {problem}", non_retryable=True)

    # ---------------------------------------------------------------- GAP-44 adopt a reuse slot
    # ep05v2 r8: Studio ordered V06 (an edit_plan reuse slot: a LOCKED clip from another episode, never a
    # workflow shot) re-shot. A reuse slot has no launched plan, so recompose refused it ("unknown shot").
    # adopt_reuse_slot registers a plan for the slot (built from a launched TEMPLATE shot of the same
    # kind, with the slot's own prompt/cast/params/trim from the package entry, version 0, no spend).
    # The slot then takes the normal paid path (recompose -> decision -> clip -> accept); the edit keeps
    # the reuse clip until a generated clip completes (hfvg.activities.media._apply_edit_plan).
    ADOPT_PLAN_KEYS = ("prompt", "clip_prompt", "shot_meta", "params", "trim", "tags", "ref_keys", "refs",
                       "qc_fail_if")

    def _adopt_reuse_problem(self, shot_id: str, reason: str, template_shot_id: str, fields: dict) -> str | None:
        if self.state.current_gate != "G_FINAL_CUT" or "G_FINAL_CUT" in self.passed_gates:
            return "only while parked at G_FINAL_CUT"
        if self.approved_g_final_cut:
            return "final cut already approved"
        if not (reason or "").strip():
            return "a reason is required"
        if not isinstance(shot_id, str) or not shot_id.strip():
            return "a shot id is required"
        if shot_id in self.launched_shot_plans:
            return "shot already has a plan (adopt is only for reuse slots)"
        if template_shot_id not in self.launched_shot_plans:
            return f"unknown template shot {template_shot_id!r}"
        if not isinstance(fields, dict):
            return "fields must be an object"
        extra = sorted(set(fields) - set(self.ADOPT_PLAN_KEYS))
        if extra:
            return f"fields may only set {', '.join(self.ADOPT_PLAN_KEYS)} (got {', '.join(extra)})"
        for k in ("prompt", "shot_meta", "params"):
            if not fields.get(k):
                return f"fields.{k} is required"
        return None

    @workflow.update
    async def adopt_reuse_slot(self, shot_id: str, reason: str, template_shot_id: str, fields: dict) -> dict:
        problem = self._adopt_reuse_problem(shot_id, reason, template_shot_id, fields)
        if problem:
            raise ApplicationError(f"Cannot adopt {shot_id}: {problem}", non_retryable=True)
        plan = dict(self.launched_shot_plans[template_shot_id])
        for k in ("clip_only", "pre_approved_still", "recompose", "missing_refs", "workflow_id", "status",
                  "clip_prompt", "qc_fail_if", "end_prompt"):
            plan.pop(k, None)
        plan.update({k: v for k, v in fields.items()})
        plan.update({"shot_id": shot_id, "version": 0, "attempt": 0, "missing_refs": [],
                     "adopted_reuse": {"template": template_shot_id, "reason": reason.strip()}})
        self.launched_shot_plans[shot_id] = plan
        if not any(s.get("shot_id") == shot_id for s in self.assembly_shots):
            self.assembly_shots.append(plan)
        row = {"shot_id": shot_id, "template": template_shot_id, "reason": reason.strip()}
        self.adopted_reuse_log.append(row)
        workflow.logger.info(f"Adopted reuse slot {shot_id} (template {template_shot_id}): {reason}")
        return dict(row)

    @adopt_reuse_slot.validator
    def validate_adopt_reuse_slot(self, shot_id: str, reason: str, template_shot_id: str, fields: dict):
        problem = self._adopt_reuse_problem(shot_id, reason, template_shot_id, fields)
        if problem:
            raise ApplicationError(f"Cannot adopt {shot_id}: {problem}", non_retryable=True)

    @workflow.query
    def recompose_still_plans(self) -> dict:
        """GAP-32: per shot, its LATEST recompose still (version, shot_meta it must match, state) so the
        headcount check can run on recompose stills too (they are not G2 still versions)."""
        out = {}
        for sid, plan in self.recompose_plans.items():
            version = plan.get("version")
            pending = self.pending_recompose.get(sid)
            if pending is not None and pending.get("version") == version:
                state = {"still_ready": bool(pending.get("still_ready")), "decision": pending.get("decision"),
                         "finished": False, "workflow_id": pending.get("workflow_id")}
            else:
                last = next((r for r in reversed(self.recompose_log)
                             if r.get("shot_id") == sid and r.get("version") == version), {})
                state = {"still_ready": bool(last.get("still_url")), "decision": last.get("decision"),
                         "finished": True, "status": last.get("status"), "workflow_id": last.get("workflow_id")}
            out[sid] = {"version": version, "n": (plan.get("recompose") or {}).get("n"),
                        "shot_meta": dict(plan.get("shot_meta") or {}), **state}
        return out

    @workflow.query
    def retry_clip_plan(self, shot_id: str) -> dict:
        """GAP-66: what a retry_clip(shot_id) child WOULD submit without an override (the LAUNCHED plan's
        clip prompt, model and lint metadata - not the beatmap's, which a resync/recompose may have
        moved on from), so the API can preflight the injected prompt before the retry is counted."""
        plan = self.launched_shot_plans.get(shot_id)
        if not plan:
            return {"found": False}
        return {"found": True, "clip_prompt": plan.get("clip_prompt") or plan.get("prompt") or "",
                "clip_model": (plan.get("params") or {}).get("model", "kling"),
                "shot_meta": plan.get("shot_meta")}

    @workflow.query
    def retry_prompt_plan(self, shot_id: str, prompt_append: str | None = None) -> dict:
        """GAP-15: the prompts a retry_shot(shot_id, prompt_append) child WOULD submit (still, and
        clip: the shot's clip_prompt if it has one, else the amended still prompt) so the API can
        preflight them against the model limits BEFORE a paid still is re-rolled. ``stills``: the paid
        still submits that child would make, with the parameters each is priced with, so the API can
        show the redo's estimate before anything is spent. No side effects."""
        for shot in self.parsed_beatmap.get("shots", []):
            if shot["shot_id"] == shot_id:
                base = shot.get("prompt") or ""
                prompt = amend_prompt(base, prompt_append)[0] if prompt_append else base
                params = shot.get("params") or {}
                return {"found": True, "still_prompt": prompt,
                        "clip_prompt": shot.get("clip_prompt") or prompt,
                        "clip_model": params.get("model", "kling"),
                        "shot_meta": shot.get("shot_meta") or {},
                        "stills": self._retry_stills(shot_id, shot, prompt)}
        adopted = self.launched_shot_plans.get(shot_id) or {}
        if adopted.get("adopted_reuse"):  # GAP-44: an adopted reuse slot is not in the beatmap
            base = adopted.get("prompt") or ""
            prompt = amend_prompt(base, prompt_append)[0] if prompt_append else base
            return {"found": True, "still_prompt": prompt,
                    "clip_prompt": adopted.get("clip_prompt") or prompt,
                    "clip_model": (adopted.get("params") or {}).get("model", "kling"),
                    "shot_meta": adopted.get("shot_meta") or {},
                    "stills": self._retry_stills(shot_id, adopted, prompt)}
        return {"found": False}

    def _retry_stills(self, shot_id: str, shot: dict, prompt: str) -> list[dict]:
        """The paid still submits of a retry_shot child: the start still, unless retry_shot hands the
        child the pre-approved start still again (it does unless the owner rejected that still at G2),
        and the end still of an end-frame shot, priced like the child's submits (ShotWorkflow defaults)."""
        params = shot.get("params") or {}
        priced = {"resolution": params.get("resolution", "1k"), "quality": params.get("quality", "medium"),
                  "aspect_ratio": params.get("aspect_ratio", "9:16")}
        stills = []
        if shot_id not in self.pre_approved_stills or self.state.shot_decisions.get(shot_id) == "rejected":
            stills.append({"kind": "start", "prompt": prompt, **priced})
        if params.get("end_frame"):
            stills.append({"kind": "end", "prompt": shot.get("end_prompt") or prompt, **priced})
        return stills

    def _merge_rechecked_refs(self, shots: list[dict], rechecked: dict) -> list[dict]:
        """Merge the G2.01 recheck (refs now on disk, e.g. made after G1) into the launched shots AND
        into parsed_beatmap, which retry_shot / clip launches / retry_prompt_plan read: without the
        write-back a G2 re-roll of a shot whose ref was generated after G1 was held at G2.01 with
        the stale "refs not on disk yet" list. Pure state, no commands: replay-safe."""
        def merge(rows):
            return [{**s, **rechecked[s["shot_id"]]} if s["shot_id"] in rechecked else s for s in rows]
        if self.parsed_beatmap and self.parsed_beatmap.get("shots"):
            self.parsed_beatmap["shots"] = merge(self.parsed_beatmap["shots"])
        return merge(shots)

    # ---------------------------------------------------------------- GAP-41 reopen a completed episode
    # ep05v2 r6: Studio reopened an episode whose G_FINAL_CUT was already approved (workflow COMPLETED,
    # so no update is accepted any more). reopen_snapshot (a query: served on the closed run by replay)
    # captures the workflow state; the API starts a NEW run with the SAME workflow id and
    # reopen_from={"snapshot", "reason", "from_run_id"}. That run skips G1/G2/ledger init (no spend, no
    # ledger reset), restores the state, un-approves G_FINAL_CUT and parks there again, so recompose /
    # retry_clip / edit / delivery rebuilds work with every paid guard (round budget, -rc{n}/-c{n} job
    # ids continue from the restored counters, committed-job-id refusal) exactly as before.
    REOPEN_SNAPSHOT_VERSION = 1
    REOPEN_SKIP_ATTRS = ("state", "ref_jobs_running", "policy", "shot_results", "still_version_handles", "recompose_handles",
                         "background_tasks", "_replanning")

    @workflow.query
    def reopen_snapshot(self) -> dict:
        """GAP-41: JSON-safe snapshot of this run's state for a reopen (no handles, no tasks)."""
        attrs = {k: v for k, v in vars(self).items() if k not in self.REOPEN_SKIP_ATTRS}
        return {
            "version": self.REOPEN_SNAPSHOT_VERSION,
            "episode_id": self.state.episode_id,
            "state": self.state.model_dump(mode="json"),
            "attrs": attrs,
            "shot_workflow_ids": {k: h.id for k, h in self.shot_results.items()},
            "still_version_ids": list(self.still_version_handles),
        }

    @classmethod
    def reopen_problem(cls, episode_id: str, reopen_from) -> str | None:
        """Why a reopen request is invalid (None = valid). Pure (used by the API and the workflow)."""
        if not isinstance(reopen_from, dict):
            return "reopen_from must be an object"
        if not str(reopen_from.get("reason") or "").strip():
            return "a reason is required to reopen an episode"
        snap = reopen_from.get("snapshot")
        if not isinstance(snap, dict):
            return "reopen_from.snapshot is missing"
        if snap.get("version") != cls.REOPEN_SNAPSHOT_VERSION:
            return f"unsupported snapshot version {snap.get('version')!r}"
        if snap.get("episode_id") != episode_id:
            return f"snapshot is for {snap.get('episode_id')!r}, not {episode_id!r}"
        attrs = snap.get("attrs")
        state = snap.get("state")
        if not isinstance(attrs, dict) or not isinstance(state, dict):
            return "snapshot has no attrs/state"
        if "G_FINAL_CUT" not in (attrs.get("passed_gates") or []) or not attrs.get("approved_g_final_cut"):
            return "only an episode whose final cut was approved can be reopened"
        for key in ("pending_clip_retries", "pending_recompose"):
            if attrs.get(key):
                return f"snapshot has {key} in flight"
        if state.get("pending_retries"):
            return "snapshot has pending still retries"
        return None

    def _restore_from_snapshot(self, reopen_from: dict) -> None:
        """Restore the closed run's state (pure; called once at the start of a reopened run)."""
        snap = reopen_from["snapshot"]
        known = set(vars(self))
        for key, value in snap["attrs"].items():
            if key in known and key not in self.REOPEN_SKIP_ATTRS:
                setattr(self, key, value)
        # JSON turned the int take numbers into strings
        self.clip_takes = {sid: {int(n): t for n, t in takes.items()} for sid, takes in self.clip_takes.items()}
        self.state = EpisodeState.model_validate(snap["state"])
        self.shot_results = {}
        self.still_version_handles = {}
        for sid, wid in (snap.get("shot_workflow_ids") or {}).items():
            self.shot_results[sid] = workflow.get_external_workflow_handle(wid)
        by_id = {h.id: h for h in self.shot_results.values()}
        for wid in snap.get("still_version_ids") or []:
            self.still_version_handles[wid] = by_id.get(wid) or workflow.get_external_workflow_handle(wid)
        self.recompose_handles = {}
        self.background_tasks = []
        # un-approve the final cut and park at G_FINAL_CUT again
        self.passed_gates = [g for g in self.passed_gates if g != "G_FINAL_CUT"]
        self.approved_g_final_cut = False
        self.state.stage = PipelineStage.MUTE_EDIT   # _final_cut_gate_and_report re-parks at G_FINAL_CUT
        if snap.get("recompute_signatures"):
            # GAP-79: a snapshot rebuilt from the saved state (hfvg.saved_state) has no signatures: the
            # restored edit / delivery ARE the current ones, so nothing is rebuilt until a clip changes.
            # Input-driven (only reconstructed snapshots carry the flag): GAP-41 replays unchanged.
            self.assembly_sig = self._assembly_signature()
            self.delivery_sig = self._delivery_signature() if self.delivery_version else None
        self.reopen_log = list(self.reopen_log) + [{
            "reason": str(reopen_from["reason"]).strip(),
            "from_run_id": reopen_from.get("from_run_id"),
            "at": workflow.now().isoformat(),
            "run_id": workflow.info().run_id,
            **({"source": reopen_from["source"]} if reopen_from.get("source") else {}),
        }]

    async def _run_reopened(self, episode_id: str, reopen_from: dict) -> dict:
        problem = self.reopen_problem(episode_id, reopen_from)
        if problem:
            raise ApplicationError(f"Cannot reopen {episode_id}: {problem}", non_retryable=True)
        self._restore_from_snapshot(reopen_from)
        self.policy = await workflow.execute_activity(
            load_gate_policy_activity,
            args=[],
            start_to_close_timeout=timedelta(seconds=10),
        )
        workflow.logger.info(f"[REOPEN] {episode_id} reopened at G_FINAL_CUT: {self.reopen_log[-1]['reason']}")
        shots_count = len((self.parsed_beatmap or {}).get("shots", [])) or len(self.assembly_shots)
        return await self._final_cut_gate_and_report(episode_id, shots_count)

    @workflow.query
    def get_state(self) -> dict:
        """Get current workflow state."""
        # Extract beat fields per shot from parsed_beatmap
        shot_beats = {}
        if self.parsed_beatmap and self.parsed_beatmap.get("shots"):
            for shot in self.parsed_beatmap["shots"]:
                shot_id = shot.get("shot_id")
                if shot_id and shot.get("beat_id"):
                    shot_beats[shot_id] = {
                        "beat_id": shot.get("beat_id"),
                        "beat_purpose": shot.get("beat_purpose"),
                        "beat_emotional_tone": shot.get("beat_emotional_tone"),
                    }
        
        return {
            "episode_id": self.state.episode_id,
            "stage": self.state.stage.value if self.state.stage else None,
            "current_gate": self.state.current_gate,
            "passed_gates": self.passed_gates.copy(),
            "missing_refs": {k: list(v) for k, v in self.missing_refs.items()},
            "failed_shots": self.state.failed_shots.copy(),
            "shots_on_hold": self.state.shots_on_hold.copy(),
            "shot_attempts": self.state.shot_attempts.copy(),
            "shot_attempt_overrides": self.state.shot_attempt_overrides.copy(),
            "pending_retries": list(self.state.pending_retries),
            "g1_plan": self.state.g1_plan.copy(),
            "output_paths": {k: v.copy() for k, v in self.state.output_paths.items()},
            "story_shape": self.story_shape,
            "story_shape_critique": self.story_shape_critique,
            "story_shape_revision": self.story_shape_revision,
            "story_shape_log": self.story_shape_log.copy(),
            "archetype_id": self.state.archetype_id,
            "target_duration_s": self.state.target_duration_s,
            "shot_beats": shot_beats,
            "approvals": {
                "story_shape": self.approved_story_shape,
                "g1_shot_plan": self.approved_g1_shot_plan,
                "g2_scene_stills": self.approved_g2_scene_stills,
                "g_final_cut": self.approved_g_final_cut,
            },
            "shots": len(self.shot_results),
            "shot_decisions": dict(self.state.shot_decisions),
            "rejection_reasons": dict(self.rejection_reasons),
            "clip_retries": dict(self.clip_retries),
            "pending_clip_retries": list(self.pending_clip_retries),
            "clip_retry_log": [dict(r) for r in self.clip_retry_log],
            "final_cut_refusals": list(self.final_cut_refusals),
            "final_cut_rejections": [dict(r) for r in self.final_cut_rejections],
            "shot_workflow_ids": {k: h.id for k, h in self.shot_results.items()},
            "still_selections": dict(self.still_selections),
            "still_flags": self._still_flags_view(),
            "stills_needing_decision": self._undecided_still_flags(),
            "clip_plan_updates": {k: sorted(v) for k, v in self.clip_plan_updates.items()},
            "resync_log": [dict(r) for r in self.resync_log],
            "replan_log": [dict(r) for r in self.replan_log],
            "replanning": self._replanning,
            "current_still_versions": {k: self._current_still_version(k) for k in self.shot_results},
            "assembly": self._assembly_view(),
            "delivery": self._delivery_view(),
            "clip_review_acceptances": {k: dict(v) for k, v in self.clip_review_acceptances.items()},
            "clip_takes": {sid: {str(n): {"clip_url": t.get("clip_url"), "clip_path": t.get("clip_path"),
                                          "status": t.get("status")} for n, t in takes.items()}
                           for sid, takes in self.clip_takes.items()},
            "delivery_rebuilds": [dict(x) for x in self.delivery_rebuilds],
            "edit_rebuilds": [dict(x) for x in self.edit_rebuilds],
            "recompose": {
                "pending": {k: dict(v) for k, v in self.pending_recompose.items()},
                "counts": dict(self.recompose_counts),
                "log": [dict(x) for x in self.recompose_log],
                "grants": dict(self.recompose_grants),
                "grant_log": [dict(x) for x in self.recompose_grant_log],
                "g3_clip_lifts": {k: list(v) for k, v in self.g3_clip_lifts.items()},  # GAP-73
                "restorable": sorted(self.pre_recompose_outcomes),  # GAP-49
                "replaced": {k: {"replaced_by": v.get("replaced_by"), "status": (v.get("outcome") or {}).get("status"),
                                 "clip_path": (v.get("outcome") or {}).get("clip_path"),
                                 "restored": bool(v.get("restored"))}
                             for k, v in self.recompose_replaced.items()},  # GAP-74
                "restore_log": [dict(x) for x in self.outcome_restore_log],
                "adopted_reuse": [dict(x) for x in self.adopted_reuse_log],
            },
            "edit_overrides": {k: dict(v) for k, v in self.edit_overrides.items()},
            "edit_override_log": [dict(x) for x in self.edit_override_log],
            "reopen_log": [dict(x) for x in self.reopen_log],
            "ref_jobs_log": [dict(x) for x in self.ref_jobs_log],
            "ref_jobs_running": self.ref_jobs_running,
            "shot_outcomes": {
                k: {"status": v.get("status"), "still_url": v.get("still_url"), "clip_url": v.get("clip_url"),
                    "pre_approved": bool(v.get("pre_approved")),
                    "qc_constraints": v.get("qc_constraints")}
                for k, v in self.shot_outcomes.items()
            },
            "pre_approved_stills": {
                k: {"source": v.get("source"), "approved_by": v.get("approved_by"), "path": v.get("path"),
                    "sha256": v.get("sha256")}
                for k, v in self.pre_approved_stills.items()
            },
        }
