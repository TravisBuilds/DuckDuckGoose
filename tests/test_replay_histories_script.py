"""scripts/replay_histories.py: the replay of exported histories an operator runs before a worker deploy."""

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPLAY = ROOT / "tests" / "fixtures" / "replay"
_spec = importlib.util.spec_from_file_location("replay_histories", ROOT / "scripts" / "replay_histories.py")
replay_histories = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(replay_histories)


def test_the_fixture_histories_and_a_cli_export_replay(tmp_path, capsys):
    fixtures = sorted(REPLAY.glob("*.json"))
    doc = json.loads(fixtures[0].read_text())
    export = tmp_path / f"{doc['workflow_id']}.json"
    export.write_text(json.dumps(doc["history"]))  # the CLI's export: the history alone
    assert replay_histories.main([str(p) for p in (*fixtures, export)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[-1] == f"{len(fixtures) + 1} replayed, 0 failed"
    assert [line.split()[0] for line in lines[:-1]] == ["OK"] * (len(fixtures) + 1)


def test_a_history_that_does_not_replay_fails_the_check(tmp_path, capsys):
    doc = json.loads((REPLAY / "open_run_heartbeat_timeout.json").read_text())
    scheduled = next(e["activityTaskScheduledEventAttributes"] for e in doc["history"]["events"]
                     if "activityTaskScheduledEventAttributes" in e)
    scheduled["activityType"]["name"] = "an_activity_this_code_never_schedules"
    tampered = tmp_path / "tampered.json"
    tampered.write_text(json.dumps(doc))
    assert replay_histories.main([str(tampered)]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith(f"FAIL {tampered}: ") and lines[-1] == "0 replayed, 1 failed"


def test_without_a_file_it_prints_how_to_export_the_histories(capsys):
    assert replay_histories.main([]) == 2
    assert "temporal workflow show --workflow-id <id> --output json" in capsys.readouterr().out
