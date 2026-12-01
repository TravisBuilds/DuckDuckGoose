"""New sheet pictures of a locked look (an admin's reopen-sheets, a new sheet, relock-sheets) put in force
at G2 by resync_shot_plans behind g2-resync-cast-sheet-refs-v1: only the cast-library ref keys of the
shots change (``cast:img:`` / ``cast:comp:``; the refs.json refs, characters, versions, names, model,
duration and trim stay as approved at G1), later stills send the new pictures, and stills already
flagged for a person stay flagged. Dry run, no spend."""

from __future__ import annotations

import pytest
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer

from hfvg import cast_store
from hfvg.plan_resync import plan_resync, sheet_ref_change
from hfvg.temporal_converter import temporal_data_converter
from hfvg.worker import PRODUCTION_WORKFLOWS
from hfvg.workflows.episode_v2 import CAST_REVISION_RESYNC_PATCH, SHEET_REF_RESYNC_PATCH
from tests.cast_helpers import complete_sheet, image_bytes, new_character
from tests.lint_helpers import lint_ok
from tests.test_cast_lock_revision_resync import _Client, _ResyncHandle
from tests.test_moderation_recovery import Harness, _wait, dry_env  # noqa: F401
from tests.test_picture_assembly_round3 import MOVING, TASK_QUEUE, ClipFactory, _write_episode, no_counter  # noqa: F401
from tests.test_plan_resync import _shot, _still_landed, _rewrite
from tests.test_qc_judges_workflow import _patch_markers
from tests.test_recompose_and_edit import _worker
from tests.test_retry_prompt_preflight import SECRET, client  # noqa: F401  (fixture)

WHY = "its still was made before a cast lock it shows was revised"
PIP = {"character": "pip", "version": 1, "name": "Pip", "clause": "Pip: a small round robot.", "locked": True}
OLD_IMG = ["cast:img:" + "a" * 64 + ".png", "cast:img:" + "b" * 64 + ".png", "cast:comp:" + "c" * 64]
NEW_IMG = ["cast:img:" + "d" * 64 + ".png", "cast:img:" + "e" * 64 + ".png", "cast:comp:" + "f" * 64]


@pytest.fixture(autouse=True)
def cast_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("CAST_STORAGE_DIR", str(tmp_path / "private-cast"))
    for var in ("MODEL_PATH_STILL", "MODEL_MAX_REFS_JSON", "SHOTS_JSON_PATH", "REFS_JSON_PATH"):
        monkeypatch.delenv(var, raising=False)


def _cast_shot(cast_keys: list[str], *, own: tuple[str, ...] = ("R1",), meta: dict | None = None, **kw) -> dict:
    """A shot with refs.json keys ``own`` (resolved first) and the cast-library keys after them."""
    return _shot(ref_keys=[*own, *cast_keys], refs=[f"/refs/{k}.png" for k in own] + [f"/cast/{k[-8:]}.png"
                                                                                     for k in cast_keys],
                 missing_refs=[], shot_meta=meta or {"count": 1, "cast": [dict(PIP)]}, **kw)


# ---------- unit ----------

def test_new_sheet_pictures_are_taken_only_when_asked_for():
    old, new = _cast_shot(OLD_IMG), _cast_shot(NEW_IMG)
    refused = plan_resync([old], [new])
    assert refused["problems"] == ["A01: ref_keys changed (structural; needs a new G1 plan)"]
    assert "sheet_ref_revisions" not in refused
    assert plan_resync([old], [new], cast_revisions=True)["problems"] == refused["problems"]
    r = plan_resync([old], [new], sheet_ref_revisions=True)
    assert r["problems"] == []
    assert r["changes"] == {"A01": {"ref_keys": new["ref_keys"], "refs": new["refs"], "missing_refs": []}}
    assert r["sheet_ref_revisions"] == {"A01": {"removed": OLD_IMG, "added": NEW_IMG}}
    assert plan_resync([old], [old], sheet_ref_revisions=True) == {"changes": {}, "problems": [],
                                                                  "sheet_ref_revisions": {}}


def test_a_shot_that_keeps_some_pictures_lists_only_what_moved():
    old, new = _cast_shot(OLD_IMG), _cast_shot([OLD_IMG[0], *NEW_IMG[1:]])
    r = plan_resync([old], [new], sheet_ref_revisions=True)
    assert r["problems"] == [] and r["sheet_ref_revisions"]["A01"] == {"removed": OLD_IMG[1:], "added": NEW_IMG[1:]}
    # a shot with no refs.json refs and a shot with fewer cast pictures than before
    r = plan_resync([_cast_shot(OLD_IMG, own=())], [_cast_shot(NEW_IMG[:1], own=())], sheet_ref_revisions=True)
    assert r["problems"] == [] and r["sheet_ref_revisions"]["A01"] == {"removed": OLD_IMG, "added": NEW_IMG[:1]}


def test_a_version_number_change_is_still_refused():
    """Another version of the character brings other pictures too: still a new G1 plan."""
    old = _cast_shot(OLD_IMG)
    new = _cast_shot(NEW_IMG, meta={"count": 1, "cast": [{**PIP, "version": 2}]})
    for flags in ({"sheet_ref_revisions": True}, {"sheet_ref_revisions": True, "cast_revisions": True}):
        r = plan_resync([old], [new], **flags)
        assert r["problems"] == ["A01: shot_meta changed (structural; needs a new G1 plan)"], (flags, r)
        assert r["changes"] == {} or "shot_meta" not in r["changes"].get("A01", {})


@pytest.mark.parametrize("new", [
    _cast_shot(NEW_IMG, own=("R2",)),  # a package ref
    _cast_shot(NEW_IMG, own=("R1", "R2")),  # a package ref added
    _cast_shot(NEW_IMG, own=()),  # a package ref removed
    _cast_shot(NEW_IMG, params={"model": "seedance", "duration": 6, "end_frame": False}),
    _cast_shot(NEW_IMG, params={"model": "kling", "duration": 8, "end_frame": False}),
    _cast_shot(NEW_IMG, trim={"in": 1}),
    _cast_shot(NEW_IMG, meta={"count": 2, "cast": [dict(PIP)]}),
    _cast_shot(NEW_IMG, meta={"count": 1, "cast": [{**PIP, "name": "Pippa"}]}),
    _cast_shot(NEW_IMG, meta={"count": 1, "cast": [{**PIP, "character": "moss"}]}),
    _cast_shot(["cast:img:" + "d" * 64 + ".png", "cast:other:x"]),  # a cast key of another kind
])
def test_anything_else_beside_the_cast_pictures_is_still_refused(new):
    r = plan_resync([_cast_shot(OLD_IMG)], [new], sheet_ref_revisions=True)
    assert r["problems"], r
    assert "ref_keys" not in r["changes"].get("A01", {}) or r["problems"]


def test_a_package_ref_that_resolves_elsewhere_is_refused():
    old, new = _cast_shot(OLD_IMG), _cast_shot(NEW_IMG)
    new["refs"][0] = "/refs/another-file.png"
    assert sheet_ref_change(old, new) is None
    assert plan_resync([old], [new], sheet_ref_revisions=True)["problems"]
    gone = _cast_shot(NEW_IMG)
    gone["missing_refs"], gone["refs"] = ["R1"], gone["refs"][1:]
    assert sheet_ref_change(old, gone) is None


def test_new_cast_pictures_that_are_not_on_disk_yet_refuse_the_resync():
    new = _cast_shot(NEW_IMG)
    new["missing_refs"], new["refs"] = [NEW_IMG[2]], new["refs"][:-1]
    r = plan_resync([_cast_shot(OLD_IMG)], [new], sheet_ref_revisions=True)
    assert r["problems"] == [f"A01: the new cast refs are not on disk yet ({NEW_IMG[2]}); resync again"]


def test_with_revised_words_the_pictures_are_taken_together_only_when_both_are_asked_for():
    """The way a resync after a revised lock and a new sheet goes when both land before it."""
    old = _cast_shot(OLD_IMG)
    reworded = {"count": 1, "cast": [{**PIP, "clause": "Pip: a tall square robot."}]}
    new = _cast_shot(NEW_IMG, meta=reworded)
    assert plan_resync([old], [new], sheet_ref_revisions=True)["problems"] == [
        "A01: shot_meta changed (structural; needs a new G1 plan)"]
    assert plan_resync([old], [new], cast_revisions=True)["problems"] == [
        "A01: ref_keys changed (structural; needs a new G1 plan)"]
    r = plan_resync([old], [new], cast_revisions=True, sheet_ref_revisions=True)
    assert r["problems"] == []
    assert set(r["changes"]["A01"]) == {"shot_meta", "ref_keys", "refs", "missing_refs"}
    assert r["cast_revisions"]["A01"][0]["after"] == "Pip: a tall square robot."
    assert r["sheet_ref_revisions"]["A01"] == {"removed": OLD_IMG, "added": NEW_IMG}
    with_text = plan_resync([old], [{**new, "prompt": "p2"}], cast_revisions=True, sheet_ref_revisions=True)
    assert with_text["problems"] == [] and with_text["changes"]["A01"]["prompt"] == "p2"


# ---------- API ----------

def test_the_resync_route_builds_the_composites_first_and_says_how_many_shots_take_new_pictures(
        client, monkeypatch):  # noqa: F811
    from hfvg import shot_data
    api_main, c = client
    built: list[tuple] = []

    def build(episode_id, require):
        built.append((episode_id, require))
        if len(built) > 1:
            raise RuntimeError("cast library unavailable")
        return {}

    monkeypatch.setattr(shot_data, "load_shot_plans", build)
    h = _ResyncHandle({"success": True, "action": "resync_shot_plans", "reason": "new sheet",
                       "changed": {"A01": ["missing_refs", "ref_keys", "refs"], "A02": ["missing_refs", "ref_keys", "refs"]},
                       "signalled": [], "sheet_ref_revisions": {"A01": {"removed": OLD_IMG, "added": NEW_IMG},
                                                                "A02": {"removed": OLD_IMG, "added": NEW_IMG}}})
    monkeypatch.setattr(api_main, "temporal_client", _Client(h))
    r = c.post("/api/episodes/ep90/resync-plans", json={"reason": "new sheet"})
    assert r.status_code == 200, r.text
    assert r.json()["message"] == ("2 shot plan(s) re-synced (G2 itself is NOT approved); 2 shot(s) now use "
                                   "the new sheet pictures for their next still")
    assert built == [("ep90", False)] and h.updates == [("resync_shot_plans", ["new sheet"])]
    # building ahead is best effort: the resync still goes to the workflow
    r = c.post("/api/episodes/ep90/resync-plans", json={"reason": "again"})
    assert r.status_code == 200 and len(built) == 2 and h.updates[-1] == ("resync_shot_plans", ["again"])


# ---------- integration (dry) ----------

def _replace_sheet(character_id: str, episode_id: str, seed: int) -> None:
    cast_store.reopen_sheets(character_id, 1, reason="replace the sheet pictures", actor="admin-1",
                             episode_id=episode_id)
    for i, role in enumerate(cast_store.SHEET_ROLES):
        size = (960, 640) if role == cast_store.HEAD_ROLE else (640, 960)
        cast_store.add_generated_image(character_id, 1, image_bytes(size=size, seed=seed + i), role=role,
                                       job_id=f"castsheet-{character_id}-v1-{role}-a{seed}", placeholder=True,
                                       actor="tester")
    cast_store.relock_sheets(character_id, 1, reason="new sheet approved", actor="admin-1",
                             allow_placeholder=True, episode_id=episode_id)


def _sheet_files(character_id: str) -> set[str]:
    return {str(cast_store.image_path(i)) for i in cast_store.locked_sheet(cast_store.get_version(character_id, 1))}


async def _start_at_g2(env, h, tmp_path, ep: str) -> tuple[dict, object]:
    pip = new_character(("episode", ep))
    complete_sheet(pip)
    cast_store.approve_version(pip["character_id"], 1, "t")
    beatmap = _write_episode(tmp_path, ep, lint_ok("Pip waits in the snow"))
    _rewrite(beatmap, cast=[pip["slug"]])
    handle = await env.client.start_workflow(
        "EpisodeWorkflowV2", args=[ep, beatmap, True, None, None, None], id=ep, task_queue=TASK_QUEUE)
    await _wait(handle, lambda s: s["current_gate"] == "G1_SHOT_PLAN", what="G1")
    await handle.execute_update("approve_g1_shot_plan")
    await _wait(handle, lambda s: s["current_gate"] == "G2_SCENE_STILLS", what="G2")
    await _still_landed(env, f"{ep}-shot-A01")
    return pip, handle


async def _retry_still(env, h, handle, ep: str) -> tuple:
    n = len(h.still_calls)
    rr = await handle.execute_update("retry_shot", args=["A01", None])
    assert rr["status"] == "queued", rr
    await _wait(handle, lambda s: not s["pending_retries"], what="retry landed")
    await _still_landed(env, f"{ep}-shot-A01-retry1")
    (call,) = [c for c in h.still_calls[n:] if c[1] == "A01"]
    return call


async def _replays(handle) -> list[str]:
    history = await handle.fetch_history()
    replay = await Replayer(workflows=PRODUCTION_WORKFLOWS,
                            data_converter=temporal_data_converter).replay_workflow(history)
    assert replay.replay_failure is None
    return _patch_markers(history)


@pytest.mark.asyncio
@pytest.mark.timeout(400)
async def test_new_sheet_pictures_resynced_at_g2_drive_later_stills_and_keep_the_flags(
        dry_env, tmp_path, no_counter):  # noqa: F811
    """The live order: the words were revised and resynced first (the old still is flagged), then the
    sheet pictures are replaced and resynced: the flag stays, the next still sends the new pictures."""
    h = Harness({})
    clips = ClipFactory(tmp_path, [MOVING])
    async with await WorkflowEnvironment.start_local() as env:
        async with _worker(env, h, clips):
            ep = "ep88"
            pip, handle = await _start_at_g2(env, h, tmp_path, ep)
            cid = pip["character_id"]
            first = h.still_calls[0]
            first_sheet = _sheet_files(cid)
            assert first[1] == "A01" and first_sheet & set(first[4]), first[4]

            new_words = cast_store.revise_locked_version(
                cid, 1, description="a tall square robot", reason="new look", actor="admin-1",
                episode_id=ep)["locked_description"]
            r1 = await handle.execute_update("resync_shot_plans", args=["Pip's new words"])
            assert r1["changed"] == {"A01": ["shot_meta"]} and r1["old_lock_stills"] == {"A01": [f"{ep}-shot-A01"]}
            assert "sheet_ref_revisions" not in r1

            # reopened: the run keeps the archived pictures, so there is nothing to resync yet
            cast_store.reopen_sheets(cid, 1, reason="replace the sheet pictures", actor="admin-1", episode_id=ep)
            r2 = await handle.execute_update("resync_shot_plans", args=["nothing new yet"])
            assert r2["changed"] == {} and "sheet_ref_revisions" not in r2, r2
            for i, role in enumerate(cast_store.SHEET_ROLES):
                size = (960, 640) if role == cast_store.HEAD_ROLE else (640, 960)
                cast_store.add_generated_image(cid, 1, image_bytes(size=size, seed=600 + i), role=role,
                                               job_id=f"castsheet-{cid}-v1-{role}-a2", placeholder=True, actor="t")
            cast_store.relock_sheets(cid, 1, reason="new sheet approved", actor="admin-1", allow_placeholder=True,
                                     episode_id=ep)
            new_sheet = _sheet_files(cid)
            assert new_sheet.isdisjoint(first_sheet)

            r3 = await handle.execute_update("resync_shot_plans", args=["Pip's new sheet pictures"])
            assert r3["changed"] == {"A01": ["missing_refs", "ref_keys", "refs"]} and r3["signalled"] == [], r3
            moved = r3["sheet_ref_revisions"]["A01"]
            assert moved["removed"] and moved["added"] and set(moved["removed"]).isdisjoint(moved["added"])
            assert "cast_revisions" not in r3 and "old_lock_stills" not in r3
            st = await handle.query("get_state")
            assert st["resync_log"][-1]["sheet_ref_revisions"] == r3["sheet_ref_revisions"]
            # the still flagged by the word revision still waits for a person
            assert st["stills_needing_decision"] == {"A01": WHY}
            assert st["still_flags"]["A01"]["old_lock"]["decided"] is False

            # made again: the new pictures and the revised words go to the submit
            call = await _retry_still(env, h, handle, ep)
            assert new_sheet & set(call[4]) and first_sheet.isdisjoint(call[4]), call[4]
            assert call[9]["cast"][0]["clause"] == new_words

            markers = await _replays(handle)
            assert len([p for p in markers if p.startswith(f"{SHEET_REF_RESYNC_PATCH}:")]) == 1, markers
            assert len([p for p in markers if p.startswith(f"{CAST_REVISION_RESYNC_PATCH}:")]) == 1, markers
            await handle.terminate("test done")


@pytest.mark.asyncio
@pytest.mark.timeout(400)
async def test_words_and_pictures_replaced_before_one_resync_are_taken_together(
        dry_env, tmp_path, no_counter):  # noqa: F811
    h = Harness({})
    clips = ClipFactory(tmp_path, [MOVING])
    async with await WorkflowEnvironment.start_local() as env:
        async with _worker(env, h, clips):
            ep = "ep89"
            pip, handle = await _start_at_g2(env, h, tmp_path, ep)
            cid = pip["character_id"]
            first_sheet = _sheet_files(cid)
            new_words = cast_store.revise_locked_version(
                cid, 1, description="a tall square robot", reason="new look", actor="admin-1",
                episode_id=ep)["locked_description"]
            _replace_sheet(cid, ep, seed=700)
            r = await handle.execute_update("resync_shot_plans", args=["Pip's new look and sheet"])
            assert r["changed"] == {"A01": ["missing_refs", "ref_keys", "refs", "shot_meta"]}, r
            assert r["cast_revisions"]["A01"][0]["after"] == new_words
            assert r["old_lock_stills"] == {"A01": [f"{ep}-shot-A01"]}
            assert set(r["sheet_ref_revisions"]) == {"A01"}
            call = await _retry_still(env, h, handle, ep)
            assert _sheet_files(cid) & set(call[4]) and first_sheet.isdisjoint(call[4])
            assert call[9]["cast"][0]["clause"] == new_words
            markers = await _replays(handle)
            assert len([p for p in markers if p.startswith(f"{SHEET_REF_RESYNC_PATCH}:")]) == 1, markers
            assert len([p for p in markers if p.startswith(f"{CAST_REVISION_RESYNC_PATCH}:")]) == 1, markers
            await handle.terminate("test done")


@pytest.mark.asyncio
@pytest.mark.timeout(300)
async def test_until_a_resync_the_run_keeps_the_sheet_pictures_it_planned_with(
        dry_env, tmp_path, no_counter):  # noqa: F811
    h = Harness({})
    clips = ClipFactory(tmp_path, [MOVING])
    async with await WorkflowEnvironment.start_local() as env:
        async with _worker(env, h, clips):
            ep = "ep91"
            pip, handle = await _start_at_g2(env, h, tmp_path, ep)
            cid = pip["character_id"]
            first_sheet = _sheet_files(cid)
            _replace_sheet(cid, ep, seed=800)
            call = await _retry_still(env, h, handle, ep)
            assert first_sheet & set(call[4]) and _sheet_files(cid).isdisjoint(call[4]), call[4]
            st = await handle.query("get_state")
            assert st["resync_log"] == []
            await handle.terminate("test done")
