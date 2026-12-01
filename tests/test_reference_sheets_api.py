"""Places and outfits through the API (api/cast_routes.py, api/shot_plan_routes.py): the cast library's
member, owner and series-owner rules; a place's sheet through the same estimate, approval and lock
steps as a character's (dry placeholders end to end, no spend); the admin-only reopen and relock; and
shots that name a place and the outfit a character wears."""

from __future__ import annotations

import io
import json

from temporalio.testing import ActivityEnvironment

from hfvg import cast_store
from hfvg.paths import episode_dir
from tests.cast_helpers import image_bytes
from tests.test_cast_api import (EP, HIDDEN, OTHER_EP, REFUSED, _base, _client, _create, _shots, _upload,  # noqa: F401
                                 _upload_shots, studio)

PLACE_VIEWS = ["view_medium", "view_detail", "view_other_time"]


def _refs(kind: str, ep: str = EP) -> str:
    return f"/api/episodes/{ep}/references/{kind}"


def _add(client, kind: str, name: str, ep: str = EP, **body) -> dict:
    body.setdefault("description", "a stone quay with moored boats" if kind == "place" else "a navy suit")
    res = client.post(_refs(kind, ep), json={"name": name, **body})
    assert res.status_code == 200, res.text
    return res.json()["reference"]


def _add_with_photo(client, kind: str, name: str, data: bytes | None = None, ep: str = EP, **form):
    fields = {"name": name, "description": "a stone quay with moored boats", "rights": "original", **form}
    body = io.BytesIO(image_bytes(size=(960, 640), seed=31) if data is None else data)
    return client.post(f"{_refs(kind, ep)}/with-picture", data=fields,
                       files={"image_file": ("photo.png", body, "image/png")})


async def _run_jobs(api_main) -> list[dict]:
    from hfvg.activities.cast_sheet import generate_cast_sheet_image_activity
    request = api_main.temporal_client.start_workflow.call_args.args[1]
    env = ActivityEnvironment()
    return [await env.run(generate_cast_sheet_image_activity, job) for job in request["jobs"]]


async def _locked_place(api_main, owner) -> tuple[dict, str]:
    """A place whose dry sheet (main view, then the neutral further views) went through the sheet steps."""
    place = _add(owner, "place", "Harbour")
    url = f"{_base()}/{place['character_id']}/versions/1"
    estimate = owner.post(f"{url}/sheet/estimate", json={"stage": "options", "source": "text"}).json()
    res = owner.post(f"{url}/sheet/generate", json={"stage": "options", "source": "text",
                                                    "approved_total_usd_micros": estimate["total_usd_micros"]})
    assert res.status_code == 200, res.text
    await _run_jobs(api_main)
    options = [i for i in owner.get(_base()).json()["places"][0]["versions"][0]["images"]
               if i["role"] == cast_store.OPTION_ROLE]
    assert owner.post(f"{url}/sheet/pick", json={"image_id": options[0]["image_id"]}).status_code == 200
    estimate = owner.post(f"{url}/sheet/estimate", json={"stage": "turnaround"}).json()
    res = owner.post(f"{url}/sheet/generate", json={"stage": "turnaround",
                                                    "approved_total_usd_micros": estimate["total_usd_micros"]})
    assert res.status_code == 200, res.text
    await _run_jobs(api_main)
    res = owner.post(f"{url}/approve", json={"allow_placeholder": True})
    assert res.status_code == 200, res.text
    return place, url


# ------------------------------------------------------------------------------------- who may do what


async def test_places_and_outfits_follow_the_cast_library_rules(studio):  # noqa: F811
    owner, other, admin = _client(studio, "owner"), _client(studio, "other"), _client(studio, "admin")
    anon = _client(studio, None)
    for method, url in [("GET", _refs("place")), ("POST", _refs("place")), ("POST", _refs("outfit"))]:
        res = anon.request(method, url, json={"name": "Dock"} if method == "POST" else None)
        assert res.status_code == 401, (url, res.text)
    pip = _create(owner, "Pip")
    harbour = _add(owner, "place", "Harbour")
    suit = _add(owner, "outfit", "Gala suit", wearer_id=pip["character_id"])
    assert (harbour["kind"], harbour["slug"], suit["kind"], suit["wearer_id"]) == (
        "place", "harbour", "outfit", pip["character_id"])
    # another member can neither see nor change them
    res = other.get(_refs("place"))
    assert res.status_code == 404 and res.json()["detail"] == HIDDEN
    for url, body in [(_refs("place"), {"name": "Dock"}), (f"{_refs('outfit')}/{suit['character_id']}",
                                                           {"name": "Coat"}),
                      (f"{_base()}/{harbour['character_id']}/versions/1", {"description": "x"})]:
        res = other.post(url, json=body)
        assert res.status_code == 403 and REFUSED in res.text, (url, res.text)
    res = _add_with_photo(other, "place", "Dock")
    assert res.status_code == 403 and REFUSED in res.text
    # the owner sees both kinds in the cast view; an admin changes them too
    view = owner.get(_base()).json()
    assert [c["slug"] for c in view["characters"]] == ["pip"]
    assert [p["slug"] for p in view["places"]] == ["harbour"] and [o["slug"] for o in view["outfits"]] == ["gala-suit"]
    assert view["limits"]["max_references_per_kind"] == cast_store.MAX_REFERENCES_PER_KIND
    sheets = view["sheet"]["reference_sheets"]
    assert [v["role"] for v in sheets["place"]["views"]] == ["master", *PLACE_VIEWS]
    assert [v["role"] for v in sheets["outfit"]["views"]] == ["master", "view_back", "view_detail"]
    assert view["sheet"]["reference_sheets_error"] is None
    assert [r["slug"] for r in owner.get(_refs("outfit")).json()["references"]] == ["gala-suit"]
    res = admin.post(f"{_refs('outfit')}/{suit['character_id']}", json={"name": "Evening suit"})
    assert res.status_code == 200 and res.json()["reference"]["wearer_id"] == pip["character_id"]
    res = owner.post(f"{_refs('outfit')}/{suit['character_id']}", json={"wearer_id": None})
    assert res.status_code == 200 and res.json()["reference"]["wearer_id"] is None
    # the kind in the path is checked
    assert owner.get(_refs("prop")).status_code == 404
    assert owner.post(f"{_refs('place')}/{suit['character_id']}", json={"name": "x"}).status_code == 404
    res = owner.post(_refs("outfit"), json={"name": "Coat", "wearer_id": harbour["character_id"]})
    assert res.status_code == 400 and "same cast" in res.json()["detail"]
    res = owner.post(_refs("place"), json={"name": "Dock", "wearer_id": pip["character_id"]})
    assert res.status_code == 400 and "Only an outfit" in res.json()["detail"]
    res = owner.post(_refs("place"), json={"name": "Pip", "slug": "pip"})
    assert res.status_code == 409 and "A character with the id 'pip'" in res.json()["detail"]


async def test_a_kind_at_its_limit_refuses_one_more(studio, monkeypatch):  # noqa: F811
    monkeypatch.setattr(cast_store, "MAX_REFERENCES_PER_KIND", 1)
    owner = _client(studio, "owner")
    _add(owner, "place", "Harbour")
    res = owner.post(_refs("place"), json={"name": "Dock"})
    assert res.status_code == 409 and "already has 1 places (the limit is 1)" in res.json()["detail"]
    res = _add_with_photo(owner, "place", "Dock")
    assert res.status_code == 409 and "already has 1 places" in res.json()["detail"]
    assert _add(owner, "outfit", "Gala suit")["kind"] == "outfit"
    assert [p["slug"] for p in owner.get(_base()).json()["places"]] == ["harbour"]


async def test_a_series_library_s_places_need_the_series_owner(studio):  # noqa: F811
    owner, other, admin = _client(studio, "owner"), _client(studio, "other"), _client(studio, "admin")
    series = owner.post("/api/series", json={"name": "Harbor Tales"}).json()["series"]
    _add(owner, "place", "Harbour")
    assert owner.post(f"/api/episodes/{EP}/series", json={"series_id": series["series_id"]}).status_code == 200
    assert admin.post(f"/api/episodes/{OTHER_EP}/series", json={"series_id": series["series_id"]}).status_code == 200
    seen = other.get(_refs("place", OTHER_EP))
    assert seen.status_code == 200 and [r["slug"] for r in seen.json()["references"]] == ["harbour"]
    res = other.post(_refs("place", OTHER_EP), json={"name": "Dock"})
    assert res.status_code == 403 and res.json()["detail"] == f"Series Harbor Tales {REFUSED}"
    res = _add_with_photo(other, "place", "Dock", ep=OTHER_EP)
    assert res.status_code == 403 and res.json()["detail"] == f"Series Harbor Tales {REFUSED}"
    harbour = seen.json()["references"][0]
    res = other.post(f"{_refs('place', OTHER_EP)}/{harbour['character_id']}", json={"name": "Dock"})
    assert res.status_code == 403 and res.json()["detail"] == f"Series Harbor Tales {REFUSED}"
    assert [r["name"] for r in other.get(_refs("place", OTHER_EP)).json()["references"]] == ["Harbour"]
    assert _add(owner, "outfit", "Gala suit")["library_kind"] == "series"


async def test_a_place_joins_with_its_photo_and_the_upload_limits_cover_it(studio, monkeypatch):  # noqa: F811
    owner = _client(studio, "owner")
    res = _add_with_photo(owner, "place", "Harbour")
    assert res.status_code == 200, res.text
    place = res.json()["reference"]
    [image] = place["versions"][0]["images"]
    assert (place["kind"], image["role"], image["is_primary"]) == ("place", "upload", True)
    assert owner.get(image["thumb_url"]).status_code == 200
    res = _add_with_photo(owner, "outfit", "Coat", rights="")
    assert res.status_code == 400
    monkeypatch.setenv("CAST_UPLOAD_MAX_BYTES", "4096")
    res = _add_with_photo(owner, "outfit", "Coat", data=image_bytes(size=(1200, 1200), seed=5) + b"\0" * 8192)
    assert res.status_code == 413
    assert [r["slug"] for r in owner.get(_refs("outfit")).json()["references"]] == []


# ------------------------------------------------------------------------------------- the sheet


async def test_a_dry_place_sheet_from_the_description_to_the_lock(studio):  # noqa: F811
    from hfvg.estimates import still_call_usd_micros
    owner = _client(studio, "owner")
    place = _add(owner, "place", "Harbour")
    url = f"{_base()}/{place['character_id']}/versions/1"
    estimate = owner.post(f"{url}/sheet/estimate", json={"stage": "options", "source": "text"}).json()
    assert estimate["count"] == 3 and estimate["total_usd_micros"] == 3 * still_call_usd_micros()
    res = owner.post(f"{url}/sheet/generate", json={"stage": "options", "source": "text",
                                                    "approved_total_usd_micros": estimate["total_usd_micros"] - 1})
    assert res.status_code == 409 and studio.temporal_client.start_workflow.call_count == 0
    res = owner.post(f"{url}/sheet/generate", json={"stage": "options", "source": "text",
                                                    "approved_total_usd_micros": estimate["total_usd_micros"]})
    assert res.status_code == 200, res.text
    jobs = studio.temporal_client.start_workflow.call_args.args[1]["jobs"]
    assert all(j["asset_kind"] == "place" and "wide establishing view" in j["prompt"] for j in jobs)
    results = await _run_jobs(studio)
    assert all(r["status"] == "completed" and r["placeholder"] for r in results)
    images = owner.get(_base()).json()["places"][0]["versions"][0]["images"]
    options = [i for i in images if i["role"] == cast_store.OPTION_ROLE]
    res = owner.post(f"{url}/sheet/pick", json={"image_id": options[2]["image_id"]})
    assert res.status_code == 200 and res.json()["sheet_stage"] == "master_picked"
    estimate = owner.post(f"{url}/sheet/estimate", json={"stage": "turnaround"}).json()
    assert estimate["views"] == PLACE_VIEWS
    res = owner.post(f"{url}/sheet/generate", json={"stage": "turnaround",
                                                    "approved_total_usd_micros": estimate["total_usd_micros"]})
    assert res.status_code == 200, res.text
    await _run_jobs(studio)
    res = owner.post(f"{url}/approve", json={})
    assert res.status_code == 409 and "placeholder" in res.json()["detail"]
    res = owner.post(f"{url}/approve", json={"allow_placeholder": True})
    assert res.status_code == 200, res.text
    version = res.json()["version"]
    assert version["locked"] and sorted(i["role"] for i in version["images"] if i["status"] == "active"
                                        and cast_store.is_sheet_role(i["role"])) == ["master", *sorted(PLACE_VIEWS)]
    for stage in ("options", "turnaround"):
        res = owner.post(f"{url}/sheet/estimate", json={"stage": stage})
        assert res.status_code == 409 and "locked" in res.json()["detail"]
    assert owner.post(url, json={"outfit": "lanterns strung overhead"}).status_code == 409


async def test_only_an_admin_reopens_and_relocks_a_place_sheet(studio):  # noqa: F811
    owner, admin = _client(studio, "owner"), _client(studio, "admin")
    place, url = await _locked_place(studio, owner)
    cid = place["character_id"]
    why = {"reason": "replace the pictures of this place"}
    for route in ("reopen-sheets", "relock-sheets", "cancel-reopen-sheets"):
        assert owner.post(f"{url}/{route}", json=why).status_code == 403
    locked = cast_store.get_version(cid, 1)
    res = admin.post(f"{url}/reopen-sheets", json=why)
    assert res.status_code == 200, res.text
    reopened = cast_store.get_version(cid, 1)
    assert reopened["sheet_reopen"] and reopened["lock_hash"] == locked["lock_hash"]
    old = {i["image_id"] for i in cast_store.locked_sheet(locked)}
    assert all(cast_store.get_image(i)["status"] == cast_store.ARCHIVED for i in old)
    assert owner.post(url, json={"outfit": "lanterns strung overhead"}).status_code == 409
    estimate = owner.post(f"{url}/sheet/estimate", json={"stage": "options", "source": "text"}).json()
    res = owner.post(f"{url}/sheet/generate", json={"stage": "options", "source": "text",
                                                    "approved_total_usd_micros": estimate["total_usd_micros"]})
    assert res.status_code == 200, res.text
    await _run_jobs(studio)
    version = owner.get(_base()).json()["places"][0]["versions"][0]
    option = next(i for i in version["images"] if i["role"] == cast_store.OPTION_ROLE and i["status"] == "active")
    assert owner.post(f"{url}/sheet/pick", json={"image_id": option["image_id"]}).status_code == 200
    res = admin.post(f"{url}/relock-sheets", json={**why, "allow_placeholder": True})
    assert res.status_code == 409 and res.json()["detail"] == (
        "The new sheet is not complete yet: medium view, detail view, other time view")
    estimate = owner.post(f"{url}/sheet/estimate", json={"stage": "turnaround"}).json()
    assert owner.post(f"{url}/sheet/generate", json={"stage": "turnaround", "approved_total_usd_micros":
                                                     estimate["total_usd_micros"]}).status_code == 200
    await _run_jobs(studio)
    res = admin.post(f"{url}/relock-sheets", json={**why, "allow_placeholder": True})
    assert res.status_code == 200, res.text
    relocked = cast_store.get_version(cid, 1)
    assert not relocked["sheet_reopen"] and {i["image_id"] for i in cast_store.locked_sheet(relocked)}.isdisjoint(old)
    assert cast_store.verify_lock(cid, 1) == []
    assert all(cast_store.get_image(i)["status"] == cast_store.ARCHIVED for i in old)


# ------------------------------------------------------------------------------------- shots


async def test_a_shot_names_the_outfit_a_character_wears(studio):  # noqa: F811
    owner = _client(studio, "owner")
    pip, moss = _create(owner, "Pip"), _create(owner, "Moss")
    _upload(owner, pip)
    _upload(owner, moss, data=image_bytes(seed=9))
    _add(owner, "outfit", "Gala suit", wearer_id=pip["character_id"])
    assert _upload_shots(owner, _shots(("A01", {}), ("A02", {}))).status_code == 200
    res = owner.post(f"{_base()}/shots", json={"shots": {"A01": [{"character": "pip", "outfit": "gala-suit"}, "moss"]}})
    assert res.status_code == 200, res.text
    stored = json.loads((episode_dir(EP) / "shots.json").read_text())
    assert stored["shots"][0]["cast"] == [{"character": "pip", "outfit": "gala-suit"}, "moss"]
    a01 = {s["shot_id"]: s for s in res.json()["shots"]["shots"]}["A01"]
    assert a01["refs"][0]["label"] == "lineup: Pip + Moss" and res.json()["shots"]["plan"]["errors"] == []
    assert a01["cast"][0] == {"character": "pip", "version": None, "outfit": "gala-suit"}
    assert any("Gala suit has no picture yet" in n for n in a01["notes"])
    for entry, detail in [({"character": "moss", "outfit": "gala-suit"}, "linked to another character; Moss cannot"),
                          ({"character": "pip", "outfit": "raincoat"}, "outfit 'raincoat' is not in this episode's"),
                          ({"character": "pip", "outfit_version": 2}, "needs an outfit")]:
        res = owner.post(f"{_base()}/shots", json={"shots": {"A02": [entry]}})
        assert res.status_code == 400 and detail in res.json()["detail"], res.text
    assert "cast" not in json.loads((episode_dir(EP) / "shots.json").read_text())["shots"][1]


async def test_the_shot_editor_picks_a_place_and_outfits(studio):  # noqa: F811
    owner = _client(studio, "owner")
    pip = _create(owner, "Pip")
    _upload(owner, pip)
    _add(owner, "place", "Harbour")
    _add(owner, "outfit", "Gala suit", wearer_id=pip["character_id"])
    assert _upload_shots(owner, _shots(("A01", {}), ("A02", {}))).status_code == 200
    base = f"/api/episodes/{EP}/shot-plan"
    view = owner.get(base).json()
    assert [(p["slug"], p["kind"], p["locked"], p["versions"]) for p in view["places"]] == [
        ("harbour", "place", False, [1])]
    assert [(o["slug"], o["wearer_id"]) for o in view["outfits"]] == [("gala-suit", pip["character_id"])]
    assert view["characters"][0]["character_id"] == pip["character_id"]
    res = owner.post(base, json={"shots": {"A01": {"place": "harbour",
                                                   "cast": [{"character": "pip", "outfit": "gala-suit"}]}}})
    assert res.status_code == 200, res.text
    a01 = res.json()["shots"][0]
    assert a01["place"] == "harbour" and a01["cast"] == [{"character": "pip", "outfit": "gala-suit"}]
    assert a01["errors"] == [] and a01["refs"] == ["Pip reference"]
    assert any("Harbour has no picture yet" in n for n in a01["notes"])
    path = episode_dir(EP) / "shots.json"
    shots = json.loads(path.read_text())
    shots["shots"][0]["place_version"] = 1
    path.write_text(json.dumps(shots))
    assert owner.get(base).json()["shots"][0]["place_version"] == 1
    res = owner.post(base, json={"shots": {"A01": {"place": ""}}})
    assert res.status_code == 200, res.text
    stored = json.loads(path.read_text())["shots"][0]
    assert "place" not in stored and "place_version" not in stored
    res = owner.post(base, json={"shots": {"A02": {"cast": [{"character": "pip", "outfit": "harbour"}]}}})
    assert res.status_code == 400 and "is a place, not an outfit" in res.json()["detail"]
    _create(owner, "Moss")
    res = owner.post(base, json={"shots": {"A02": {"cast": [{"character": "moss", "outfit": "gala-suit"}]}}})
    assert res.status_code == 400 and "Gala suit is linked to another character" in res.json()["detail"]
    assert "cast" not in json.loads(path.read_text())["shots"][1]
