"""Temporal worker for HFVG workflows and activities."""

import asyncio
import logging
import os

from temporalio.client import Client
from temporalio.worker import Worker

from hfvg import activities
from hfvg.activities.run_report import generate_run_report
from hfvg.activities.credit_activities import (
    reserve_credits_activity,
    commit_credits_activity,
    release_credits_activity,
    update_credit_cap_activity,
    init_episode_credit_line_activity,
    init_episode_budget_lines_activity,
)
from hfvg.activities.run_lock import (
    acquire_run_lock,
    release_run_lock,
)
from hfvg.activities.studio_generation import verify_episode_files_activity
from hfvg.activities.balance_check import scheduled_balance_check
from hfvg.activities.cast_sheet import (
    finish_cast_sheet_jobs_activity,
    generate_cast_sheet_image_activity,
    reconcile_cast_sheet_job_activity,
)
from hfvg.activities.universe_board import (
    finish_universe_board_activity,
    generate_universe_board_image_activity,
    reconcile_universe_board_job_activity,
)
from hfvg.activities.concept_frame import (
    finish_concept_frames_activity,
    generate_concept_frame_activity,
    reconcile_concept_frame_job_activity,
)
from hfvg.activities.ref_generation import (
    generate_ref_activity,
    generate_ref_edit_activity,
    load_ref_edit_specs_activity,
    load_refs_to_generate_activity,
)
from hfvg.activities.g1_plan import compute_g1_plan_activity
from hfvg.activities.save_assets import save_asset_locally
from hfvg.activities.pre_approved import prepare_pre_approved_still_activity
from hfvg.activities.story_shaping import (
    generate_story_shape_activity,
    critique_story_shape_activity,
    revise_story_shape_activity,
    update_story_shape_activity,
    assign_shots_to_beats_activity,
)
from hfvg.studio_db import approve_g2_shots, list_anchor_stills
from hfvg.config import config
from hfvg.ledger import Ledger
from hfvg.log_safety import quiet_http_client_logs
from hfvg.temporal_converter import temporal_data_converter
from hfvg.workflows import EpisodeWorkflow, PostingWorkflow, ShotWorkflow, ReconcilePendingJobsWorkflow
from hfvg.workflows.episode_v2 import EpisodeWorkflowV2
from hfvg.workflows.cast_sheet import CastSheetWorkflow
from hfvg.workflows.balance_check import BalanceCheckWorkflow
from hfvg.workflows.universe_board import UniverseBoardWorkflow, universe_task_queue
from hfvg.workflows.concept_frame import ConceptFrameWorkflow, frames_task_queue

logging.basicConfig(level=logging.INFO)
quiet_http_client_logs()
logger = logging.getLogger(__name__)


PRODUCTION_ACTIVITIES = [
    activities.submit_still_job_enforced,
    activities.submit_clip_job_enforced,
    activities.await_job_enforced,
    activities.poll_job_status,
    activities.resolve_landed_start_still,
    activities.check_round_budget_activity,
    activities.commit_job_budget,
    activities.release_job_budget,
    activities.mark_job_pending_reconcile,
    activities.precheck_still_qc,
    activities.precheck_clip_qc,
    activities.review_still,
    activities.review_clip,
    activities.assemble_mute_edit,
    activities.check_assembly_qc,
    activities.trim_clips,
    activities.render_edit,
    activities.mix_audio,
    activities.generate_voiceover,
    activities.generate_sfx,
    activities.generate_music,
    activities.load_audio_plan,
    activities.mix_and_deliver,
    activities.check_delivery_qc,
    activities.post_to_platform,
    activities.record_shot_result,
    activities.get_episode_user_id_activity,
    activities.load_gate_policy_activity,
    activities.parse_beatmap_activity,
    activities.preflight_validate_episode_activity,
    activities.recheck_refs_activity,
    activities.upsert_episode_activity,
    activities.approve_g108_activity,
    activities.check_live_mode_and_g108,
    verify_episode_files_activity,
    generate_ref_activity,
    generate_ref_edit_activity,
    load_ref_edit_specs_activity,
    load_refs_to_generate_activity,
    compute_g1_plan_activity,
    save_asset_locally,
    prepare_pre_approved_still_activity,
    generate_story_shape_activity,
    critique_story_shape_activity,
    revise_story_shape_activity,
    update_story_shape_activity,
    assign_shots_to_beats_activity,
    approve_g2_shots,
    list_anchor_stills,
    generate_run_report,
    reserve_credits_activity,
    commit_credits_activity,
    release_credits_activity,
    update_credit_cap_activity,
    init_episode_credit_line_activity,
    init_episode_budget_lines_activity,
    acquire_run_lock,
    release_run_lock,
    activities.attempt_moderation_recovery,
    activities.get_pending_reconcile_jobs,
    activities.detect_stalled_jobs,
    activities.land_late_asset,
    activities.record_reconcile_outcome,
    generate_cast_sheet_image_activity,
    finish_cast_sheet_jobs_activity,
    reconcile_cast_sheet_job_activity,
    reconcile_universe_board_job_activity,
    reconcile_concept_frame_job_activity,
    scheduled_balance_check,
]


PRODUCTION_WORKFLOWS = [
    EpisodeWorkflow,
    EpisodeWorkflowV2,
    ShotWorkflow,
    PostingWorkflow,
    ReconcilePendingJobsWorkflow,
    CastSheetWorkflow,
    BalanceCheckWorkflow,
]

# Live mood boards run on their own task queue (universe_task_queue(TASK_QUEUE)): the API starts one
# only while a worker polls it, so an older worker never receives a board it cannot make.
UNIVERSE_WORKFLOWS = [UniverseBoardWorkflow]
UNIVERSE_ACTIVITIES = [generate_universe_board_image_activity, finish_universe_board_activity]
# First frames (a shot's start frame options) likewise run on their own task queue
# (frames_task_queue(TASK_QUEUE)), started only while a worker polls it.
FRAMES_WORKFLOWS = [ConceptFrameWorkflow]
FRAMES_ACTIVITIES = [generate_concept_frame_activity, finish_concept_frames_activity]


def production_workers(client, task_queue: str) -> list[Worker]:
    """The worker on the main task queue and the ones on its mood board and first frames task queues."""
    return [
        Worker(client, task_queue=task_queue, workflows=PRODUCTION_WORKFLOWS, activities=PRODUCTION_ACTIVITIES),
        Worker(client, task_queue=universe_task_queue(task_queue), workflows=UNIVERSE_WORKFLOWS,
               activities=UNIVERSE_ACTIVITIES),
        Worker(client, task_queue=frames_task_queue(task_queue), workflows=FRAMES_WORKFLOWS,
               activities=FRAMES_ACTIVITIES),
    ]


async def setup_schedules(client, task_queue: str) -> bool:
    """Create/update the reconciler + stall watchdog Temporal Schedule (idempotent).

    Disabled with RECONCILE_SCHEDULE_ENABLED=false (then run ``hfvg reconcile`` yourself).
    Returns True when the schedule was ensured."""
    from hfvg.workflows.reconcile import RECONCILE_SCHEDULE_ID, ensure_reconcile_schedule

    if os.getenv("RECONCILE_SCHEDULE_ENABLED", "true").lower() != "true":
        logger.warning("RECONCILE_SCHEDULE_ENABLED is not true: reconciler schedule NOT created")
        return False
    await ensure_reconcile_schedule(client, task_queue)
    logger.info(f"Reconcile schedule {RECONCILE_SCHEDULE_ID} ensured")
    return True


async def setup_balance_check_schedule(client, task_queue: str) -> bool:
    """Create/update the balance check schedule (balance readings, low-balance alerts, provider
    usage sync). Disabled with BALANCE_CHECK_SCHEDULE_ENABLED=false (the dashboard then says so).
    A failure is logged and does not stop the worker. Returns True when the schedule was ensured."""
    from hfvg.balance_monitor import balance_check_schedule_enabled
    from hfvg.workflows.balance_check import BALANCE_CHECK_SCHEDULE_ID, ensure_balance_check_schedule

    if not balance_check_schedule_enabled():
        logger.warning("BALANCE_CHECK_SCHEDULE_ENABLED is not true: balance check schedule NOT created")
        return False
    try:
        await ensure_balance_check_schedule(client, task_queue)
    except Exception as e:  # noqa: BLE001 - episodes keep running without the schedule
        logger.error(f"Balance check schedule not ensured: {e}")
        return False
    logger.info(f"Balance check schedule {BALANCE_CHECK_SCHEDULE_ID} ensured")
    return True


async def main():
    """Start the Temporal worker."""
    logger.info("Initializing ledger database...")
    ledger = Ledger()
    await ledger.init_db()

    # Before any activity reads a show profile: episodes that started under the legacy adapter stay on it
    from hfvg.migrations import migrate_show_profile_pins
    await migrate_show_profile_pins(config.database_path())

    # Automated QC judges (HFVG_QC_JUDGES_ENABLED, default off: nothing registered, live QC escalates)
    from hfvg.qc.judges import register_qc_judges
    register_qc_judges("worker")

    logger.info(f"Connecting to Temporal at {config.TEMPORAL_HOST}...")
    client = await Client.connect(
        config.TEMPORAL_HOST,
        namespace=config.TEMPORAL_NAMESPACE,
        data_converter=temporal_data_converter,
    )

    logger.info(f"Starting worker on task queues: {config.TASK_QUEUE}, {universe_task_queue(config.TASK_QUEUE)}, "
                f"{frames_task_queue(config.TASK_QUEUE)}")
    workers = production_workers(client, config.TASK_QUEUE)

    # Reconciler + stall watchdog run on a Temporal Schedule (RECONCILE_INTERVAL_MINUTES)
    await setup_schedules(client, config.TASK_QUEUE)
    await setup_balance_check_schedule(client, config.TASK_QUEUE)

    logger.info("Worker running. Press Ctrl+C to exit.")
    await asyncio.gather(*(worker.run() for worker in workers))


if __name__ == "__main__":
    asyncio.run(main())
