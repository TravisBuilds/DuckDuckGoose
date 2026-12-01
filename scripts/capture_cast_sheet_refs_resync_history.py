"""Record the history behind tests/test_cast_sheet_refs_resync_replay.py.

Run on the commit BEFORE a G2 resync takes new sheet pictures of a locked look (cursor/harness-show-separation
c3cc6f2), from the repo root of a checkout of that commit:

    python scripts/capture_cast_sheet_refs_resync_history.py tests/fixtures/replay/cast_sheet_refs_resync_refused.json

Real local Temporal dev server, the dry-run harness of the gate tests (tests.test_gate_correctness_round1:
two shots, the production activity list, the real studio DB) and a cast library in a temporary
directory. A01 has a character whose version 1 is locked:
  1. the episode passes G1; both stills land; A01 is approved at G2;
  2. the sheet pictures of the locked version are replaced: the old ones archived, a new sheet stored
     and the lock hash recomputed over it with the same words (what an admin's reopen-sheets, a new
     sheet and relock-sheets do; those routes are not on this commit), and resync_shot_plans is
     refused, as changed ref keys were then (the first ``parked_events`` events: a run at G2 when this
     deploys);
  3. G2 is approved, both clips are made, the final cut is approved and the run completes.
Worker identities, the host name and machine paths (also inside the JSON payloads) are replaced (scrub).
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

EPISODE = "ep-cast-sheet-refs-resync"


def _replace_sheet(character_id: str, version: int) -> dict:
    """The cast DB change of an admin's reopen-sheets, a new sheet and relock-sheets: the active sheet
    pictures archived, a complete new sheet stored, the lock hash recomputed over it with the same
    locked words (hfvg.cast_store reopen_sheets / relock_sheets on later commits)."""
    from hfvg import cast_store
    from hfvg.cast_store import inspect_image
    from tests.cast_helpers import image_bytes

    roles = cast_store.SHEET_ROLES
    with cast_store.connect() as conn, cast_store._tx(conn):
        character = cast_store._character_row(conn, character_id)
        words = cast_store._version_row(conn, character_id, version)["locked_description"]
        old = [r["image_id"] for r in conn.execute(
            "SELECT image_id FROM cast_images WHERE character_id = ? AND version = ? AND status = 'active' "
            f"AND role IN ({', '.join('?' * len(roles))})", (character_id, version, *roles))]
        conn.execute(f"UPDATE cast_images SET status = 'archived' WHERE image_id IN ({', '.join('?' * len(old))})",
                     old)
        new = []
        for i, role in enumerate(roles):
            data = image_bytes(size=(960, 640) if role == cast_store.HEAD_ROLE else (640, 960), seed=500 + i)
            image_id, created = cast_store._store_image(
                conn, character_id, version, data, inspect_image(data, min_px=256), role=role, source="generated",
                actor="capture", job_id=f"castsheet-{character_id}-v{version}-{role}-a2", placeholder=True)
            assert created
            new.append(image_id)
        row = cast_store._version_row(conn, character_id, version)
        images = conn.execute(f"SELECT * FROM cast_images WHERE image_id IN ({', '.join('?' * len(new))})",
                              new).fetchall()
        digest = cast_store.lock_hash(cast_store._lock_snapshot(character, row, images))
        conn.execute("UPDATE cast_versions SET lock_hash = ? WHERE character_id = ? AND version = ?",
                     (digest, character_id, version))
    assert cast_store.verify_lock(character_id, version) == [], "the relocked sheet must verify"
    assert cast_store.get_version(character_id, version)["locked_description"] == words
    return {"archived": old, "new": new}


async def _settled(handle, timeout: float = 60.0) -> list[dict]:
    """The episode's events once nothing runs and nothing new arrives over two polls."""
    loop = asyncio.get_running_loop()
    end, last = loop.time() + timeout, None
    while loop.time() < end:
        events = json.loads((await handle.fetch_history()).to_json())["events"]
        kinds = [e["eventType"] for e in events]
        open_tasks = kinds.count("EVENT_TYPE_WORKFLOW_TASK_SCHEDULED") - kinds.count("EVENT_TYPE_WORKFLOW_TASK_COMPLETED")
        if open_tasks == 0 and last == len(events):
            return events
        last = len(events)
        await asyncio.sleep(0.5)
    raise AssertionError("the episode never settled at G2")


async def capture(out_path: Path, base: Path) -> None:
    from temporalio.client import WorkflowUpdateFailedError
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker

    import hfvg
    from hfvg import cast_store
    from hfvg.budget import BudgetLedger
    from hfvg.credit_ledger import CreditLedger
    from hfvg.studio_db import init_studio_db
    from hfvg.workflows.episode_v2 import EpisodeWorkflowV2
    from hfvg.workflows.shot import ShotWorkflow
    from scripts.capture_open_run_history import machine_names, scrub
    from tests.cast_helpers import complete_sheet, new_character
    from tests.test_gate_correctness_round1 import TASK_QUEUE, Recorder, _activities, _until, _wait, _write_episode

    assert Path(hfvg.__file__).resolve().is_relative_to(ROOT), f"hfvg imported from {hfvg.__file__}, not {ROOT}"
    os.environ.update({"DRY_RUN": "true", "DATABASE_PATH": str(base / "studio.db"),
                       "CAST_STORAGE_DIR": str(base / "private-cast")})
    for key in ("MAX_PAID_RETRIES_PER_SHOT_PER_ROUND", "MODERATION_FALLBACK_MODELS", "HFVG_QC_JUDGES_ENABLED",
                "MODEL_PATH_STILL", "MODEL_MAX_REFS_JSON", "SHOTS_JSON_PATH", "REFS_JSON_PATH"):
        os.environ.pop(key, None)
    os.chdir(base)
    await init_studio_db(os.environ["DATABASE_PATH"])
    await BudgetLedger(os.environ["DATABASE_PATH"]).init_db()
    await CreditLedger(os.environ["DATABASE_PATH"]).init_db()

    pip = new_character(("episode", EPISODE))
    complete_sheet(pip)
    words = cast_store.approve_version(pip["character_id"], 1, "t")["locked_description"]

    rec = Recorder()
    async with await WorkflowEnvironment.start_local() as env:
        async with Worker(env.client, task_queue=TASK_QUEUE, workflows=[EpisodeWorkflowV2, ShotWorkflow],
                          activities=_activities(rec)):
            beatmap = _write_episode(base, EPISODE)
            shots_path = Path(beatmap).with_name("shots.json")
            shots = json.loads(shots_path.read_text())
            shots["shots"][0]["cast"] = [pip["slug"]]
            shots_path.write_text(json.dumps(shots))
            handle = await env.client.start_workflow(
                "EpisodeWorkflowV2", args=[EPISODE, beatmap, True, None, None, None], id=EPISODE,
                task_queue=TASK_QUEUE)
            await _wait(handle, lambda s: s["current_gate"] == "G1_SHOT_PLAN", what="G1")
            await handle.execute_update("approve_g1_shot_plan")
            await _wait(handle, lambda s: s["current_gate"] == "G2_SCENE_STILLS", what="G2")
            await _until(lambda: len(rec.still_calls) == 2, what="both stills")
            assert [c[9]["cast"][0]["clause"] for c in rec.still_calls if c[1] == "A01"] == [words], rec.still_calls
            await _settled(handle)
            await handle.execute_update("approve_shot", args=["A01"])

            sheet = _replace_sheet(pip["character_id"], 1)
            try:
                await handle.execute_update("resync_shot_plans", args=["Pip's new sheet pictures"])
                raise AssertionError("this commit refuses a resync that changes ref_keys")
            except WorkflowUpdateFailedError as e:
                refusal = str(e.cause)
            assert "A01: ref_keys changed" in refusal, refusal
            parked = await _settled(handle)
            print(f"parked at G2 after {len(parked)} events ({refusal})", flush=True)

            await handle.execute_update("approve_g2_scene_stills")
            await _wait(handle, lambda s: s["current_gate"] == "G_FINAL_CUT", what="G_FINAL_CUT")
            assert len(rec.clips_for("A01")) == 1 and len(rec.clips_for("A02")) == 1, rec.clip_calls
            await handle.signal("approve_g_final_cut")
            await asyncio.wait_for(handle.result(), timeout=60)
            history = json.loads((await handle.fetch_history()).to_json())
            assert history["events"][:len(parked)] == parked, "the parked history is not a prefix"

    commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    import temporalio
    names = machine_names(base)
    doc = {
        "workflow_id": EPISODE,
        "workflow_type": "EpisodeWorkflowV2",
        "captured_on_commit": commit,
        "temporalio": temporalio.__version__,
        "scenario": "A01 has a locked cast character; both stills land and A01 is approved at G2; the sheet "
                    "pictures of the locked version are replaced (old ones archived, new sheet, lock hash "
                    "recomputed with the same words) and resync_shot_plans is refused (ref_keys changed; the "
                    "first parked_events events); then G2 approved -> both clips -> final cut approved -> completed",
        "refusal": refusal,
        "words": words,
        "sheet": sheet,
        "parked_events": len(parked),
        "history": scrub(history, names),
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n")
    print(f"wrote {out_path} ({out_path.stat().st_size} bytes, {len(doc['history']['events'])} events)")


def main() -> None:
    out = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else \
        ROOT / "tests" / "fixtures" / "replay" / "cast_sheet_refs_resync_refused.json"
    base = Path(tempfile.mkdtemp(prefix="hfvg-replay-capture-"))
    try:
        asyncio.run(capture(out, base))
    finally:
        shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    main()
