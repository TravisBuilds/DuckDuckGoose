"""
Support activities for workflow data loading.

These activities handle non-deterministic I/O operations
that workflows cannot perform directly.
"""

import asyncio
import os
from pathlib import Path
from temporalio import activity

from hfvg.episode_parser import parse_beatmap as _parse_beatmap
from hfvg.gates import load_policy as _load_policy, GatePolicy
from hfvg.shot_data import (
    _read_json,
    episode_profile,
    load_episode_options,
    load_shot_plans,
    merge_into_shots,
    parse_shots,
    pre_approved_still_paths,
    resolve_refs,
    shots_json_path,
)


@activity.defn
async def get_episode_user_id_activity(episode_id: str) -> str | None:
    """Get the episode owner's user_id. Fast db lookup for audio job attribution."""
    from hfvg.studio_db import get_episode_user_id
    db_path = os.getenv("DATABASE_PATH", "./data/studio.db")
    return await get_episode_user_id(db_path, episode_id)


@activity.defn
async def load_gate_policy_activity(project: str | None = None) -> dict:
    """
    Load gate policy from filesystem (activity for workflow).
    
    Args:
        project: Project name. If None, reads from HFVG_PROJECT env var (default: 'neutral')
    
    Returns:
        Policy data as dict (serializable)
    """
    policy = _load_policy(project)
    
    # Return serializable policy data
    return {
        "schema_version": policy.schema_version,
        "series": policy.series,
        "harness": policy.harness,
        "gates": policy.gates,
        "owner_approval_points": policy.owner_approval_points,
        "budgets": policy.budgets,
        "rules": policy.rules,
    }


def live_data_required(require: bool) -> bool:
    """Per-shot data is mandatory when the episode is not dry or the DRY_RUN kill switch is off."""
    return bool(require) or os.getenv("DRY_RUN", "true").lower() != "true"


@activity.defn
async def parse_beatmap_activity(
    beatmap_path: str | None = None,
    episode_id: str | None = None,
    require_shot_data: bool = False,
) -> dict:
    """
    Parse beatmap file from filesystem (activity for workflow) and overlay per-shot private data.

    Args:
        beatmap_path: Path to BEATMAP.md, or None to use fixture
        episode_id: when given, shots.json/refs.json (SHOTS_JSON_PATH / REFS_JSON_PATH or the
            episode dir) are loaded and merged: prompt as-is, shot_meta, params, tags, refs.
        require_shot_data: live mode: refuse (ShotDataError) when that data is missing/inconsistent.
            Also forced on when DRY_RUN=false.

    Returns:
        Parsed beatmap dict with shots list (wraps parse_beatmap result)

    Parsing and cast planning are blocking (files, SQLite that may wait for another transaction's
    lock, composite sheets and lock hashes): they run in a thread, so the worker's event loop keeps
    running every other activity meanwhile.
    """
    return await asyncio.to_thread(_parse_and_plan, beatmap_path, episode_id, require_shot_data)


def _parse_and_plan(beatmap_path: str | None, episode_id: str | None, require_shot_data: bool) -> dict:
    # the beatmap's character codes are the episode's show data (no episode: the neutral default's, none)
    profile = episode_profile(episode_id) if episode_id else None
    if beatmap_path:
        shots = _parse_beatmap(beatmap_path, profile)
    else:
        # Use synthetic fixture for dry-run
        fixture_path = Path(__file__).parent.parent.parent / "tests" / "fixtures" / "sample_beatmap.md"
        shots = _parse_beatmap(str(fixture_path), profile)

    # parse_beatmap returns a list of shots; wrap in dict for workflow
    shots = shots if isinstance(shots, list) else []
    if episode_id:
        require = live_data_required(require_shot_data)
        plans = load_shot_plans(episode_id, require)
        shots = merge_into_shots(episode_id, shots, plans, require)
        # Episode-level shots.json options (continuity_hard_checks); input-driven for the workflow
        return {"shots": shots, "episode_options": load_episode_options(episode_id)}
    return {"shots": shots}


@activity.defn
async def recheck_refs_activity(episode_id: str, ref_keys_by_shot: dict[str, list[str]]) -> dict:
    """G2.01 re-check: which refs exist on disk NOW (files may have been produced since planning).
    The file checks run in a thread, off the worker's event loop."""
    return await asyncio.to_thread(_recheck_refs, episode_id, ref_keys_by_shot)


def _recheck_refs(episode_id: str, ref_keys_by_shot: dict[str, list[str]]) -> dict:
    pre_paths: dict[str, str] = {}
    path = shots_json_path(episode_id)
    if path.is_file():  # refs.json may point at a shot's pre-approved still (pre_approved_still_of)
        pre_paths = pre_approved_still_paths(episode_id, parse_shots(_read_json(path, "shots.json")))
    return resolve_refs(episode_id, ref_keys_by_shot, pre_paths)


@activity.defn
async def upsert_episode_activity(
    episode_id: str,
    beatmap_path: str | None = None,
    dry_run: bool = True,
) -> None:
    """
    Upsert episode record at workflow start.
    
    Sets live_mode = not dry_run. This is the single source of truth for whether
    an episode is in live mode (no separate manual "set live" step).
    
    Args:
        episode_id: Episode identifier
        beatmap_path: Path to beatmap file
        dry_run: If False, sets live_mode=1
    """
    from hfvg.studio_db import upsert_episode
    
    db_path = os.getenv("DATABASE_PATH", "./data/studio.db")
    await upsert_episode(
        db_path,
        episode_id,
        beatmap_path=beatmap_path,
        live_mode=not dry_run,
    )
    activity.logger.info(
        f"Upserted episode {episode_id} (live_mode={not dry_run}, beatmap={beatmap_path})"
    )


@activity.defn
async def approve_g108_activity(episode_id: str) -> None:
    """
    Approve G1.08 credit plan when G1_SHOT_PLAN gate is approved.
    
    G1 approval implies credit plan approval (they're presented together),
    so this is called automatically when G1 is approved.

    The workflow calls it in live runs only, before the first paid ref or still, so the audio plan's
    voices are checked again here: a plan whose voice-over lines cannot be spoken stops the run now
    (non-retryable VoiceCheckFailed) instead of at the voice-over after the stills and clips are paid.
    
    Args:
        episode_id: Episode identifier
    """
    from temporalio.exceptions import ApplicationError
    from hfvg.studio_db import approve_g108
    from hfvg.voice_check import audio_plan_voice_problems

    problems = audio_plan_voice_problems(episode_id, live=True)
    if problems:
        raise ApplicationError(f"Refusing to spend on {episode_id}: {'; '.join(problems)}",
                               type="VoiceCheckFailed", non_retryable=True)
    
    db_path = os.getenv("DATABASE_PATH", "./data/studio.db")
    await approve_g108(db_path, episode_id, user="workflow")
    activity.logger.info(f"Approved G1.08 credit plan for {episode_id} via G1_SHOT_PLAN approval")
