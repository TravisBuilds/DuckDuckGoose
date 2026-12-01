"""The admin routes that replace the sheet pictures of a locked look (api/cast_routes.py reopen-sheets,
relock-sheets, cancel-reopen-sheets): admins only, a reason always, and the lock rules of
hfvg/cast_store.py behind them. While reopened, the sheet steps go through the normal estimate and
approval (dry placeholders here, no spend); the words and uploads stay refused."""

from __future__ import annotations

import pytest

from hfvg import cast_store
from tests.cast_helpers import complete_sheet, image_bytes
from tests.test_cast_api import _base, _client, _create, _running, _upload, studio  # noqa: F401  (fixture)

WHY = {"reason": "the locked words were revised; replace the sheet pictures on this same version"}


def _locked_pip(owner) -> tuple[dict, str]:
    pip = _create(owner)
    assert _upload(owner, pip).status_code == 200
    complete_sheet(cast_store.get_character(pip["character_id"]))
    url = f"{_base()}/{pip['character_id']}/versions/1"
    assert owner.post(f"{url}/approve", json={}).status_code == 200
    return pip, url


def _new_sheet(character_id: str) -> None:
    for i, role in enumerate(cast_store.SHEET_ROLES):
        size = (960, 640) if role == cast_store.HEAD_ROLE else (640, 960)
        cast_store.add_generated_image(character_id, 1, image_bytes(size=size, seed=400 + i), role=role,
                                       job_id=f"castsheet-{character_id}-v1-{role}-a2", placeholder=True,
                                       actor="tester")


async def test_only_an_admin_reopens_relocks_or_restores_the_sheet_pictures(studio):  # noqa: F811
    owner, other, admin = _client(studio, "owner"), _client(studio, "other"), _client(studio, "admin")
    pip, url = _locked_pip(owner)
    locked = cast_store.get_version(pip["character_id"], 1)
    for member in (owner, other):
        for route in ("reopen-sheets", "relock-sheets", "cancel-reopen-sheets"):
            res = member.post(f"{url}/{route}", json=WHY)
            assert res.status_code == 403, (route, res.text)
    after = cast_store.get_version(pip["character_id"], 1)
    assert (after["sheet_reopen"], after["lock_hash"]) == (False, locked["lock_hash"])
    assert not [r for r in cast_store.list_audit(character_id=pip["character_id"])
                if r["action"].startswith("version_sheet_")]
    # an admin needs a reason (400), a locked look (409) and a lock that verifies (409)
    for body in ({}, {"reason": ""}, {"reason": "   "}, None):
        res = admin.post(f"{url}/reopen-sheets", json=body) if body is not None else admin.post(f"{url}/reopen-sheets")
        assert res.status_code == 400 and res.json()["detail"] == "Reason is required", res.text
    moss = _create(owner, name="Moss")
    res = admin.post(f"{_base()}/{moss['character_id']}/versions/1/reopen-sheets", json=WHY)
    assert res.status_code == 409 and "not locked; change the sheet directly" in res.json()["detail"]
    head = next(i for i in locked["images"] if i["role"] == cast_store.HEAD_ROLE)
    path = cast_store.image_path(head)
    original = path.read_bytes()
    path.write_bytes(image_bytes(size=(960, 640), seed=999))
    res = admin.post(f"{url}/reopen-sheets", json=WHY)
    assert res.status_code == 409 and "cannot be reopened" in res.json()["detail"], res.text
    path.write_bytes(original)
    assert cast_store.get_version(pip["character_id"], 1)["sheet_reopen"] is False


async def test_behind_the_app_wide_guard_the_routes_refuse_a_caller_that_is_not_an_admin(studio, monkeypatch):  # noqa: F811
    """The routes check the caller themselves too: one opened to members by mistake still refuses them."""
    from api import cast_routes
    owner, admin = _client(studio, "owner"), _client(studio, "admin")
    pip, url = _locked_pip(owner)

    async def member(authorization, cookie):
        return "user-owner", "user-owner", False

    monkeypatch.setattr(cast_routes, "_actor", member)
    refusals = {"reopen-sheets": "Only an admin can reopen the sheets of a locked look",
                "relock-sheets": "Only an admin can lock the new sheets of a locked look",
                "cancel-reopen-sheets": "Only an admin can restore the archived sheets of a locked look"}
    answers = {route: admin.post(f"{url}/{route}", json=WHY) for route in refusals}
    assert {route: (r.status_code, r.json().get("detail")) for route, r in answers.items()} == {
        route: (403, refusal) for route, refusal in refusals.items()}
    assert cast_store.get_version(pip["character_id"], 1)["sheet_reopen"] is False


async def test_an_admin_replaces_the_sheet_pictures_through_the_normal_sheet_steps(studio):  # noqa: F811
    owner, admin = _client(studio, "owner"), _client(studio, "admin")
    pip, url = _locked_pip(owner)
    cid = pip["character_id"]
    locked = cast_store.get_version(cid, 1)
    assert owner.post(f"{url}/sheet/estimate", json={"stage": "options", "source": "text"}).status_code == 409
    _running(studio)
    res = admin.post(f"{url}/reopen-sheets", json=WHY)
    assert res.status_code == 200, res.text
    version = res.json()["version"]
    assert (version["locked"], version["sheet_reopen"], version["lock_hash"]) == (True, True, locked["lock_hash"])
    shown = res.json()["character"]["versions"][0]
    assert [i["role"] for i in shown["images"]] == [cast_store.UPLOAD_ROLE]
    assert [i["role"] for i in shown["archived_images"]] == list(cast_store.IDENTITY_ORDER)
    assert all(i["url"].startswith("/api/cast/images/") for i in shown["archived_images"])
    view = owner.get(_base()).json()["characters"][0]["versions"][0]
    assert (view["sheet_reopen"], len(view["archived_images"])) == (True, 6)
    # the sheet steps open for whoever may change the cast, through the estimate and the approval
    estimate = owner.post(f"{url}/sheet/estimate", json={"stage": "options", "source": "text"})
    assert estimate.status_code == 200 and estimate.json()["dry_run"] is True, estimate.text
    res = owner.post(f"{url}/sheet/generate", json={"stage": "options", "source": "text",
                                                    "approved_total_usd_micros": estimate.json()["total_usd_micros"]})
    assert res.status_code == 200, res.text
    studio.temporal_client.start_workflow.assert_called_once()
    # the words and the uploads stay locked, and the first-time approval stays refused
    assert owner.post(url, json={"outfit": "a new coat"}).status_code == 409
    assert _upload(owner, pip, data=image_bytes(seed=31)).status_code == 409
    assert owner.post(f"{url}/approve", json={}).status_code == 409
    # an admin locks the new sheet when it is complete
    for job in cast_store.get_version(cid, 1)["sheet_jobs"]:
        cast_store.update_sheet_job(job["job_id"], status="failed", error="test")
    res = admin.post(f"{url}/relock-sheets", json={"reason": "new sheet approved"})
    assert res.status_code == 409 and "not complete yet" in res.json()["detail"], res.text
    _new_sheet(cid)
    res = admin.post(f"{url}/relock-sheets", json={"reason": "new sheet approved"})
    assert res.status_code == 409 and "placeholder" in res.json()["detail"], res.text
    assert admin.post(f"{url}/relock-sheets", json={"allow_placeholder": True}).status_code == 400
    res = admin.post(f"{url}/relock-sheets", json={"reason": "new sheet approved", "allow_placeholder": True})
    assert res.status_code == 200, res.text
    relocked = res.json()["version"]
    assert (relocked["locked"], relocked["sheet_reopen"], relocked["locked_description"]) == (
        True, False, locked["locked_description"])
    assert relocked["lock_hash"] != locked["lock_hash"] and cast_store.verify_lock(cid, 1) == []
    assert res.json()["character"]["versions"][0]["archived_images"] == []


async def test_placeholders_are_relocked_only_in_dry_run_mode(studio, monkeypatch):  # noqa: F811
    owner, admin = _client(studio, "owner"), _client(studio, "admin")
    pip, url = _locked_pip(owner)
    assert admin.post(f"{url}/reopen-sheets", json=WHY).status_code == 200
    _new_sheet(pip["character_id"])
    monkeypatch.setenv("DRY_RUN", "false")
    res = admin.post(f"{url}/relock-sheets", json={"reason": "r", "allow_placeholder": True})
    assert res.status_code == 409 and "only in dry-run mode" in res.json()["detail"]
    assert cast_store.get_version(pip["character_id"], 1)["sheet_reopen"] is True


async def test_an_admin_puts_the_archived_pictures_back(studio):  # noqa: F811
    owner, admin = _client(studio, "owner"), _client(studio, "admin")
    pip, url = _locked_pip(owner)
    locked = cast_store.get_version(pip["character_id"], 1)
    assert admin.post(f"{url}/cancel-reopen-sheets", json=WHY).status_code == 409
    assert admin.post(f"{url}/reopen-sheets", json=WHY).status_code == 200
    assert admin.post(f"{url}/cancel-reopen-sheets", json={}).status_code == 400
    res = admin.post(f"{url}/cancel-reopen-sheets", json={"reason": "keep the first sheet"})
    assert res.status_code == 200, res.text
    version = res.json()["version"]
    assert (version["sheet_reopen"], version["lock_hash"]) == (False, locked["lock_hash"])
    assert len([i for i in res.json()["character"]["versions"][0]["images"]
                if i["role"] in cast_store.SHEET_ROLES]) == 6


@pytest.mark.parametrize("route", ["reopen-sheets", "relock-sheets", "cancel-reopen-sheets"])
async def test_the_sheet_admin_routes_are_admin_only_in_the_app_wide_guard(studio, route):  # noqa: F811
    path = f"/api/episodes/{{episode_id}}/cast/{{character_id}}/versions/{{version}}/{route}"
    [endpoint] = [r.endpoint for r in studio.app.routes if getattr(r, "path", None) == path]
    assert getattr(endpoint, "allow_members", False) is False
