"""Places and outfits of the cast library (docs/CAST.md, "Places and outfits"): one reference-asset model
in the cast tables (hfvg.cast_store), sheet views from the show profile with neutral defaults
(hfvg.show_profile, hfvg.cast_sheets), the same lock, revise, reopen and relock rules as a character,
and shots that name a place and the outfit a character wears (hfvg.cast_plan). No generation call:
sheets are built with generated flat images as the dry-run sheet workflow stores them."""

from __future__ import annotations

import json
import sqlite3

import pytest

from hfvg import cast_plan, cast_sheets, cast_store, prop_store, show_profile
from hfvg.cast_prompt import parse_cast_request, worn_clause
from hfvg.plan_resync import plan_resync
from tests.cast_helpers import (
    complete_sheet,
    image_bytes,
    new_character,
    new_place,
    prop_photo,
    upload,
)

EP = "ep41cast"
LIB = ("episode", EP)
PLACE_VIEWS = ["view_medium", "view_detail", "view_other_time"]
OUTFIT_VIEWS = ["view_back", "view_detail"]


@pytest.fixture(autouse=True)
def cast_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("CAST_STORAGE_DIR", str(tmp_path / "private-cast"))
    monkeypatch.setenv("DRY_RUN", "true")
    for var in ("CAST_UPLOAD_MAX_BYTES", "CAST_MIN_IMAGE_PX", "MODEL_PATH_STILL", "MODEL_MAX_REFS_JSON",
                "HFVG_SHOW_PROFILE_PATH"):
        monkeypatch.delenv(var, raising=False)
    return tmp_path / "private-cast"


def _place(name: str = "Harbour", **kw) -> dict:
    kw.setdefault("description", "a stone quay with moored boats and a lamp post")
    return cast_store.create_reference(LIB, "place", name, actor="tester", **kw)


def _outfit(name: str = "Gala suit", **kw) -> dict:
    kw.setdefault("description", "a navy three-piece suit with brass buttons")
    return cast_store.create_reference(LIB, "outfit", name, actor="tester", **kw)


def _sheet(asset: dict, views: list[str], *, version: int = 1, seed: int = 500, attempt: int = 1,
           placeholder: bool = False) -> dict:
    """A complete place or outfit sheet (main view, then its further views) as the sheet workflow stores it."""
    out = {}
    for i, role in enumerate([cast_store.MASTER_ROLE, *views]):
        out[role] = cast_store.add_generated_image(
            asset["character_id"], version, image_bytes(size=(960, 640), seed=seed + i), role=role,
            job_id=f"castsheet-{asset['character_id']}-v{version}-{role}-a{attempt}", placeholder=placeholder,
            actor="tester", episode_id=EP)
    return out


def _locked(asset: dict, views: list[str], seed: int = 500) -> dict:
    sheet = _sheet(asset, views, seed=seed)
    cast_store.approve_version(asset["character_id"], 1, "tester", episode_id=EP)
    return sheet


def _plan(shot: dict) -> tuple[dict, dict]:
    plans = {"A01": {"shot_id": "A01", "ref_keys": [], "refs": [], "missing_refs": [], "shot_meta": {}, **shot}}
    report = cast_plan.plan_cast(EP, plans, live=True)
    return plans["A01"], report


# ------------------------------------------------------------------------------------- migration


@pytest.mark.asyncio
async def test_the_migration_adds_only_its_table_and_changes_nothing_that_was_there(tmp_path):
    from hfvg.migrations import (
        REFERENCE_SHEETS_MIGRATION,
        apply_reference_sheets_sync,
        migrate_cast_library,
        migrate_cast_sheet_pose,
        migrate_cast_sheet_reopen,
        migrate_concept_frames,
        migrate_kept_starts,
        migrate_props_library,
        migrate_universe,
        migrate_universe_board,
        migrate_universe_story,
        run_all_migrations,
    )
    db = str(tmp_path / "studio.db")
    for migrate in (migrate_cast_library, migrate_props_library, migrate_universe, migrate_universe_board,
                    migrate_universe_story, migrate_concept_frames, migrate_kept_starts, migrate_cast_sheet_pose,
                    migrate_cast_sheet_reopen):
        await migrate(db)
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO cast_characters (character_id, library_kind, library_id, slug, name, role, "
                     "description, created_by, created_at, updated_at) VALUES ('ch_0123456789ab', 'episode', "
                     "'ep07', 'pip', 'Pip', '', 'a small round robot', 'u1', 'now', 'now')")

    def snapshot():
        with sqlite3.connect(db) as conn:
            schema = {r[0]: r[1] for r in conn.execute("SELECT name, sql FROM sqlite_master WHERE type IN "
                                                       "('table', 'index') AND name NOT LIKE 'sqlite_%'")}
            data = {t: conn.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall()
                    for t in ("cast_characters", "cast_versions", "cast_images", "cast_sheet_reopens")}
        return schema, data

    schema_before, data_before = snapshot()
    await run_all_migrations(db)
    await run_all_migrations(db)
    schema_after, data_after = snapshot()
    assert {k: v for k, v in schema_after.items() if k in schema_before} == schema_before
    assert {n for n in set(schema_after) - set(schema_before) if not n.startswith("idx_")} == {"cast_reference_kinds"}
    assert data_after == data_before
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM schema_migrations WHERE version = ?",
                            (REFERENCE_SHEETS_MIGRATION,)).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM cast_reference_kinds").fetchone()[0] == 0
        assert apply_reference_sheets_sync(conn) is False
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO cast_reference_kinds (character_id, kind, created_at, updated_at) VALUES "
                         "('ch_0123456789ab', 'prop', 'now', 'now')")


# ------------------------------------------------------------------------------------- the library


def test_places_and_outfits_are_entries_of_their_kind_and_never_characters():
    pip = new_character(LIB, "Pip")
    place, outfit = _place(), _outfit(wearer_id=pip["character_id"])
    assert (place["kind"], outfit["kind"], pip["kind"]) == ("place", "outfit", "character")
    assert outfit["wearer_id"] == pip["character_id"] and place["wearer_id"] is None
    assert [c["slug"] for c in cast_store.list_characters(LIB)] == ["pip"]
    assert [r["slug"] for r in cast_store.list_references(LIB)] == ["harbour", "gala-suit"]
    assert [r["slug"] for r in cast_store.list_references(LIB, "place")] == ["harbour"]
    assert cast_store.find_character(LIB, "harbour") is None
    assert cast_store.find_reference(LIB, "place", "harbour")["character_id"] == place["character_id"]
    assert cast_store.find_reference(LIB, "outfit", "harbour") is None
    assert place["versions"][0]["clause"] == "Harbour (the setting): a stone quay with moored boats and a lamp post."
    assert outfit["versions"][0]["clause"] == "Gala suit (outfit): a navy three-piece suit with brass buttons."
    details = _place("Night market", details="lanterns strung overhead")
    assert details["versions"][0]["clause"].endswith("; lanterns strung overhead.")
    with pytest.raises(cast_store.CastError, match="kind must be one of"):
        cast_store.create_reference(LIB, "prop", "Lamp")
    with pytest.raises(cast_store.CastError, match="no body type"):
        cast_store.update_character(place["character_id"], body_type="other")


def test_ids_are_unique_across_kinds_and_a_place_id_across_both_libraries():
    new_character(LIB, "Pip")
    with pytest.raises(cast_store.CastConflict, match="A character with the id 'pip'"):
        _place("Pip", slug="pip")
    _place()
    with pytest.raises(cast_store.CastConflict, match="A place with the id 'harbour'"):
        _outfit("Harbour", slug="harbour")
    with pytest.raises(cast_store.CastConflict, match="cast library already has a place"):
        new_place(LIB, "Harbour", slug="harbour")
    assert new_place(LIB, "Harbour")["slug"] == "harbour-2"
    new_place(LIB, "Cabin", slug="cabin")
    with pytest.raises(cast_store.CastConflict, match="props library already has a place"):
        _place("Cabin", slug="cabin")
    assert _place("Cabin")["slug"] == "cabin-2"
    assert prop_store.create_item(LIB, "prop", "Lamp", slug="lamp")["kind"] == "prop"


def test_each_kind_has_its_own_limit(monkeypatch):
    monkeypatch.setattr(cast_store, "MAX_REFERENCES_PER_KIND", 2)
    monkeypatch.setattr(cast_store, "MAX_CHARACTERS_PER_LIBRARY", 1)
    new_character(LIB, "Pip")
    _place("A"), _place("B")
    with pytest.raises(cast_store.CastConflict, match="already has 2 places"):
        _place("C")
    _outfit("Suit")
    with pytest.raises(cast_store.CastConflict, match="already has 1 characters"):
        new_character(LIB, "Moss")


def test_an_outfit_is_linked_only_to_a_character_of_its_cast_and_unlinked_when_it_goes():
    pip, moss = new_character(LIB, "Pip"), new_character(LIB, "Moss")
    other = new_character(("episode", "ep42other"), "Pip")
    place = _place()
    with pytest.raises(cast_store.CastError, match="same cast"):
        _outfit(wearer_id=other["character_id"])
    with pytest.raises(cast_store.CastError, match="same cast"):
        _outfit(wearer_id=place["character_id"])
    with pytest.raises(cast_store.CastError, match="Only an outfit"):
        cast_store.create_reference(LIB, "place", "Dock", wearer_id=pip["character_id"])
    suit = _outfit(wearer_id=pip["character_id"])
    assert cast_store.set_wearer(suit["character_id"], moss["character_id"], "t")["wearer_id"] == moss["character_id"]
    assert cast_store.set_wearer(suit["character_id"], None, "t")["wearer_id"] is None
    cast_store.set_wearer(suit["character_id"], moss["character_id"], "t")
    with pytest.raises(cast_store.CastError, match="Only an outfit"):
        cast_store.set_wearer(place["character_id"], moss["character_id"], "t")
    cast_store.delete_character(moss["character_id"], "t")
    assert cast_store.get_character(suit["character_id"])["wearer_id"] is None
    cast_store.delete_character(place["character_id"], "t")
    with cast_store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM cast_reference_kinds WHERE character_id = ?",
                            (place["character_id"],)).fetchone()[0] == 0


def test_a_series_link_refuses_a_place_id_used_by_the_other_library():
    series = cast_store.create_series("Show", None, "t")
    new_place(("series", series["series_id"]), "Harbour", slug="harbour")
    _place()
    with pytest.raises(cast_store.CastConflict, match="already has places with the ids \\['harbour'\\]"):
        cast_store.link_episode(EP, series["series_id"], "t")
    assert cast_store.library_for_episode(EP) == LIB


# ------------------------------------------------------------------------------------- show profile


def test_neutral_sheets_and_a_show_s_own_views():
    neutral = show_profile.neutral_profile()
    assert [v.id for v in neutral.reference_sheet("place").views] == ["wide", "medium", "detail", "other_time"]
    assert [v.id for v in neutral.reference_sheet("outfit").views] == ["front", "back", "detail"]
    assert show_profile.profile_dict(neutral)["sheet"] == {"lead": show_profile.NEUTRAL_SHEET_LEAD}
    assert neutral.summary()["reference_sheets"] == {"place": ["wide", "medium", "detail", "other_time"],
                                                    "outfit": ["front", "back", "detail"]}
    data = {"schema": show_profile.SCHEMA, "sheet": {"lead": "Lead.", "place": {
        "lead": "Set design reference.", "placeholder": [1024, 768],
        "views": [{"id": "establishing", "label": "Establishing", "text": "The whole set, wide.", "aspects": ["16:9"]},
                  {"id": "night", "text": "The same set at night."}]}}}
    profile = show_profile.parse_profile(data)
    sheet = profile.reference_sheet("place")
    assert (sheet.lead, [v.id for v in sheet.views], sheet.placeholder) == (
        "Set design reference.", ["establishing", "night"], (1024, 768))
    assert sheet.views[1].label == "night" and sheet.views[1].aspects == show_profile.WIDE_ASPECTS
    assert profile.reference_sheet("outfit") == neutral.reference_sheet("outfit")
    assert show_profile.parse_profile(json.loads(json.dumps(show_profile.profile_dict(profile)))) == profile
    with pytest.raises(show_profile.ShowProfileError) as e:
        show_profile.parse_profile({"schema": show_profile.SCHEMA, "sheet": {"outfit": {"views": [
            {"id": "Front", "text": "x"}, {"id": "front", "text": "y", "aspects": ["5:4"]}]}, "prop": {}}})
    text = str(e.value)
    assert "unknown keys ['prop']" in text and "'Front' must match" in text and "['5:4']" in text
    with pytest.raises(show_profile.ShowProfileError, match="2 to 6 views"):
        show_profile.parse_profile({"schema": show_profile.SCHEMA, "sheet": {"place": {"views": [
            {"id": "wide", "text": "x"}]}}})


# ------------------------------------------------------------------------------------- sheets


def test_a_place_sheet_is_planned_from_the_show_views_with_no_character_framing(monkeypatch):
    monkeypatch.setattr(cast_sheets, "episode_style", lambda _e: "")
    place = _place()
    plan = cast_sheets.plan_jobs(place, 1, "options", episode_id=EP, live=False)
    assert plan["mode"] == "text" and len(plan["jobs"]) == cast_sheets.DEFAULT_TEXT_OPTIONS
    job = plan["jobs"][0]
    assert job["view"] == cast_store.OPTION_ROLE and job["asset_kind"] == "place" and "body_type" not in job
    assert job["prompt"].startswith("Location design reference. Harbour (the setting): a stone quay")
    assert "wide establishing view" in job["prompt"] and "No people and no characters in view." in job["prompt"]
    assert "Full body" not in job["prompt"] and "head" not in job["prompt"].lower()
    assert job["aspect_ratio"] == "16:9" and job["placeholder"] == [1152, 768]
    with pytest.raises(cast_sheets.SheetPlanError, match="Pick the wide view first"):
        cast_sheets.plan_jobs(place, 1, "turnaround", episode_id=EP, live=False)
    option = cast_store.add_generated_image(place["character_id"], 1, image_bytes(size=(960, 640), seed=1),
                                            role=cast_store.OPTION_ROLE, job_id=job["job_id"], placeholder=True,
                                            actor="t", episode_id=EP)
    cast_store.pick_master(place["character_id"], 1, option["image_id"], "t", episode_id=EP)
    views = cast_sheets.plan_jobs(cast_store.get_character(place["character_id"]), 1, "turnaround",
                                  episode_id=EP, live=False)
    assert [j["view"] for j in views["jobs"]] == PLACE_VIEWS
    assert all(j["refs"] and "approved main view" in j["prompt"] for j in views["jobs"])
    assert "another time of day" in views["jobs"][2]["prompt"]
    with pytest.raises(cast_sheets.SheetPlanError, match="views must be distinct values"):
        cast_sheets.plan_jobs(cast_store.get_character(place["character_id"]), 1, "turnaround", episode_id=EP,
                              live=False, views=["turnaround_side"])
    picture = cast_sheets.placeholder_image(views["jobs"][0])
    assert picture.startswith(b"\x89PNG") and picture == cast_sheets.placeholder_image(views["jobs"][0])


def test_an_outfit_sheet_uses_the_show_s_own_views(tmp_path, monkeypatch):
    monkeypatch.setattr(cast_sheets, "episode_style", lambda _e: "")
    path = tmp_path / "show.json"
    path.write_text(json.dumps({"schema": show_profile.SCHEMA, "sheet": {"outfit": {"views": [
        {"id": "flat", "text": "The outfit laid out flat.", "aspects": ["1:1"]},
        {"id": "side", "text": "The outfit from the side.", "aspects": ["3:4"]}]}}}))
    monkeypatch.setenv("HFVG_SHOW_PROFILE_PATH", str(path))
    outfit = _outfit()
    job = cast_sheets.plan_jobs(outfit, 1, "options", episode_id=EP, live=False, count=2)["jobs"][0]
    assert job["prompt"].startswith("Wardrobe design reference.") and "laid out flat" in job["prompt"]
    assert job["aspect_ratio"] == "1:1"
    _sheet(outfit, ["view_side"])
    assert cast_store.get_version(outfit["character_id"], 1)["sheet_stage"] == "turnaround_ready"
    cast_store.approve_version(outfit["character_id"], 1, "t", allow_placeholder=False, episode_id=EP)
    assert cast_store.verify_lock(outfit["character_id"], 1) == []


def test_sheet_roles_belong_to_their_kind():
    pip, place = new_character(LIB, "Pip"), _place()
    with pytest.raises(cast_store.CastError, match="does not belong"):
        cast_store.add_generated_image(pip["character_id"], 1, image_bytes(seed=2), role="view_wide", job_id="j1",
                                       placeholder=True)
    with pytest.raises(cast_store.CastError, match="does not belong"):
        cast_store.add_generated_image(place["character_id"], 1, image_bytes(seed=3), role="turnaround_side",
                                       job_id="j2", placeholder=True)
    with pytest.raises(cast_store.CastError, match="Unknown sheet image role"):
        cast_store.add_generated_image(place["character_id"], 1, image_bytes(seed=4), role="view_", job_id="j3",
                                       placeholder=True)


def test_a_place_locks_like_a_character_and_its_lock_covers_every_view():
    place = _place()
    upload(place, seed=7)
    sheet = _sheet(place, PLACE_VIEWS[:2])
    assert cast_store.get_version(place["character_id"], 1)["sheet_stage"] == "master_picked"
    with pytest.raises(cast_store.CastConflict, match="The place sheet is not complete yet: other time view"):
        cast_store.approve_version(place["character_id"], 1, "t", episode_id=EP)
    sheet.update(_sheet(place, ["view_other_time"], seed=600))
    assert cast_store.get_version(place["character_id"], 1)["sheet_stage"] == "turnaround_ready"
    locked = cast_store.approve_version(place["character_id"], 1, "t", episode_id=EP)
    assert locked["locked"] and locked["locked_description"].startswith("Harbour (the setting):")
    with cast_store.connect() as conn:
        row = cast_store._character_row(conn, place["character_id"])
        snapshot = cast_store._lock_snapshot(row, cast_store._version_row(conn, place["character_id"], 1),
                                             cast_store._active_sheet(conn, place["character_id"], 1))
    assert snapshot["kind"] == "place"
    assert [i["role"] for i in snapshot["images"]] == ["master", "view_detail", "view_medium", "view_other_time"]
    assert cast_store.lock_hash(snapshot) == locked["lock_hash"]
    assert [i["role"] for i in cast_store.locked_sheet(locked)] == ["master", "view_detail", "view_medium",
                                                                    "view_other_time"]
    with pytest.raises(cast_store.CastConflict, match="is locked"):
        cast_store.add_generated_image(place["character_id"], 1, image_bytes(seed=9), role="view_medium",
                                       job_id="late", placeholder=True)
    with cast_store.connect() as conn:
        conn.execute("UPDATE cast_reference_kinds SET kind = 'outfit' WHERE character_id = ?", (place["character_id"],))
    assert any("no longer matches its lock hash" in p for p in cast_store.verify_lock(place["character_id"], 1))


def test_a_character_lock_snapshot_has_no_kind_and_no_views():
    pip = new_character(LIB, "Pip")
    complete_sheet(pip)
    locked = cast_store.approve_version(pip["character_id"], 1, "t")
    with cast_store.connect() as conn:
        row = cast_store._character_row(conn, pip["character_id"])
        snapshot = cast_store._lock_snapshot(row, cast_store._version_row(conn, pip["character_id"], 1),
                                             cast_store._active_sheet(conn, pip["character_id"], 1))
    assert set(snapshot) == {"character_id", "slug", "version", "label", "outfit", "derived_from_version",
                             "locked_description", "images"}
    assert [i["role"] for i in snapshot["images"]] == list(cast_store.IDENTITY_ORDER)
    assert cast_store.lock_hash(snapshot) == locked["lock_hash"]


def test_revise_reopen_and_relock_follow_the_character_rules():
    place = _place()
    old = _locked(place, PLACE_VIEWS)
    cid = place["character_id"]
    revised = cast_store.revise_locked_version(cid, 1, description="a granite quay at dusk", reason="new words",
                                               actor="admin")
    assert revised["locked_description"] == "Harbour (the setting): a granite quay at dusk."
    cast_store.reopen_sheets(cid, 1, reason="replace the pictures", actor="admin")
    reopened = cast_store.get_version(cid, 1)
    assert reopened["locked"] and reopened["sheet_reopen"]
    assert {i["image_id"] for i in cast_store.locked_sheet(reopened)} == {i["image_id"] for i in old.values()}
    new = _sheet(place, PLACE_VIEWS[:1], seed=700, attempt=2)
    with pytest.raises(cast_store.CastConflict, match="not complete yet: detail view, other time view"):
        cast_store.relock_sheets(cid, 1, reason="new sheet", actor="admin", episode_id=EP)
    new.update(_sheet(place, PLACE_VIEWS[1:], seed=710, attempt=2))
    relocked = cast_store.relock_sheets(cid, 1, reason="new sheet", actor="admin", episode_id=EP)
    assert not relocked["sheet_reopen"] and relocked["locked_description"] == revised["locked_description"]
    assert {i["image_id"] for i in cast_store.locked_sheet(relocked)} == {i["image_id"] for i in new.values()}
    assert all(cast_store.get_image(i["image_id"])["status"] == cast_store.ARCHIVED for i in old.values())
    assert cast_store.verify_lock(cid, 1) == []


# ------------------------------------------------------------------------------------- shots


def test_a_shot_names_a_locked_place_and_the_outfit_a_character_wears(monkeypatch):
    monkeypatch.setattr(cast_plan, "still_ref_cap", lambda: 14)
    pip, moss = new_character(LIB, "Pip"), new_character(LIB, "Moss")
    upload(pip, seed=11)
    upload(moss, seed=12)
    place, suit = _place(), _outfit(wearer_id=pip["character_id"])
    place_sheet, suit_sheet = _locked(place, PLACE_VIEWS, seed=800), _locked(suit, OUTFIT_VIEWS, seed=900)
    cast = parse_cast_request([{"character": "pip", "outfit": "gala-suit"}, "moss"], "A01")
    assert cast == [{"character": "pip", "version": None, "outfit": "gala-suit"}, {"character": "moss", "version": None}]
    plan, report = _plan({"cast": cast, "place": "harbour"})
    assert report["errors"] == []
    meta = plan["shot_meta"]
    assert [(p["kind"], p["slug"]) for p in meta["props"]] == [("place", "harbour"), ("outfit", "gala-suit")]
    assert meta["props"][1]["clause"] == worn_clause(cast_store.get_version(suit["character_id"], 1)["clause"], "Pip")
    assert meta["props"][1]["clause"].endswith(", worn by Pip.") and meta["props"][1]["wearer"] == "pip"
    assert meta["props"][0]["locked"] and meta["props"][0]["version"] == 1
    labels = [r["label"] for r in report["shots"]["A01"]["refs"]]
    assert labels == ["lineup: Pip + Moss", "Pip reference", "Moss reference", "Gala suit master", "Harbour master",
                      "Gala suit back view", "Harbour medium view", "Gala suit detail view", "Harbour detail view",
                      "Harbour other time view"]
    assert plan["ref_keys"][3:10] == [cast_plan.image_key(i) for i in (
        suit_sheet["master"], place_sheet["master"], suit_sheet["view_back"], place_sheet["view_medium"],
        suit_sheet["view_detail"], place_sheet["view_detail"], place_sheet["view_other_time"])]
    shown = report["shots"]["A01"]["props"]
    assert [(p["slug"], p.get("wearer")) for p in shown] == [("harbour", None), ("gala-suit", "pip")]
    assert shown[0]["images"][0] == place_sheet["master"]["image_id"]


def test_a_g2_resync_takes_new_place_and_outfit_pictures_but_not_new_words(monkeypatch):
    """A running episode's resync at G2 (hfvg.plan_resync; patch g2-resync-cast-sheet-refs-v1 in the workflow)
    takes the replaced sheet pictures of a locked place or outfit as it takes a character's. A place's or
    outfit's revised words change the shot's planned clauses (shot_meta.props), which needs a new G1 plan."""
    monkeypatch.setattr(cast_plan, "still_ref_cap", lambda: 14)
    pip = new_character(LIB, "Pip")
    upload(pip, seed=11)
    place, suit = _place(), _outfit(wearer_id=pip["character_id"])
    _locked(place, PLACE_VIEWS, seed=800)
    _locked(suit, OUTFIT_VIEWS, seed=900)
    shot = {"cast": parse_cast_request([{"character": "pip", "outfit": "gala-suit"}], "A01"), "place": "harbour"}
    before, _ = _plan(shot)
    for asset, views, seed in ((place, PLACE_VIEWS, 1000), (suit, OUTFIT_VIEWS, 1100)):
        cid = asset["character_id"]
        cast_store.reopen_sheets(cid, 1, reason="replace the pictures", actor="admin")
        _sheet(asset, views, seed=seed, attempt=2)
        cast_store.relock_sheets(cid, 1, reason="new sheet", actor="admin", episode_id=EP)
    after, _ = _plan(shot)
    assert after["shot_meta"] == before["shot_meta"] and after["ref_keys"] != before["ref_keys"]
    taken = plan_resync([before], [after], cast_revisions=True, sheet_ref_revisions=True)
    assert taken["problems"] == []
    assert set(taken["changes"]["A01"]) == {"ref_keys", "refs", "missing_refs"}
    moved = taken["sheet_ref_revisions"]["A01"]
    assert len(moved["added"]) == len(moved["removed"]) == 2 + len(PLACE_VIEWS) + len(OUTFIT_VIEWS)
    assert taken["cast_revisions"] == {}

    cast_store.revise_locked_version(place["character_id"], 1, description="a granite quay at dusk",
                                     reason="new words", actor="admin")
    reworded, _ = _plan(shot)
    assert reworded["ref_keys"] == after["ref_keys"]
    refused = plan_resync([after], [reworded], cast_revisions=True, sheet_ref_revisions=True)
    assert refused["problems"] == ["A01: shot_meta changed (structural; needs a new G1 plan)"]


def test_ref_priority_when_the_pictures_do_not_fit(monkeypatch):
    monkeypatch.setattr(cast_plan, "still_ref_cap", lambda: 6)
    pip = new_character(LIB, "Pip")
    complete_sheet(pip, seed=100)
    cast_store.approve_version(pip["character_id"], 1, "t")
    place, suit = _place(), _outfit()
    _locked(place, PLACE_VIEWS, seed=800)
    _locked(suit, OUTFIT_VIEWS, seed=900)
    lamp = prop_store.create_item(LIB, "prop", "Lamp", actor="t")
    prop_photo(lamp, seed=3)
    plan, report = _plan({"cast": [{"character": "pip", "version": None, "outfit": "gala-suit"}],
                          "place": "harbour", "props": ["lamp"]})
    assert report["errors"] == []
    labels = [r["label"] for r in report["shots"]["A01"]["refs"]]
    assert labels[:4] == ["Pip master", "Gala suit master", "Harbour master", "Lamp photo"]
    assert labels[4:] == ["grid sheet: Pip head sheet, Pip 3/4 view, Pip side view, Pip back view, Pip front view, "
                          "Gala suit back view, Harbour medium view, Gala suit detail view, Harbour detail view"]
    notes = report["shots"]["A01"]["notes"]
    assert "1 reference images did not fit the grid sheet" in notes
    assert "10 reference images were merged into one grid sheet to stay within the still model's limit" in notes
    assert len(plan["ref_keys"]) == 5


def test_an_outfit_linked_to_one_character_is_not_worn_by_another():
    pip, moss = new_character(LIB, "Pip"), new_character(LIB, "Moss")
    _outfit(wearer_id=pip["character_id"])
    _place()
    _plan_ok, report = _plan({"cast": [{"character": "moss", "version": None, "outfit": "gala-suit"}]})
    assert report["errors"] == ["shot A01: Gala suit is linked to another character; Moss cannot wear it"]
    _p, report = _plan({"cast": [{"character": "moss", "version": None, "outfit": "harbour"}]})
    assert "is a place, not an outfit" in report["errors"][0]
    _p, report = _plan({"cast": [{"character": "moss", "version": None, "outfit": "nope"}]})
    assert "is not in the outfits of this episode" in report["errors"][0]
    _p, report = _plan({"place": "gala-suit"})
    assert report["errors"] == ["shot A01: Gala suit is an outfit, not a place; name it as the outfit a character "
                                "wears"]
    _p, report = _plan({"place": "harbour", "place_version": 3})
    assert report["errors"] == ["shot A01: place Harbour has no version 3"]
    assert moss


def test_an_unlocked_place_plans_with_its_photo_and_a_props_place_still_plans():
    place = _place()
    photo = upload(place, seed=21)
    plan, report = _plan({"place": "harbour"})
    assert report["errors"] == [] and plan["ref_keys"] == [cast_plan.image_key(photo)]
    assert plan["shot_meta"]["props"][0] == {"slug": "harbour", "kind": "place", "name": "Harbour",
                                             "clause": place["versions"][0]["clause"], "version": 1, "locked": False}
    cabin = new_place(LIB, "Cabin", slug="cabin")
    prop_photo(cabin, seed=4)
    plan, report = _plan({"place": "cabin"})
    assert report["errors"] == [] and plan["shot_meta"]["props"][0]["kind"] == "place"
    assert "version" not in plan["shot_meta"]["props"][0]
    _p, report = _plan({"place": "cabin", "place_version": 1})
    assert "place_version names a version of a place of the cast library" in report["errors"][0]


def test_shots_without_places_or_outfits_plan_exactly_as_before():
    pip = new_character(LIB, "Pip")
    upload(pip, seed=31)
    _place()
    plan, report = _plan({"cast": [{"character": "pip", "version": None}]})
    assert report["errors"] == [] and "props" not in plan["shot_meta"]
    assert list(plan["shot_meta"]["cast"][0]) == ["character", "version", "name", "clause", "locked"]


def test_cast_entries_parse_an_outfit_only_with_its_keys():
    assert parse_cast_request(["pip", {"character": "moss", "version": 2}], "A01") == [
        {"character": "pip", "version": None}, {"character": "moss", "version": 2}]
    assert parse_cast_request([{"character": "pip", "outfit": "suit", "outfit_version": 2}], "A01") == [
        {"character": "pip", "version": None, "outfit": "suit", "outfit_version": 2}]
    for bad, why in (({"character": "pip", "outfit_version": 2}, "needs an outfit"),
                     ({"character": "pip", "outfit": "Suit!"}, "must be an outfit id"),
                     ({"character": "pip", "outfit": "suit", "outfit_version": 0}, "positive integer"),
                     ({"character": "pip", "hat": "x"}, "unknown keys")):
        with pytest.raises(ValueError, match=why):
            parse_cast_request([bad], "A01")
