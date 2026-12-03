"""An episode's own retry limits reach its running workflow with the retry update (docs/EPISODE-LIMITS.md).

retry_shot(shot, prompt_append, max_retries) and retry_clip(..., clip_route, max_paid_retries) carry
the episode's own limit when it has one (the API and CLI send it); without it the worker's
MAX_SHOT_RETRIES / MAX_PAID_RETRIES_PER_SHOT_PER_ROUND apply as before. The limit is checked in the
update validators, whose refusals are not recorded, so an accepted retry replays the same whatever the
server-wide limits are later: the env can go back to its defaults while an episode that ran under its
own (higher) limits keeps replaying.

Real EpisodeWorkflowV2 + ShotWorkflow children, production activities in DRY_RUN."""
from __future__ import annotations

import asyncio

import pytest
from temporalio.client import WorkflowUpdateFailedError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from hfvg.budget import BudgetLedger
from hfvg.config import config
from hfvg.workflows.episode_v2 import EpisodeWorkflowV2, retry_limit_problem
from hfvg.workflows.shot import ShotWorkflow
from tests.lint_helpers import lint_ok
from tests.test_ep05_review_gaps import _escalating_review
from tests.test_moderation_recovery import Harness, _child_result, _until, _wait, dry_env  # noqa: F401
from tests.test_picture_assembly_round3 import (  # noqa: F401
    MOVING,
    TASK_QUEUE,
    ClipFactory,
    _write_episode,
    needs_ffmpeg,
    no_counter,
)
from tests.test_shot_retry_limit import (
    _accepted_retry_updates,
    _mentions,
    _parked_at_g2,
    _still_landed,
    _worker,
)


def test_a_retry_limit_sent_with_an_update_must_be_a_small_whole_number():
    assert [retry_limit_problem(v) for v in (None, 0, 1, 20)] == [None] * 4
    for bad in (-1, 21, True, 2.5, "3"):
        assert "must be a whole number from 0 to 20" in retry_limit_problem(bad), bad


async def _refused(handle, name: str, args: list, update_id: str) -> str | None:
    try:
        await handle.execute_update(name, args=args, id=update_id)
    except WorkflowUpdateFailedError as e:
        return str(e.cause)
    return None


async def _update(handle, name: str, args: list):
    """An update that must be accepted: a validator refusal fails as an AssertionError (redgreen)."""
    try:
        return await handle.execute_update(name, args=args)
    except WorkflowUpdateFailedError as e:
        raise AssertionError(f"{name}{args} refused: {e.cause}") from e


@pytest.mark.asyncio
@pytest.mark.timeout(180)
async def test_retry_shot_runs_under_the_limit_sent_with_it_and_replays_under_any_server_limit(
        dry_env, tmp_path, no_counter, monkeypatch):  # noqa: F811
    ep = "ep-own-stills"
    monkeypatch.setattr(config, "MAX_SHOT_RETRIES", 1)
    async with await WorkflowEnvironment.start_local() as env:
        async with _worker(env, Harness({})):
            handle = await _parked_at_g2(env, tmp_path, ep)
            # the episode's own limit (3) over the worker's (1)
            for n in (1, 2, 3):
                result = await _update(handle, "retry_shot", ["A01", None, 3])
                assert (result["status"], result["workflow_id"]) == ("queued", f"{ep}-shot-A01-retry{n}"), result
                await _wait(handle, lambda s: not s["pending_retries"], what=f"retry {n} landed")
                await _still_landed(env.client, f"{ep}-shot-A01-retry{n}")
            assert await _refused(handle, "retry_shot", ["A01", None, 3], "over-own") == \
                "Max retries (3) exceeded for shot A01"
            # an update without the episode's limit gets the worker's
            assert await _refused(handle, "retry_shot", ["A01"], "over-server") == "Max retries (1) exceeded for shot A01"
            for bad in (-1, 21):
                refusal = await _refused(handle, "retry_shot", ["A01", None, bad], f"bad-limit-{bad}")
                assert "must be a whole number from 0 to 20" in refusal, refusal
            state = await handle.query("get_state")
            assert state["shot_attempts"]["A01"] == 4 and state["current_gate"] == "G2_SCENE_STILLS", state
            await handle.terminate("test done")
            history = await handle.fetch_history()

    assert len(_accepted_retry_updates(history)) == 3
    assert not any(_mentions(history, i) for i in ("over-own", "over-server", "bad-limit-")), \
        "validator refusals leave no history"
    monkeypatch.setattr(config, "LEGACY_MAX_SHOT_RETRIES", 0)
    for limit in (0, 1, 5):
        monkeypatch.setattr(config, "MAX_SHOT_RETRIES", limit)
        result = await Replayer(workflows=[EpisodeWorkflowV2]).replay_workflow(history, raise_on_replay_failure=False)
        assert result.replay_failure is None, (limit, result.replay_failure)


@needs_ffmpeg
@pytest.mark.asyncio
@pytest.mark.timeout(300)
async def test_retry_clip_runs_under_the_limit_sent_with_it_and_replays_under_any_server_limit(
        dry_env, tmp_path, no_counter, monkeypatch):  # noqa: F811
    ep = "ep-own-clips"
    monkeypatch.setattr(config, "MAX_PAID_RETRIES_PER_SHOT_PER_ROUND", 1)
    # the round ledger checks the episode's own limit too (check_round_budget_activity, the paid submit)
    await BudgetLedger(dry_env).set_episode_limits(
        ep, set_limits={"max_paid_retries_per_shot_per_round": 3}, reason="three clip takes approved", set_by="test")
    h = Harness({})
    clips = ClipFactory(tmp_path, [MOVING])
    async with await WorkflowEnvironment.start_local() as env:
        acts = [a for a in h.activities("kling") if getattr(a, "__temporal_activity_definition").name
                not in ("save_asset_locally", "review_clip")] + [clips.activity(), _escalating_review()]
        async with Worker(env.client, task_queue=TASK_QUEUE, workflows=[EpisodeWorkflowV2, ShotWorkflow],
                          activities=acts):
            beatmap = _write_episode(tmp_path, ep, lint_ok("A heron waits by the pond"))
            handle = await env.client.start_workflow(
                "EpisodeWorkflowV2", args=[ep, beatmap, True, None, None, None], id=ep, task_queue=TASK_QUEUE)
            await _wait(handle, lambda s: s["current_gate"] == "G1_SHOT_PLAN", what="G1")
            await handle.execute_update("approve_g1_shot_plan")
            await _wait(handle, lambda s: s["current_gate"] == "G2_SCENE_STILLS", what="G2")
            await _until(lambda: h.still_calls, what="still")
            await asyncio.sleep(0.5)
            await handle.execute_update("approve_g2_scene_stills")
            await _child_result(env, f"{ep}-shot-A01", timeout=90)
            await _wait(handle, lambda s: s["current_gate"] == "G_FINAL_CUT"
                        and (s["assembly"]["qc"] or {}).get("verdict"), timeout=90, what="edit 1")

            async def take(n: int, args: list) -> None:
                result = await _update(handle, "retry_clip", args)
                assert result["retry"] == n, result
                await _child_result(env, f"{ep}-shot-A01-clipretry{n}", timeout=90)
                await _wait(handle, lambda s: not s["pending_clip_retries"], what=f"clip retry {n} landed")

            await take(1, ["A01", "first take", None])  # the worker's limit (1): the old 3-arg shape
            assert await _refused(handle, "retry_clip", ["A01", "again", None], "over-server") == \
                "Cannot retry clip for A01: max paid clip retries per shot per round (1) reached"
            await take(2, ["A01", "second take", None, None, None, 3])
            await take(3, ["A01", "third take", None, None, None, 3])
            assert await _refused(handle, "retry_clip", ["A01", "fourth", None, None, None, 3], "over-own") == \
                "Cannot retry clip for A01: max paid clip retries per shot per round (3) reached"
            refusal = await _refused(handle, "retry_clip", ["A01", "bad", None, None, None, -1], "bad-limit")
            assert "must be a whole number from 0 to 20" in refusal, refusal
            state = await handle.query("get_state")
            assert state["clip_retries"] == {"A01": 3}, state["clip_retries"]
            await handle.terminate("test done")
            history = await handle.fetch_history()

    assert not any(_mentions(history, i) for i in ("over-server", "over-own", "bad-limit")), \
        "validator refusals leave no history"
    # the server limit back on its default (1), or lower: the three recorded takes replay as they ran
    for limit in (0, 1, 2):
        monkeypatch.setattr(config, "MAX_PAID_RETRIES_PER_SHOT_PER_ROUND", limit)
        result = await Replayer(workflows=[EpisodeWorkflowV2, ShotWorkflow]).replay_workflow(
            history, raise_on_replay_failure=False)
        assert result.replay_failure is None, (limit, result.replay_failure)
