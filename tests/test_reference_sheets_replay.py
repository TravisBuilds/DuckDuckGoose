"""Replay safety for places and outfits of the cast library (docs/CAST.md, "Places and outfits").

Places and outfits plan inside activities (the parse activity, hfvg.cast_plan), whose results the
workflow history records; no workflow code changed for them, so no new patch. These tests replay every
captured history of tests/fixtures/replay on this code, and a captured G2 history whose recorded shot
plans carry a cast-library place and a worn outfit (as a run planned with this code records them):
it replays, and the resync it refused is refused the same way."""

from __future__ import annotations

import base64
import copy
import json
from pathlib import Path

import pytest

from tests.test_cast_revision_resync_replay import (
    _decode,
    _history,
    _replayer,
    _results,
    _scheduled,
    _updates,
)

FIXTURES = sorted((Path(__file__).parent / "fixtures" / "replay").glob("*.json"))
RESYNC_FIXTURE = Path(__file__).parent / "fixtures" / "replay" / "cast_sheet_refs_resync_refused.json"
PLACE_KEY = "cast:img:" + "a" * 64 + ".png"
OUTFIT_KEY = "cast:img:" + "b" * 64 + ".png"


def _encode(value) -> str:
    return base64.b64encode(json.dumps(value, separators=(",", ":")).encode()).decode()


def test_the_fixtures_are_the_captured_histories():
    assert len(FIXTURES) >= 7
    for path in FIXTURES:
        doc = json.loads(path.read_text())
        assert doc["workflow_type"] in ("EpisodeWorkflowV2", "ShotWorkflow"), path.name
        assert doc["history"]["events"][0]["eventType"] == "EVENT_TYPE_WORKFLOW_EXECUTION_STARTED", path.name


@pytest.mark.asyncio
@pytest.mark.parametrize("path", FIXTURES, ids=[p.stem for p in FIXTURES])
async def test_every_captured_history_replays_on_this_code(path):
    doc = json.loads(path.read_text())
    events = doc["history"]["events"]
    if doc.get("parked_events"):
        await _replayer().replay_workflow(_history(doc, events[:doc["parked_events"]]))
    await _replayer().replay_workflow(_history(doc, events))


def _with_place_and_outfit(doc: dict) -> dict:
    """The resync fixture with a cast-library place and a worn outfit in the first shot's recorded plan,
    in both parses (the first plan and the resync's), as hfvg.cast_plan plans them."""
    doc = copy.deepcopy(doc)
    events = doc["history"]["events"]
    ids = {e["eventId"] for e in _scheduled(events, "parse_beatmap_activity")}
    changed = 0
    for event in events:
        done = event.get("activityTaskCompletedEventAttributes", {})
        if done.get("scheduledEventId") not in ids:
            continue
        payload = done["result"]["payloads"][0]
        result = _decode(payload)
        shot = result["shots"][0]
        character = shot["shot_meta"]["cast"][0]["character"]
        shot["shot_meta"]["props"] = [
            {"slug": "harbour", "kind": "place", "name": "Harbour",
             "clause": "Harbour (the setting): a stone quay at dusk.", "version": 1, "locked": True},
            {"slug": "gala-suit", "kind": "outfit", "name": "Gala suit", "version": 1, "locked": True,
             "clause": "Gala suit (outfit): a navy three-piece suit, worn by Lead.", "wearer": character},
        ]
        shot["ref_keys"] = list(shot["ref_keys"]) + [OUTFIT_KEY, PLACE_KEY]
        payload["data"] = _encode(result)
        changed += 1
    assert changed == 2
    return doc


@pytest.mark.asyncio
async def test_a_run_planned_with_a_place_and_an_outfit_replays_and_decides_the_same():
    from tests.test_cast_sheet_refs_resync_replay import REFUSAL, _UpdateOutcomes

    original = json.loads(RESYNC_FIXTURE.read_text())
    doc = _with_place_and_outfit(original)
    events = doc["history"]["events"]
    first, again = (r["shots"] for r in _results(events, "parse_beatmap_activity"))
    assert [p["kind"] for p in first[0]["shot_meta"]["props"]] == ["place", "outfit"]
    assert first[0]["shot_meta"] == again[0]["shot_meta"]
    assert _updates(events) == _updates(original["history"]["events"])

    from temporalio.worker import Replayer, UnsandboxedWorkflowRunner

    from hfvg.temporal_converter import temporal_data_converter
    from hfvg.worker import PRODUCTION_WORKFLOWS

    outcomes = _UpdateOutcomes()
    replayer = Replayer(workflows=PRODUCTION_WORKFLOWS, data_converter=temporal_data_converter,
                        interceptors=[outcomes], workflow_runner=UnsandboxedWorkflowRunner())
    await replayer.replay_workflow(_history(doc, events[:doc["parked_events"]]))
    assert ("resync_shot_plans", REFUSAL) in outcomes.outcomes
    await _replayer().replay_workflow(_history(doc, events))
