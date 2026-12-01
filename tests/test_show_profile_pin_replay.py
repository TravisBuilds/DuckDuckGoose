"""Replay safety for the neutral show-profile fallback (docs/SHOW-PROFILE.md, "Pins").

The histories in fixtures/replay/ were recorded by workers on which an episode without a show.json was
read through the legacy adapter: the plans their parse_beatmap_activity recorded carry the adapter's
layout (the beatmap role, the series flags in shot_meta). Their parked prefixes (``parked_events``) are
runs waiting at a gate when this deploys, like the live ones.

A show profile is read by activities only, never by workflow code, so what the episode's folder
resolves to cannot change a replay: every history replays on this code whether the folder gets the
neutral default, is pinned to the adapter, holds a show.json and a pin that do not load, or is gone.
What the pin keeps is the run's next activities: the migration pins the started episode, and the
beatmap the workflow parses again (a resync, a reload) parses into the plan the history recorded, so
the run finishes with the profile it started with. Without the pin it would parse into the neutral
default's plan instead.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest
from temporalio.client import WorkflowHistory
from temporalio.testing import ActivityEnvironment
from temporalio.worker import Replayer

from hfvg import paths
from hfvg.activities.workflow_support import parse_beatmap_activity
from hfvg.budget import BudgetLedger
from hfvg.migrations import SHOW_PROFILE_PINS_MIGRATION, migrate_show_profile_pins
from hfvg.show_profile import PIN_FILE, PROFILE_FILE, episode_pin, resolve_show_profile, write_pin
from hfvg.temporal_converter import temporal_data_converter
from hfvg.worker import PRODUCTION_WORKFLOWS
from tests.test_picture_assembly_round3 import _write_episode

REPLAY = Path(__file__).parent / "fixtures" / "replay"
FIXTURES = sorted(p.name for p in REPLAY.glob("*.json"))
# episodes the capture wrote with tests.test_picture_assembly_round3._write_episode and no cast library:
# their folder is rebuilt from the recorded plan alone
REBUILDABLE = ["open_run_heartbeat_timeout.json", "recompose_with_flags.json",
               "shot_retry_refused_then_limit_raised.json"]
FOLDERS = ["neutral", "pinned", "broken", "gone"]


def _doc(name: str) -> dict:
    return json.loads((REPLAY / name).read_text())


def _payloads(container: dict) -> list:
    return [json.loads(base64.b64decode(p["data"])) if "data" in p else None for p in container.get("payloads", [])]


def _start(doc: dict) -> tuple[str, list]:
    attrs = doc["history"]["events"][0]["workflowExecutionStartedEventAttributes"]
    return attrs["workflowType"]["name"], _payloads(attrs.get("input", {}))


def _parses(events: list[dict]) -> list[tuple[list, dict]]:
    """(arguments, recorded result) of every parse_beatmap_activity in the history, in order."""
    scheduled, out = {}, []
    for e in events:
        attrs = e.get("activityTaskScheduledEventAttributes")
        if attrs and attrs["activityType"]["name"] == "parse_beatmap_activity":
            scheduled[e["eventId"]] = _payloads(attrs.get("input", {}))
        done = e.get("activityTaskCompletedEventAttributes")
        if done and done["scheduledEventId"] in scheduled:
            out.append((scheduled[done["scheduledEventId"]], _payloads(done["result"])[0]))
    return out


def _live_prefix(doc: dict) -> list[dict]:
    """The run as it waits at a gate when this deploys (the whole history when it was not parked)."""
    events = doc["history"]["events"]
    return events[:doc["parked_events"]] if "parked_events" in doc else events


async def _replay_failure(doc: dict, events: list[dict]) -> Exception | None:
    history = WorkflowHistory.from_json(doc["workflow_id"], {**doc["history"], "events": events})
    replayer = Replayer(workflows=PRODUCTION_WORKFLOWS, data_converter=temporal_data_converter)
    return (await replayer.replay_workflow(history, raise_on_replay_failure=False)).replay_failure


def _rebuild(tmp_path: Path, episode_id: str, plan: dict) -> str:
    """The episode's folder as the capture wrote it (its BEATMAP.md, a one-shot shots.json with the
    recorded prompt, refs.json and an empty prompt_kit.json): what the adapter used to fall back on."""
    shot = plan["shots"][0]
    return _write_episode(tmp_path, episode_id, shot["prompt"], shot.get("clip_prompt"))


def _folder(tmp_path: Path, episode_id: str, plan: dict | None, state: str) -> None:
    if state == "gone":
        return
    if plan is not None:
        _rebuild(tmp_path, episode_id, plan)
    folder = paths.episode_dir(episode_id)
    folder.mkdir(parents=True, exist_ok=True)
    if state == "pinned":
        write_pin(episode_id, reason="an episode that started under the legacy adapter", pinned_by="test")
    elif state == "broken":
        (folder / PIN_FILE).write_text(json.dumps({"schema": "hfvg.show-pin/1", "profile": "first-series"}))
        (folder / PROFILE_FILE).write_text(json.dumps({"schema": "hfvg.show/0"}))


def test_the_histories_were_recorded_under_the_adapter_fallback():
    for name in FIXTURES:
        doc = _doc(name)
        kind, args = _start(doc)
        if kind != "EpisodeWorkflowV2":
            assert kind == "ShotWorkflow" and args[1]["duck_role"] == "host", name  # the child's plan
            continue
        parses = _parses(doc["history"]["events"])
        assert parses and all(a[1] == args[0] for a, _ in parses), name
        for _, plan in parses:
            for shot in plan["shots"]:
                assert "duck_role" in shot and {"duck", "antler", "duck_declared"} <= set(shot["shot_meta"]), \
                    (name, shot["shot_id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("state", FOLDERS)
@pytest.mark.parametrize("name", FIXTURES)
async def test_every_parked_run_replays_whatever_its_folder_resolves_to(tmp_path, name, state):
    doc = _doc(name)
    kind, args = _start(doc)
    parses = _parses(doc["history"]["events"]) if kind == "EpisodeWorkflowV2" else []
    _folder(tmp_path, args[0], parses[0][1] if parses else None, state)
    failure = await _replay_failure(doc, _live_prefix(doc))
    assert failure is None, f"{name} ({state} folder): {failure!r}"
    failure = await _replay_failure(doc, doc["history"]["events"])
    assert failure is None, f"{name} ({state} folder), whole history: {failure!r}"


@pytest.mark.asyncio
@pytest.mark.parametrize("name", REBUILDABLE)
async def test_the_migration_pins_a_started_run_so_its_next_parse_matches_the_history(tmp_path, monkeypatch, name):
    monkeypatch.delenv("HFVG_SHOW_PROFILE_PATH", raising=False)
    doc = _doc(name)
    _, args = _start(doc)
    episode_id = args[0]
    (recorded_args, recorded), *_ = _parses(doc["history"]["events"])
    beatmap = _rebuild(tmp_path, episode_id, recorded)
    db_path = str(tmp_path / "test.db")
    ledger = BudgetLedger(db_path)
    await ledger.init_db()
    await ledger.init_episode_budget(episode_id)

    # before the migration the folder gets the neutral default: parsed again, the plan would change
    assert resolve_show_profile(episode_id).source == "default" and episode_pin(episode_id) is None
    neutral = await ActivityEnvironment().run(parse_beatmap_activity, beatmap, episode_id, recorded_args[2])
    assert neutral != recorded
    assert not [s for s in neutral["shots"] if "duck_role" in s or "duck" in s["shot_meta"]]

    assert await migrate_show_profile_pins(db_path) == [episode_id]
    pin = episode_pin(episode_id)
    assert pin["profile"] == "legacy-adapter" and pin["pinned_by"] == f"migration {SHOW_PROFILE_PINS_MIGRATION}"
    assert resolve_show_profile(episode_id).source == "legacy-adapter"
    again = await ActivityEnvironment().run(parse_beatmap_activity, beatmap, episode_id, recorded_args[2])
    assert again == recorded, "the pinned episode parses into the plan its history recorded"

    # the run replays with the pin, before and after the deploy, and the migration does not run twice
    assert await _replay_failure(doc, _live_prefix(doc)) is None
    assert await _replay_failure(doc, doc["history"]["events"]) is None
    assert await migrate_show_profile_pins(db_path) is None
