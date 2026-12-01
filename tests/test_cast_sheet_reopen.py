"""Replacing the sheet pictures of a locked look (hfvg/cast_store.py reopen_sheets, relock_sheets,
cancel_reopen_sheets): an admin reopens the sheet with a reason, its pictures are archived and never
deleted, the look stays locked with the same words, and the archived pictures stay its identity refs and
what its lock hash covers until the new sheet is locked. While reopened only the sheet steps open (through
the same estimate, approval and balance gate); the words, uploads and archived pictures stay as they were.
The migration adds one table and changes nothing that was there."""

from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest

from hfvg import cast_plan, cast_store
from hfvg.activities import cast_sheet as sheet_activity
from hfvg.cast_sheets import plan_jobs
from tests.cast_helpers import complete_sheet, image_bytes, new_character, upload

EP = "ep41cast"
LIB = ("episode", EP)
WHY = "the locked words were revised; replace the sheet pictures on this same version"


@pytest.fixture(autouse=True)
def cast_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("CAST_STORAGE_DIR", str(tmp_path / "private-cast"))
    monkeypatch.setenv("DRY_RUN", "true")
    for var in ("CAST_UPLOAD_MAX_BYTES", "CAST_MIN_IMAGE_PX", "MODEL_PATH_STILL", "MODEL_MAX_REFS_JSON"):
        monkeypatch.delenv(var, raising=False)
    return tmp_path / "private-cast"


def _locked(name: str = "Pip", seed: int = 100, **kw) -> tuple[dict, dict, dict]:
    """(character, sheet {role: image}, locked version) of a character with an upload and a locked sheet."""
    character = new_character(LIB, name, **kw)
    upload(character, seed=seed + 50)
    sheet = complete_sheet(character, seed=seed)
    return character, sheet, cast_store.approve_version(character["character_id"], 1, "t")


def _new_sheet(character: dict, seed: int = 300, placeholder: bool = False) -> dict:
    """A new sheet as a reopened sheet's workflow leaves it (new job ids, other pictures)."""
    out = {}
    for i, role in enumerate(cast_store.SHEET_ROLES):
        size = (960, 640) if role == cast_store.HEAD_ROLE else (640, 960)
        out[role] = cast_store.add_generated_image(
            character["character_id"], 1, image_bytes(size=size, seed=seed + i), role=role,
            job_id=f"castsheet-{character['character_id']}-v1-{role}-a2", placeholder=placeholder, actor="tester")
    return out


def _status(image: dict) -> str:
    return cast_store.get_image(image["image_id"])["status"]


def _audit(character_id: str, action: str) -> list[dict]:
    return [{**r, "details": json.loads(r["details"])} for r in cast_store.list_audit(character_id=character_id)
            if r["action"] == action]


def _in_use(image: dict) -> bool:
    with cast_store.connect() as conn:
        return cast_store.file_in_use(conn, image["sha256"])


def _job_row(cid: str, view: str, attempt: int) -> dict:
    return {"job_id": f"castsheet-{cid}-v1-{view}-a{attempt}", "character_id": cid, "version": 1,
            "stage": "options" if view == cast_store.OPTION_ROLE else "turnaround", "view": view,
            "attempt": attempt, "episode_id": EP, "workflow_id": "w"}


def _keys(images: list[dict]) -> list[str]:
    return [cast_plan.image_key(i) for i in images]


# ------------------------------------------------------------------------------------- migration


async def test_the_migration_adds_only_its_table_and_changes_nothing_that_was_there(tmp_path):
    from hfvg.budget import BudgetLedger
    from hfvg.migrations import (
        CAST_SHEET_REOPEN_MIGRATION,
        apply_cast_sheet_reopen_sync,
        migrate_cast_library,
        migrate_cast_sheet_pose,
        migrate_concept_frames,
        migrate_kept_starts,
        migrate_props_library,
        migrate_universe,
        migrate_universe_board,
        migrate_universe_story,
        run_all_migrations,
    )
    from hfvg.studio_db import create_episode, init_studio_db
    db = str(tmp_path / "existing.db")
    await init_studio_db(db)
    await BudgetLedger(db).init_db()
    for migrate in (migrate_cast_library, migrate_props_library, migrate_universe, migrate_universe_board,
                    migrate_universe_story, migrate_concept_frames, migrate_kept_starts, migrate_cast_sheet_pose):
        await migrate(db)
    await create_episode(db, "ep07", user_id="u-owner")
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO cast_characters (character_id, library_kind, library_id, slug, name, role, "
                     "description, created_by, created_at, updated_at) VALUES ('ch_0123456789ab', 'episode', "
                     "'ep07', 'pip', 'Pip', '', 'a small round robot', 'u1', 'now', 'now')")
        conn.execute("INSERT INTO cast_versions (character_id, version, label, outfit, locked, lock_hash, "
                     "created_by, created_at, updated_at) VALUES ('ch_0123456789ab', 1, 'Default', '', 1, "
                     "'abc', 'u1', 'now', 'now')")
        conn.execute("INSERT INTO cast_images (image_id, character_id, version, role, sha256, ext, mime, width, "
                     "height, bytes, source, created_by, created_at) VALUES ('ci_0123456789ab', "
                     "'ch_0123456789ab', 1, 'master', 'aa', 'png', 'image/png', 640, 960, 10, 'generated', "
                     "'u1', 'now')")

    def snapshot():
        with sqlite3.connect(db) as conn:
            schema = {r[0]: r[1] for r in conn.execute("SELECT name, sql FROM sqlite_master WHERE type IN "
                                                       "('table', 'index') AND name NOT LIKE 'sqlite_%'")}
            data = {t: conn.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall()
                    for t in ("episodes", "cast_characters", "cast_versions", "cast_images", "cast_audit_log")}
        return schema, data

    schema_before, data_before = snapshot()
    await run_all_migrations(db)
    await run_all_migrations(db)
    schema_after, data_after = snapshot()
    assert {k: v for k, v in schema_after.items() if k in schema_before} == schema_before
    # the later reference sheets migration adds its own table (tests/test_reference_sheets.py)
    assert {n for n in set(schema_after) - set(schema_before) if not n.startswith("idx_")} == {
        "cast_sheet_reopens", "cast_reference_kinds"}
    assert data_after == data_before
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM schema_migrations WHERE version = ?",
                            (CAST_SHEET_REOPEN_MIGRATION,)).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM cast_sheet_reopens").fetchone()[0] == 0
        assert apply_cast_sheet_reopen_sync(conn) is False


def test_the_worker_side_gets_the_table_and_a_lock_from_before_reads_not_reopened(tmp_path, monkeypatch):
    from hfvg.migrations import apply_cast_library_sync
    db = tmp_path / "older.db"
    conn = sqlite3.connect(db, isolation_level=None)
    apply_cast_library_sync(conn)
    conn.execute("INSERT INTO cast_characters (character_id, library_kind, library_id, slug, name, role, "
                 "description, created_by, created_at, updated_at) VALUES ('ch_0123456789ab', 'episode', "
                 "'ep07', 'pip', 'Pip', '', 'a small round robot', 'u1', 'now', 'now')")
    conn.execute("INSERT INTO cast_versions (character_id, version, label, outfit, created_by, created_at, "
                 "updated_at) VALUES ('ch_0123456789ab', 1, 'Default', '', 'u1', 'now', 'now')")
    conn.close()
    monkeypatch.setenv("DATABASE_PATH", str(db))
    version = cast_store.get_version("ch_0123456789ab", 1)
    assert (version["sheet_reopen"], version["sheet_reopen_at"], version["sheet_reopen_by"],
            version["sheet_reopen_images"]) == (False, None, None, [])
    with sqlite3.connect(db) as check:
        assert "cast_sheet_reopens" in {r[0] for r in check.execute("SELECT name FROM sqlite_master")}


# ------------------------------------------------------------------------------------- reopen


def test_a_reopen_archives_the_sheet_and_keeps_the_lock_words_and_uploads(cast_dir):
    character, sheet, locked = _locked()
    cid = character["character_id"]
    identity_before = cast_store.identity_images(cast_store.get_character(cid), locked, live=True)[0]
    uploads = [i for i in locked["images"] if i["role"] == cast_store.UPLOAD_ROLE]
    reopened = cast_store.reopen_sheets(cid, 1, reason=WHY, actor="admin-1", episode_id=EP)
    assert (reopened["locked"], reopened["lock_hash"], reopened["locked_description"], reopened["outfit"]) == (
        True, locked["lock_hash"], locked["locked_description"], locked["outfit"])
    assert (reopened["sheet_reopen"], reopened["sheet_reopen_by"], reopened["sheet_stage"]) == (True, "admin-1", "none")
    assert sorted(reopened["sheet_reopen_images"]) == sorted(i["image_id"] for i in sheet.values())
    # archived, never deleted: every file is still there and still counts as in use
    for image in sheet.values():
        assert _status(image) == cast_store.ARCHIVED
        assert cast_store.image_path(image).is_file() and _in_use(image)
    assert [_status(u) for u in uploads] == ["active"] * len(uploads)
    # the archived sheet is what the lock still covers and what shots still use
    assert cast_store.verify_lock(cid, 1) == []
    identity = cast_store.identity_images(cast_store.get_character(cid), reopened, live=True)[0]
    assert [i["image_id"] for i in identity] == [i["image_id"] for i in identity_before]
    assert [i["image_id"] for i in cast_store.locked_sheet(reopened)] == [i["image_id"] for i in identity_before]
    [row] = _audit(cid, cast_store.SHEET_REOPEN_ACTION)
    assert (row["actor"], row["episode_id"]) == ("admin-1", EP)
    assert row["details"]["reason"] == WHY and row["details"]["lock_hash"] == locked["lock_hash"]
    assert row["details"]["archived"] == [
        {"image_id": i["image_id"], "role": i["role"], "sha256": i["sha256"]} for i in identity_before]
    assert row["details"]["options_discarded"] == 0


def test_a_reopen_needs_a_reason_a_lock_that_verifies_and_no_sheet_job_in_flight(cast_dir):
    character, sheet, locked = _locked()
    cid = character["character_id"]
    for reason in ("", "   ", None):
        with pytest.raises(cast_store.CastError, match="Reason is required"):
            cast_store.reopen_sheets(cid, 1, reason=reason, actor="a")
    unlocked = new_character(LIB, "Moss")
    complete_sheet(unlocked, seed=500)
    with pytest.raises(cast_store.CastConflict, match="not locked; change the sheet directly"):
        cast_store.reopen_sheets(unlocked["character_id"], 1, reason=WHY, actor="a")
    path = cast_store.image_path(sheet[cast_store.HEAD_ROLE])
    original = path.read_bytes()
    path.write_bytes(image_bytes(size=(960, 640), seed=999))
    with pytest.raises(cast_store.CastConflict, match="cannot be reopened: .*changed on disk"):
        cast_store.reopen_sheets(cid, 1, reason=WHY, actor="a")
    path.write_bytes(original)
    for status in ("queued", "running", "pending_reconcile"):
        job = _job_row(cid, cast_store.OPTION_ROLE, 9)
        cast_store.record_sheet_job(job)
        cast_store.update_sheet_job(job["job_id"], status=status)
        with pytest.raises(cast_store.CastConflict, match="being made right now"):
            cast_store.reopen_sheets(cid, 1, reason=WHY, actor="a")
        cast_store.update_sheet_job(job["job_id"], status="failed")
    after = cast_store.get_version(cid, 1)
    assert (after["sheet_reopen"], after["lock_hash"]) == (False, locked["lock_hash"])
    assert [_status(i) for i in sheet.values()] == ["active"] * 6
    assert _audit(cid, cast_store.SHEET_REOPEN_ACTION) == []
    cast_store.reopen_sheets(cid, 1, reason=WHY, actor="a")
    with pytest.raises(cast_store.CastConflict, match="already open to be replaced"):
        cast_store.reopen_sheets(cid, 1, reason=WHY, actor="a")


def test_a_reopen_does_not_need_an_earlier_revision_of_the_words():
    character, _sheet, _locked_version = _locked()
    assert cast_store.get_version(character["character_id"], 1)["lock_revisions"] == []
    assert cast_store.reopen_sheets(character["character_id"], 1, reason=WHY, actor="a")["sheet_reopen"] is True


# ------------------------------------------------------------------------------------- while reopened


def test_while_reopened_the_sheet_steps_open_and_the_rest_stays_refused(cast_dir):
    character, sheet, locked = _locked()
    cid = character["character_id"]
    up = next(i for i in locked["images"] if i["role"] == cast_store.UPLOAD_ROLE)
    with pytest.raises(cast_store.CastConflict, match="is locked; create a new version"):
        plan_jobs(cast_store.get_character(cid), 1, "options", episode_id=EP, live=False, source="text")
    cast_store.reopen_sheets(cid, 1, reason=WHY, actor="a")
    plan = plan_jobs(cast_store.get_character(cid), 1, "options", episode_id=EP, live=False, source="text")
    assert plan["mode"] == "text" and len(plan["jobs"]) == 3
    assert all(locked["locked_description"] in j["prompt"] for j in plan["jobs"])
    option = cast_store.add_generated_image(cid, 1, image_bytes(seed=700), role=cast_store.OPTION_ROLE,
                                            job_id=plan["jobs"][0]["job_id"], placeholder=True, actor="tester")
    cast_store.pick_master(cid, 1, option["image_id"], "tester")
    assert cast_store.get_version(cid, 1)["sheet_stage"] == "master_picked"
    turnaround = plan_jobs(cast_store.get_character(cid), 1, "turnaround", episode_id=EP, live=False)
    assert turnaround["jobs"][0]["ref_shas"] == [option["sha256"]]
    side = cast_store.add_generated_image(cid, 1, image_bytes(seed=701), role="turnaround_side",
                                          job_id=turnaround["jobs"][0]["job_id"], placeholder=True, actor="tester")
    cast_store.delete_image(side["image_id"], "tester")  # a new sheet picture may be removed again
    # still refused: the words, the uploads, the archived pictures and the first-time approval
    with pytest.raises(cast_store.CastConflict, match="locked"):
        cast_store.update_version(cid, 1, outfit="a new coat", actor="a")
    with pytest.raises(cast_store.CastConflict, match="locked"):
        upload(character, seed=800)
    with pytest.raises(cast_store.CastConflict, match="locked"):
        cast_store.set_primary(cid, 1, up["image_id"], "a")
    with pytest.raises(cast_store.CastConflict, match="locked"):
        cast_store.delete_image(up["image_id"], "a")
    with pytest.raises(cast_store.CastConflict, match="Archived sheet pictures are kept"):
        cast_store.delete_image(sheet[cast_store.MASTER_ROLE]["image_id"], "a")
    with pytest.raises(cast_store.CastConflict, match="archived pictures stay archived"):
        cast_store.add_generated_image(cid, 1, cast_store.image_path(sheet[cast_store.MASTER_ROLE]).read_bytes(),
                                       role=cast_store.MASTER_ROLE, job_id="castsheet-x-v1-master-a7",
                                       placeholder=False, actor="t")
    with pytest.raises(cast_store.CastConflict, match="locked"):
        cast_store.approve_version(cid, 1, "a")
    # throwing the new sheet away never touches the archived one
    cast_store.reject_sheet(cid, 1, "all", "tester")
    assert [_status(i) for i in sheet.values()] == [cast_store.ARCHIVED] * 6
    assert _status(option) == "discarded"
    version = cast_store.get_version(cid, 1)
    assert (version["locked"], version["lock_hash"], version["sheet_stage"]) == (True, locked["lock_hash"], "none")
    assert cast_store.verify_lock(cid, 1) == []


async def test_a_reopen_opens_the_sheet_steps_and_nothing_else(cast_dir):
    """What each step does on a locked look before and while its sheet pictures are reopened: planning,
    the worker's admission and storing a new sheet picture open; the words, the uploads and the
    first-time approval stay refused."""
    from temporalio.exceptions import ApplicationError
    from temporalio.testing import ActivityEnvironment

    character, _sheet, _locked_version = _locked()
    cid = character["character_id"]

    def plan() -> dict:
        return plan_jobs(cast_store.get_character(cid), 1, "options", episode_id=EP, live=False, source="text")

    async def worker() -> dict:
        job = {**plan()["jobs"][0], "approved_usd_micros": 400_000}
        cast_store.record_sheet_job({**job, "workflow_id": "w", "requested_by": "t", "estimated_usd_micros": 400_000})
        return await ActivityEnvironment().run(sheet_activity.generate_cast_sheet_image_activity, job)

    async def outcomes(seed: int) -> dict:
        steps = {
            "plan": plan,
            "worker": worker,
            "store": lambda: cast_store.add_generated_image(
                cid, 1, image_bytes(seed=seed), role=cast_store.OPTION_ROLE,
                job_id=f"castsheet-{cid}-v1-master_option-a{seed}", placeholder=True, actor="t"),
            "words": lambda: cast_store.update_version(cid, 1, outfit="a new coat", actor="t"),
            "upload": lambda: upload(character, seed=seed + 1),
            "approve": lambda: cast_store.approve_version(cid, 1, "t"),
        }
        out = {}
        for name, step in steps.items():
            try:
                result = step()
                if asyncio.iscoroutine(result):
                    await result
                out[name] = "done"
            except (cast_store.CastError, ApplicationError):
                out[name] = "refused"
        return out

    refused = dict.fromkeys(("plan", "worker", "store", "words", "upload", "approve"), "refused")
    assert await outcomes(710) == refused
    cast_store.reopen_sheets(cid, 1, reason=WHY, actor="a")
    assert await outcomes(720) == {**refused, "plan": "done", "worker": "done", "store": "done"}


def test_options_left_from_the_first_sheet_are_discarded_by_the_reopen():
    character = new_character(LIB, "Pip")
    cid = character["character_id"]
    leftover = cast_store.add_generated_image(cid, 1, image_bytes(seed=40), role=cast_store.OPTION_ROLE,
                                              job_id=f"castsheet-{cid}-v1-master_option-a1", placeholder=False,
                                              actor="t")
    complete_sheet(character)
    cast_store.approve_version(cid, 1, "t")
    assert _status(leftover) == "active"
    cast_store.reopen_sheets(cid, 1, reason=WHY, actor="a")
    assert _status(leftover) == "discarded"
    assert _audit(cid, cast_store.SHEET_REOPEN_ACTION)[0]["details"]["options_discarded"] == 1


def test_a_picture_planned_before_the_reopen_is_not_added_to_the_new_sheet():
    character, _sheet, _locked_version = _locked()
    cid = character["character_id"]
    job = _job_row(cid, "turnaround_side", 5)
    cast_store.record_sheet_job(job)
    cast_store.update_sheet_job(job["job_id"], status="failed")
    with cast_store.connect() as conn:
        conn.execute("UPDATE cast_sheet_jobs SET created_at = '2000-01-01T00:00:00+00:00' WHERE job_id = ?",
                     (job["job_id"],))
    cast_store.reopen_sheets(cid, 1, reason=WHY, actor="a")
    with pytest.raises(cast_store.CastConflict, match="planned before the sheet pictures were reopened"):
        cast_store.add_generated_image(cid, 1, image_bytes(seed=901), role="turnaround_side", job_id=job["job_id"],
                                       placeholder=False, actor="reconciler")


def test_shots_plan_with_the_archived_sheet_until_the_new_one_is_locked():
    from hfvg.paths import episode_dir
    character, _sheet, _locked_version = _locked()
    cid = character["character_id"]
    folder = episode_dir(EP)
    folder.mkdir(parents=True, exist_ok=True)

    def planned() -> list[str]:
        plans = {"A01": {"shot_id": "A01", "cast": [{"character": character["slug"], "version": 1}],
                         "ref_keys": [], "refs": [], "missing_refs": [], "shot_meta": {}}}
        report = cast_plan.plan_cast(EP, plans, live=True)
        assert report["errors"] == []
        return [k for k in plans["A01"]["ref_keys"] if k.startswith("cast:")]

    old = planned()
    assert set(_keys(cast_store.locked_sheet(cast_store.get_version(cid, 1)))) & set(old)
    cast_store.reopen_sheets(cid, 1, reason=WHY, actor="a")
    assert planned() == old
    new = _new_sheet(character)
    assert planned() == old
    cast_store.relock_sheets(cid, 1, reason="new sheet approved", actor="a")
    relocked = cast_store.get_version(cid, 1)
    assert {i["image_id"] for i in cast_store.locked_sheet(relocked)} == {i["image_id"] for i in new.values()}
    now = planned()
    assert now and set(now).isdisjoint(old)
    assert set(_keys(cast_store.locked_sheet(relocked))) & set(now)


def test_a_new_outfit_derives_from_the_locked_master_while_its_sheet_is_reopened():
    character, sheet, _locked_version = _locked()
    cid = character["character_id"]
    cast_store.reopen_sheets(cid, 1, reason=WHY, actor="a")
    two = cast_store.create_version(cid, label="Coat", outfit="a long green coat", derive_from_version=1, actor="a")
    plan = plan_jobs(cast_store.get_character(cid), two["version"], "options", episode_id=EP, live=False)
    assert plan["mode"] == "outfit"
    assert plan["jobs"][0]["ref_shas"] == [sheet[cast_store.MASTER_ROLE]["sha256"]]


def test_a_forced_delete_keeps_the_archived_files(cast_dir):
    character, sheet, _locked_version = _locked()
    cid = character["character_id"]
    cast_store.reopen_sheets(cid, 1, reason=WHY, actor="a")
    cast_store.delete_character(cid, "admin-1", force=True, reason="removed from the show")
    assert all(cast_store.image_path(i).is_file() for i in sheet.values())
    [row] = _audit(cid, "character_delete_forced")
    assert sorted(row["details"]["archived_files_kept"]) == sorted(i["image_id"] for i in sheet.values())
    with cast_store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM cast_sheet_reopens WHERE character_id = ?", (cid,)).fetchone()[0] == 0


# ------------------------------------------------------------------------------------- relock


def test_a_relock_hashes_the_new_sheet_with_the_same_words(cast_dir):
    character, sheet, locked = _locked()
    cid = character["character_id"]
    cast_store.reopen_sheets(cid, 1, reason=WHY, actor="admin-1")
    new = _new_sheet(character)
    relocked = cast_store.relock_sheets(cid, 1, reason="new sheet approved by the director", actor="admin-2",
                                        episode_id=EP)
    assert (relocked["locked"], relocked["sheet_reopen"], relocked["sheet_stage"]) == (True, False, "turnaround_ready")
    assert (relocked["locked_description"], relocked["outfit"]) == (locked["locked_description"], locked["outfit"])
    assert relocked["lock_hash"] != locked["lock_hash"] and len(relocked["lock_hash"]) == 64
    assert cast_store.verify_lock(cid, 1) == []
    assert [_status(i) for i in sheet.values()] == [cast_store.ARCHIVED] * 6
    assert all(cast_store.image_path(i).is_file() for i in sheet.values())
    identity = cast_store.identity_images(cast_store.get_character(cid), relocked, live=True)[0]
    assert {i["image_id"] for i in identity} == {i["image_id"] for i in new.values()}
    [row] = _audit(cid, cast_store.SHEET_RELOCK_ACTION)
    assert (row["actor"], row["episode_id"], row["details"]["reason"]) == ("admin-2", EP,
                                                                         "new sheet approved by the director")
    assert row["details"]["before"]["lock_hash"] == locked["lock_hash"]
    assert row["details"]["after"]["lock_hash"] == relocked["lock_hash"]
    assert {i["image_id"] for i in row["details"]["before"]["images"]} == {i["image_id"] for i in sheet.values()}
    assert {i["image_id"] for i in row["details"]["after"]["images"]} == {i["image_id"] for i in new.values()}
    # locked again: no more sheet steps, and nothing to relock
    with pytest.raises(cast_store.CastConflict, match="is locked; create a new version"):
        plan_jobs(cast_store.get_character(cid), 1, "options", episode_id=EP, live=False, source="text")
    with pytest.raises(cast_store.CastConflict, match="locked"):
        cast_store.delete_image(new[cast_store.MASTER_ROLE]["image_id"], "a")
    with pytest.raises(cast_store.CastConflict, match="not open to be replaced"):
        cast_store.relock_sheets(cid, 1, reason="again", actor="a")
    # the lock can be reopened again later; the pictures archived the first time stay archived
    cast_store.reopen_sheets(cid, 1, reason="once more", actor="a")
    assert [_status(i) for i in new.values()] == [cast_store.ARCHIVED] * 6
    assert cast_store.verify_lock(cid, 1) == []


def test_a_relock_needs_a_complete_real_sheet_a_reason_and_no_job_in_flight(cast_dir):
    character, sheet, locked = _locked()
    cid = character["character_id"]
    with pytest.raises(cast_store.CastConflict, match="not open to be replaced"):
        cast_store.relock_sheets(cid, 1, reason="r", actor="a")
    cast_store.reopen_sheets(cid, 1, reason=WHY, actor="a")
    with pytest.raises(cast_store.CastConflict, match="not complete yet: master"):
        cast_store.relock_sheets(cid, 1, reason="r", actor="a")
    new = _new_sheet(character, placeholder=True)
    with pytest.raises(cast_store.CastError, match="Reason is required"):
        cast_store.relock_sheets(cid, 1, reason=" ", actor="a")
    with pytest.raises(cast_store.CastConflict, match="dry-run placeholder"):
        cast_store.relock_sheets(cid, 1, reason="r", actor="a")
    job = _job_row(cid, "turnaround_side", 9)
    cast_store.record_sheet_job(job)
    with pytest.raises(cast_store.CastConflict, match="still being made"):
        cast_store.relock_sheets(cid, 1, reason="r", actor="a", allow_placeholder=True)
    cast_store.update_sheet_job(job["job_id"], status="failed")
    # the archived sheet must still match the lock
    path = cast_store.image_path(sheet[cast_store.MASTER_ROLE])
    original = path.read_bytes()
    path.write_bytes(image_bytes(seed=999))
    with pytest.raises(cast_store.CastConflict, match="archived sheet no longer matches its lock"):
        cast_store.relock_sheets(cid, 1, reason="r", actor="a", allow_placeholder=True)
    assert any("changed on disk" in p for p in cast_store.verify_lock(cid, 1))
    path.write_bytes(original)
    version = cast_store.get_version(cid, 1)
    assert (version["sheet_reopen"], version["lock_hash"]) == (True, locked["lock_hash"])
    relocked = cast_store.relock_sheets(cid, 1, reason="dry run sheet", actor="a", allow_placeholder=True)
    assert relocked["sheet_reopen"] is False and cast_store.verify_lock(cid, 1) == []
    assert {i["image_id"] for i in cast_store.locked_sheet(relocked)} == {i["image_id"] for i in new.values()}


def test_a_tampered_archived_row_breaks_the_lock_while_reopened():
    character, sheet, _locked_version = _locked()
    cid = character["character_id"]
    cast_store.reopen_sheets(cid, 1, reason=WHY, actor="a")
    with cast_store.connect() as conn:
        conn.execute("UPDATE cast_versions SET outfit = 'swapped' WHERE character_id = ?", (cid,))
    assert any("lock hash" in p for p in cast_store.verify_lock(cid, 1))
    with cast_store.connect() as conn:
        conn.execute("UPDATE cast_versions SET outfit = '' WHERE character_id = ?", (cid,))
        conn.execute("UPDATE cast_images SET status = 'active' WHERE image_id = ?",
                     (sheet[cast_store.HEAD_ROLE]["image_id"],))
    assert any("lock hash" in p for p in cast_store.verify_lock(cid, 1))


# ------------------------------------------------------------------------------------- cancel


def test_a_cancel_puts_the_archived_pictures_back_while_nothing_new_was_made():
    character, sheet, locked = _locked()
    cid = character["character_id"]
    with pytest.raises(cast_store.CastConflict, match="not open to be replaced"):
        cast_store.cancel_reopen_sheets(cid, 1, reason="r", actor="a")
    cast_store.reopen_sheets(cid, 1, reason=WHY, actor="a")
    option = cast_store.add_generated_image(cid, 1, image_bytes(seed=600), role=cast_store.OPTION_ROLE,
                                            job_id=f"castsheet-{cid}-v1-master_option-a2", placeholder=False,
                                            actor="t")
    with pytest.raises(cast_store.CastConflict, match="New sheet pictures were made"):
        cast_store.cancel_reopen_sheets(cid, 1, reason="r", actor="a")
    cast_store.reject_sheet(cid, 1, "options", "t")
    with pytest.raises(cast_store.CastError, match="Reason is required"):
        cast_store.cancel_reopen_sheets(cid, 1, reason="", actor="a")
    restored = cast_store.cancel_reopen_sheets(cid, 1, reason="keep the first sheet", actor="admin-1")
    assert (restored["locked"], restored["sheet_reopen"], restored["lock_hash"], restored["sheet_stage"]) == (
        True, False, locked["lock_hash"], "turnaround_ready")
    assert [_status(i) for i in sheet.values()] == ["active"] * 6 and _status(option) == "discarded"
    assert cast_store.verify_lock(cid, 1) == []
    [row] = _audit(cid, cast_store.SHEET_REOPEN_CANCEL_ACTION)
    assert row["details"]["reason"] == "keep the first sheet" and len(row["details"]["restored"]) == 6


# ------------------------------------------------------------------------------------- the paid path


async def test_a_reopened_look_is_generated_through_the_same_guarded_path(tmp_path, monkeypatch):
    """The balance gate and the approved price refuse a reopened look's picture like any other (nothing
    is submitted); within them it is reserved, submitted once, committed and stored on the locked look."""
    import os

    import httpx
    import respx
    from temporalio.exceptions import ApplicationError
    from temporalio.testing import ActivityEnvironment

    from hfvg.providers import higgsfield_still
    from hfvg.providers.base import ProviderJobStatus
    from tests.ledger_helpers import set_balance
    from tests.test_cast_sheet_activity import EP as SHEET_EP, OUTPUT, FakeProvider, _credit_txns, _live_db

    FakeProvider.instances = []
    FakeProvider.estimate = (390_000, 6.5)
    FakeProvider.statuses = [ProviderJobStatus.COMPLETED]
    monkeypatch.setattr(higgsfield_still, "HiggsfieldStillProvider", FakeProvider)
    monkeypatch.setattr(sheet_activity, "POLL_INTERVAL_S", 0)
    db_path = await _live_db(tmp_path, monkeypatch, balance="0.10")
    character, _sheet, _locked_version = _locked()
    cid = character["character_id"]
    cast_store.reopen_sheets(cid, 1, reason=WHY, actor="a")

    def job_for(approved: int) -> dict:
        plan = plan_jobs(cast_store.get_character(cid), 1, "options", episode_id=SHEET_EP, live=True,
                         source="upload", count=1)
        job = {**plan["jobs"][0], "approved_usd_micros": approved}
        cast_store.record_sheet_job({**job, "workflow_id": "cast-sheet-test", "requested_by": "t",
                                     "estimated_usd_micros": approved})
        return job

    def submits() -> list:
        return [c for p in FakeProvider.instances for c in p.calls if c[0] == "submit"]

    async def run(job: dict) -> dict:
        return await ActivityEnvironment().run(sheet_activity.generate_cast_sheet_image_activity, job)

    with respx.mock(assert_all_called=False) as router:
        router.get("https://api.higgsfield.ai/models/usage").mock(return_value=httpx.Response(200, json={"usage": []}))
        router.get(OUTPUT).mock(return_value=httpx.Response(200, content=image_bytes(size=(768, 1152), seed=77)))
        low = job_for(400_000)
        with pytest.raises(ApplicationError, match="[Bb]alance"):
            await run(low)
        assert submits() == [] and await _credit_txns(db_path, low["job_id"]) == []
        await set_balance(os.environ["DATABASE_PATH"], usd="100.00", episode_id=SHEET_EP)
        over = job_for(100_000)
        with pytest.raises(ApplicationError, match="approved"):
            await run(over)
        assert submits() == []
        ok = job_for(400_000)
        result = await run(ok)
    assert result["status"] == "completed" and result["usd_micros"] == 390_000
    assert await _credit_txns(db_path, ok["job_id"]) == ["reserve", "commit"]
    image = cast_store.get_image(result["image_id"])
    assert (image["role"], image["status"], image["placeholder"]) == (cast_store.OPTION_ROLE, "active", False)
    assert len(submits()) == 1


async def test_a_locked_look_that_is_not_reopened_is_still_refused_by_the_worker(monkeypatch):
    from temporalio.exceptions import ApplicationError
    from temporalio.testing import ActivityEnvironment
    character = new_character(LIB, "Pip")
    cid = character["character_id"]
    plan = plan_jobs(cast_store.get_character(cid), 1, "options", episode_id=EP, live=False, source="text")
    job = {**plan["jobs"][0], "approved_usd_micros": 400_000}
    cast_store.record_sheet_job({**job, "workflow_id": "w", "requested_by": "t", "estimated_usd_micros": 400_000})
    complete_sheet(cast_store.get_character(cid))
    cast_store.approve_version(cid, 1, "t")
    with pytest.raises(ApplicationError, match="locked"):
        await ActivityEnvironment().run(sheet_activity.generate_cast_sheet_image_activity, job)
    # reopened, the same kind of job (planned after the reopen) is made
    cast_store.reopen_sheets(cid, 1, reason=WHY, actor="a")
    plan = plan_jobs(cast_store.get_character(cid), 1, "options", episode_id=EP, live=False, source="text")
    job = {**plan["jobs"][0], "approved_usd_micros": 400_000}
    cast_store.record_sheet_job({**job, "workflow_id": "w", "requested_by": "t", "estimated_usd_micros": 400_000})
    result = await ActivityEnvironment().run(sheet_activity.generate_cast_sheet_image_activity, job)
    assert result["status"] == "completed" and result["placeholder"] is True
