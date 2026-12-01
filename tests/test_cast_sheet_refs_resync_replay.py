"""Replay safety for a G2 resync that takes new sheet pictures of a locked look (docs/CAST.md, "Replacing
the sheet pictures of a locked look").

fixtures/replay/cast_sheet_refs_resync_refused.json holds a real history recorded on
cursor/harness-show-separation c3cc6f2 (before this change) by
scripts/capture_cast_sheet_refs_resync_history.py (local Temporal server, the gate tests' dry-run
harness): A01 has a locked cast character and is approved at G2; the sheet pictures of the locked
version are replaced (archived, a new sheet, the lock hash recomputed with the same words) and
resync_shot_plans is refused, as changed ref keys were then - a run at G2 when this deploys, the first
``parked_events`` events - then G2 is approved, both clips are made and the run completes. Its second
parse changed only the cast-library ref keys, so this code reaches the new branch on replay.

Taking the new sheet pictures is behind workflow.patched("g2-resync-cast-sheet-refs-v1:<update id>"): a
history recorded without that marker replays the refusal it recorded (tests/test_cast_sheet_refs_resync.py
replays one recorded with it)."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner
from temporalio.workflow import NondeterminismError

from hfvg.plan_resync import plan_resync, sheet_ref_change
from hfvg.temporal_converter import temporal_data_converter
from hfvg.worker import PRODUCTION_WORKFLOWS
from hfvg.workflows.episode_v2 import CAST_REVISION_RESYNC_PATCH, SHEET_REF_RESYNC_PATCH
from tests.test_cast_revision_resync_replay import (
    _history, _patches, _replayer, _results, _scheduled, _UpdateOutcomes, _updates,
)

FIXTURE = Path(__file__).parent / "fixtures" / "replay" / "cast_sheet_refs_resync_refused.json"
REFUSAL = "Cannot resync shot plans: A01: ref_keys changed (structural; needs a new G1 plan)"


def _doc() -> dict:
    return json.loads(FIXTURE.read_text())


def test_fixture_is_a_refused_resync_of_new_sheet_pictures_at_g2():
    doc = _doc()
    events = doc["history"]["events"]
    parked = events[:doc["parked_events"]]
    assert doc["captured_on_commit"].startswith("c3cc6f2") and doc["workflow_type"] == "EpisodeWorkflowV2"
    assert _updates(parked) == ["approve_g1_shot_plan", "approve_shot", "resync_shot_plans"]
    assert _updates(events) == ["approve_g1_shot_plan", "approve_shot", "resync_shot_plans", "approve_g2_scene_stills"]
    (refused,) = [e["workflowExecutionUpdateCompletedEventAttributes"]["outcome"]["failure"]["message"]
                  for e in parked if "failure" in e.get("workflowExecutionUpdateCompletedEventAttributes", {})
                  .get("outcome", {})]
    assert refused == doc["refusal"] == REFUSAL
    assert not _scheduled(parked, "approve_g2_shots"), "parked at G2: not approved yet"
    assert not any(p.startswith((SHEET_REF_RESYNC_PATCH, CAST_REVISION_RESYNC_PATCH)) for p in _patches(events))
    assert events[-1]["eventType"] == "EVENT_TYPE_WORKFLOW_EXECUTION_COMPLETED"

    # the re-parse changed only the cast-library ref keys: this code takes them when the marker is there
    first, again = (r["shots"] for r in _results(parked, "parse_beatmap_activity"))
    assert first[0]["shot_meta"] == again[0]["shot_meta"] and first[1] == again[1]
    assert first[0]["ref_keys"] != again[0]["ref_keys"]
    assert all(k.startswith(("cast:img:", "cast:comp:")) for k in first[0]["ref_keys"] + again[0]["ref_keys"])
    assert plan_resync(first, again)["problems"] == ["A01: ref_keys changed (structural; needs a new G1 plan)"]
    assert plan_resync(first, again, cast_revisions=True)["problems"] == plan_resync(first, again)["problems"]
    taken = plan_resync(first, again, sheet_ref_revisions=True)
    assert taken["problems"] == [] and set(taken["changes"]) == {"A01"}
    assert taken["changes"]["A01"]["ref_keys"] == again[0]["ref_keys"]
    assert taken["sheet_ref_revisions"]["A01"] == {k: sheet_ref_change(first[0], again[0])[k]
                                                   for k in ("removed", "added")}


async def test_the_run_parked_at_g2_after_the_refusal_replays_on_this_code():
    doc = _doc()
    history = _history(doc, doc["history"]["events"][:doc["parked_events"]])
    assert (await _replayer().replay_workflow(history)).replay_failure is None


async def test_the_whole_run_replays_on_this_code():
    doc = _doc()
    assert (await _replayer().replay_workflow(_history(doc, doc["history"]["events"]))).replay_failure is None


async def test_on_replay_the_refused_resync_is_refused_again():
    """Replay does not compare an update's outcome (the resync taken instead of refused replays without
    a failure too), so the run's state is only the one it had if the handler refuses it again."""
    doc = _doc()
    seen = _UpdateOutcomes()
    replayer = Replayer(workflows=PRODUCTION_WORKFLOWS, data_converter=temporal_data_converter,
                        interceptors=[seen], workflow_runner=UnsandboxedWorkflowRunner())
    assert (await replayer.replay_workflow(_history(doc, doc["history"]["events"]))).replay_failure is None
    assert seen.outcomes == [("approve_g1_shot_plan", None), ("approve_shot", None),
                             ("resync_shot_plans", REFUSAL), ("approve_g2_scene_stills", None)]


async def test_replay_catches_a_changed_command():
    """The replay check can fail: the same history with the G2 approval's DB write recorded as another
    activity type no longer matches what the workflow code schedules."""
    doc = copy.deepcopy(_doc())
    (approve,) = _scheduled(doc["history"]["events"], "approve_g2_shots")
    approve["activityTaskScheduledEventAttributes"]["activityType"]["name"] = "record_shot_result"
    with pytest.raises(NondeterminismError):
        await _replayer().replay_workflow(_history(doc, doc["history"]["events"]))
