"""Per-episode budget and retry limits (docs/EPISODE-LIMITS.md).

One episode can run under its own episode cap, stop percent, review round cap, still retries per shot,
paid retries per shot per round and Higgsfield line caps while every other episode keeps the env
defaults ($60 / 80% / $10 / 1 / 1). The setting is episode data in the studio DB, set by an admin (API
or CLI) with a reason, and shown with its source in the API, the run report and the budget card. The
episode ids here are arbitrary: no code names an episode. The GC.01 balance gate and the G1 estimates
guard stay server-wide.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import aiosqlite
import pytest
from temporalio.exceptions import ApplicationError

from hfvg.budget import (
    DEFAULT_LINE_CAPS_USD_MICROS,
    REVISION_LINE,
    ROUND_G2_STILLS,
    ROUND_G3_CLIPS,
    BudgetLedger,
    EpisodeLimitsError,
    RoundBudgetError,
)
from hfvg.episode_limits import EpisodeLimits, apply_limit_changes

ROOT = Path(__file__).resolve().parents[1]
OWN, OTHER = "ep90", "ep91"
WHY = "approved by the producer for a longer episode"
LIMIT_ENV = ("EPISODE_CAP_USD", "EPISODE_STOP_PERCENT", "ROUND_CAP_USD", "MAX_SHOT_RETRIES",
             "MAX_PAID_RETRIES_PER_SHOT_PER_ROUND", "GC01_HEADROOM_USD", "REVISION_RESERVE_USD")
# the limits an episode that needs more than the defaults might get
BIG = {"episode_cap_usd": "160.00", "stop_percent": 94, "round_cap_usd": "25.00", "max_shot_retries": 4,
       "max_paid_retries_per_shot_per_round": 4, "line_caps_usd": {"L1_refs": "8.00", "L4_video": "118.40"}}


@pytest.fixture
def server_defaults(monkeypatch, tmp_path):
    """The env defaults ($60 cap, 80% stop, $10 round cap, 1 retry each) and the neutral gate policy."""
    for name in LIMIT_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HFVG_GATE_POLICY", str(ROOT / "examples" / "neutral" / "HARNESS-GATES.json"))
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "studio.db"))
    return str(tmp_path / "studio.db")


@pytest.fixture
def ledger(server_defaults):
    return BudgetLedger(server_defaults)


async def _lines(db_path: str, episode_id: str) -> dict[str, tuple[int, int]]:
    async with aiosqlite.connect(db_path) as db:
        rows = await (await db.execute(
            "SELECT line_name, cap_usd_micros, stop_usd_micros FROM budget_lines WHERE episode_id = ?",
            (episode_id,))).fetchall()
    return {name: (cap, stop) for name, cap, stop in rows}


# A surviving mutation must fail on an assertion (redgreen), not on "DID NOT RAISE" or on the
# ledger's own error: refusals are compared as text, and a call that must go through asserts it did.
REFUSED = (ValueError, ApplicationError)


async def _refusal(call, error: type[Exception] = ValueError) -> str:
    """The text of the ``error`` a refused call raises ("" when it went through)."""
    try:
        await call
    except error as e:
        return str(e)
    return ""


async def _accepted(call):
    """The result of a call that must go through."""
    try:
        return await call
    except REFUSED as e:
        raise AssertionError(f"refused: {e}") from e


def _invalid(set_limits: dict, clear: tuple | list = ()) -> str:
    """Why a change to the setting is refused: the EpisodeLimitsError text, or the type and text of
    any other error (a crash is not a refusal); "" when the change is taken."""
    try:
        apply_limit_changes(None, set_limits, clear, reserved_lines=(REVISION_LINE,))
    except EpisodeLimitsError as e:
        return str(e)
    except Exception as e:  # noqa: BLE001
        return f"{type(e).__name__}: {e}"
    return ""


# ------------------------------------------------------------------ the setting itself

def test_settings_are_validated_and_unknown_names_refused():
    limits = apply_limit_changes(None, {"episode_cap_usd": "160", "stop_percent": "94", "max_shot_retries": 0,
                                        "line_caps_usd": {"L4_video": "118.40"}})
    assert limits == EpisodeLimits(episode_cap_usd_micros=160_000_000, stop_percent=94, max_shot_retries=0,
                                   line_caps_usd_micros={"L4_video": 118_400_000})
    assert limits.public() == {"episode_cap_usd": "160.00", "stop_percent": 94, "max_shot_retries": 0,
                               "line_caps_usd": {"L4_video": "118.40"}}
    bad = [
        ({"episode_cap_usd": "0"}, "more than 0 USD"),
        ({"episode_cap_usd": "-5"}, "USD amount"),
        ({"episode_cap_usd": 60.5}, "USD amount"),
        ({"round_cap_usd": "ten"}, "USD amount"),
        ({"stop_percent": 0}, "from 1 to 100"),
        ({"stop_percent": 101}, "from 1 to 100"),
        ({"stop_percent": True}, "from 1 to 100"),
        ({"max_shot_retries": 21}, "from 0 to 20"),
        ({"max_paid_retries_per_shot_per_round": -1}, "from 0 to 20"),
        ({"line_caps_usd": {}}, "line name -> USD"),
        ({"line_caps_usd": {"qc_judges": "5.00"}}, "not a Higgsfield budget line"),
        ({"line_caps_usd": {REVISION_LINE: "5.00"}}, "not a Higgsfield budget line"),
        ({"line_caps_usd": {"L4_video": "0"}}, "more than 0 USD"),
        # server-wide rules are not episode settings
        ({"gc01_headroom_usd": "0"}, "unknown limit"),
        ({"override_unavailable_estimates": True}, "unknown limit"),
        ({"balance_max_age_hours": 1000}, "unknown limit"),
    ]
    for setting, message in bad:
        assert message in _invalid(setting), setting
    assert "both set and cleared" in _invalid({"stop_percent": 90}, ["stop_percent"])
    assert "unknown limit" in _invalid({}, ["episode_cap"])


def test_line_caps_merge_per_line_and_clear_one_or_all():
    limits = apply_limit_changes(None, {"line_caps_usd": {"L1_refs": "8.00", "L4_video": "118.40"}})
    limits = apply_limit_changes(limits, {"line_caps_usd": {"L4_video": None, "L2_drafts": "9.00"}})
    assert limits.line_caps_usd_micros == {"L1_refs": 8_000_000, "L2_drafts": 9_000_000}
    assert apply_limit_changes(limits, {}, ["line_caps_usd"]).is_empty()


# ------------------------------------------------------------------ what the ledger enforces

async def test_an_episode_without_its_own_limits_runs_under_the_env_defaults(ledger):
    described = await ledger.get_episode_limits(OTHER)
    assert {name: (v["value"], v["source"]) for name, v in described["limits"].items()} == {
        "episode_cap_usd": ("60.00", "server"), "stop_percent": (80, "server"), "round_cap_usd": ("10.00", "server"),
        "max_shot_retries": (1, "server"), "max_paid_retries_per_shot_per_round": (1, "server")}
    assert described["episode_stop_usd"] == "48.00" and described["round_stop_usd"] == "8.00"
    assert {line: c["source"] for line, c in described["line_caps_usd"].items()} == {
        line: "default" for line in DEFAULT_LINE_CAPS_USD_MICROS}
    assert described["episode_setting"] is None and await ledger.episode_limits(OTHER) is None
    settings = await ledger.episode_settings(OTHER)
    assert (settings.episode_cap_usd_micros, settings.stop_percent, settings.round_cap_usd_micros,
            settings.max_shot_retries, settings.max_paid_retries_per_shot_per_round) == (60_000_000, 80, 10_000_000, 1, 1)


async def test_one_episodes_own_limits_leave_every_other_episode_on_the_defaults(ledger, server_defaults):
    result = await _accepted(ledger.set_episode_limits(OWN, set_limits=BIG, reason=WHY, set_by="admin"))
    assert result["changed"] and result["after"] == BIG
    await ledger.init_episode_budget(OWN)
    await ledger.init_episode_budget(OTHER)

    own = await ledger.get_episode_summary(OWN)
    assert (own["episode_cap"], own["episode_stop"], own["stop_percent"], own["round_cap"], own["round_stop"]) == (
        160_000_000, 150_400_000, 94, 25_000_000, 23_500_000)
    assert {n: v["source"] for n, v in own["limits"]["limits"].items()} == dict.fromkeys(own["limits"]["limits"], "episode")
    assert own["limits"]["limits"]["episode_cap_usd"] == {"value": "160.00", "source": "episode", "server_default": "60.00"}
    lines = await _lines(server_defaults, OWN)
    assert lines["L4_video"] == (118_400_000, 111_296_000) and lines["L1_refs"] == (8_000_000, 7_520_000)
    assert lines["L2_drafts"] == (8_000_000, 7_520_000), "a line the episode does not set: default cap, its stop percent"

    other = await ledger.get_episode_summary(OTHER)
    assert (other["episode_cap"], other["episode_stop"], other["stop_percent"], other["round_cap"]) == (
        60_000_000, 48_000_000, 80, 10_000_000)
    assert {v["source"] for v in other["limits"]["limits"].values()} == {"server"}
    assert await _lines(server_defaults, OTHER) == {
        **{line: (cap, cap * 80 // 100) for line, cap in DEFAULT_LINE_CAPS_USD_MICROS.items()},
        REVISION_LINE: (10_000_000, 10_000_000)}


async def test_the_episode_cap_and_stop_are_the_episodes_own_when_reserving(ledger):
    await ledger.set_episode_limits(OWN, set_limits={"episode_cap_usd": "100.00", "stop_percent": 90,
                                                     "line_caps_usd": {"L4_video": "60.00"}}, reason=WHY, set_by="admin")
    for ep in (OWN, OTHER):
        await ledger.init_episode_budget(ep)
    # $50 of clips: past the server's episode stop ($48 of $60), within this episode's ($90 of $100)
    assert await ledger.reserve(OWN, "L4_video", 50_000_000, "clips") is True
    assert await ledger.reserve(OWN, "L4_video", 5_000_000, "clips") is False  # its line stop: $54 of $60
    # the other episode keeps the default video line (cap $16, stop $12.80)
    assert await ledger.reserve(OTHER, "L4_video", 12_000_000, "clips") is True
    assert await ledger.reserve(OTHER, "L4_video", 1_000_000, "clips") is False
    summary = await ledger.get_episode_summary(OWN)
    assert summary["episode_total"] == 50_000_000 and not summary["episode_at_stop"]
    assert (await ledger.get_episode_summary(OTHER))["episode_stop"] == 48_000_000


async def test_an_episode_cap_below_the_server_default_is_enforced(ledger):
    """A $30 episode: its Higgsfield lines fill the cap, so audio on top passes it (the server's $60
    would still take it)."""
    await ledger.set_episode_limits(OWN, set_limits={"episode_cap_usd": "30.00", "stop_percent": 100,
                                                     "line_caps_usd": {"L3_final_stills": "2.00"}},
                                    reason="a short episode", set_by="admin")
    await ledger.init_episode_budget(OWN)
    for line, usd in (("L4_video", 16), ("L2_drafts", 8), ("L1_refs", 4), ("L3_final_stills", 2)):
        assert await ledger.reserve(OWN, line, usd * 1_000_000, line) is True
    await ledger.ensure_audio_line(OWN, "el_vo_takes")
    with pytest.raises(ValueError, match="would exceed episode cap"):
        await ledger.reserve(OWN, "el_vo_takes", 1_000_000, "voice-over")


async def test_the_balance_gate_still_applies_to_an_episode_with_its_own_cap(ledger):
    await ledger.set_episode_limits(OWN, set_limits={"episode_cap_usd": "500.00", "stop_percent": 100,
                                                     "line_caps_usd": {"L4_video": "400.00"}}, reason=WHY, set_by="admin")
    await ledger.init_episode_budget(OWN)
    # live: no recorded balance -> refused, whatever the episode's own cap
    with pytest.raises(ValueError, match="no manual Higgsfield balance recorded"):
        await ledger.reserve(OWN, "L4_video", 1_000_000, "clips", require_balance=True)
    # a $20 balance with the $5 GC.01 headroom: $16 would leave $4 -> refused; $15 is fine
    await ledger.set_manual_balance(20_000_000, set_by="test", note="account page")
    with pytest.raises(ValueError, match="GC.01 headroom"):
        await ledger.reserve(OWN, "L4_video", 16_000_000, "clips", require_balance=True)
    assert await ledger.reserve(OWN, "L4_video", 15_000_000, "clips", require_balance=True) is True
    described = await ledger.get_episode_limits(OWN)
    assert "gc01_headroom_usd" not in described["limits"]


async def test_round_caps_and_paid_retries_per_shot_are_the_episodes_own(ledger):
    await ledger.set_episode_limits(OWN, set_limits={"round_cap_usd": "25.00", "stop_percent": 94,
                                                     "max_paid_retries_per_shot_per_round": 3},
                                    reason=WHY, set_by="admin")
    for ep in (OWN, OTHER):
        await ledger.init_episode_budget(ep)
    # a $9 clip retry: over the server round stop ($8 of $10), within the episode's ($23.50 of $25)
    assert "80% stop" in await _refusal(ledger.authorize_round_spend(
        OTHER, ROUND_G3_CLIPS, "A01", "clip-a-c1", 9_000_000, retry_key="c1"), RoundBudgetError)
    await _accepted(ledger.authorize_round_spend(OWN, ROUND_G3_CLIPS, "A01", "clip-a-c1", 9_000_000, retry_key="c1"))
    # paid retries per shot: the server allows one, this episode three
    await _accepted(ledger.authorize_round_spend(OTHER, ROUND_G2_STILLS, "A01", "still-b-r1", 1_000_000, retry_key="r1"))
    assert "max 1 per shot per round" in await _refusal(ledger.authorize_round_spend(
        OTHER, ROUND_G2_STILLS, "A01", "still-b-r2", 1_000_000, retry_key="r2"), RoundBudgetError)
    for n in (1, 2, 3):
        await _accepted(ledger.authorize_round_spend(
            OWN, ROUND_G2_STILLS, "A01", f"still-a-r{n}", 1_000_000, retry_key=f"r{n}"))
    assert "max 3 per shot per round" in await _refusal(ledger.authorize_round_spend(
        OWN, ROUND_G2_STILLS, "A01", "still-a-r4", 1_000_000, retry_key="r4"), RoundBudgetError)
    status = await ledger.get_round_status(OWN)
    assert (status["round_cap_usd_micros"], status["round_stop_usd_micros"],
            status["max_paid_retries_per_shot_per_round"]) == (25_000_000, 23_500_000, 3)
    assert status["rounds"][ROUND_G3_CLIPS]["stop_usd_micros"] == 23_500_000


async def test_setting_limits_moves_the_existing_lines_and_logs_the_change(ledger, server_defaults):
    await ledger.init_episode_budget(OWN)
    assert (await _lines(server_defaults, OWN))["L4_video"] == (16_000_000, 12_800_000)
    result = await ledger.set_episode_limits(
        OWN, set_limits={"episode_cap_usd": "100.00", "line_caps_usd": {"L4_video": "40.00"}},
        reason=WHY, set_by="admin")
    assert [c["line"] for c in result["lines"]["changed"]] == ["L4_video"]
    assert (await _lines(server_defaults, OWN))["L4_video"] == (40_000_000, 32_000_000)
    async with aiosqlite.connect(server_defaults) as db:
        syncs = await (await db.execute(
            "SELECT reason FROM budget_transactions WHERE episode_id = ? AND txn_type = 'cap_sync'", (OWN,))).fetchall()
    assert syncs and all(WHY in r for (r,) in syncs)

    # the stop percent moves every line's stop
    await ledger.set_episode_limits(OWN, set_limits={"stop_percent": 90}, reason="raise the stop", set_by="cli")
    lines = await _lines(server_defaults, OWN)
    assert lines["L4_video"] == (40_000_000, 36_000_000) and lines["L1_refs"] == (4_000_000, 3_600_000)

    described = await ledger.get_episode_limits(OWN, history=True)
    assert described["episode_setting"] == {"episode_cap_usd": "100.00", "stop_percent": 90,
                                            "line_caps_usd": {"L4_video": "40.00"}}
    assert described["episode_setting_info"]["reason"] == "raise the stop"
    assert [(c["before"], c["after"], c["set_by"]) for c in described["changes"]] == [
        ({}, {"episode_cap_usd": "100.00", "line_caps_usd": {"L4_video": "40.00"}}, "admin"),
        ({"episode_cap_usd": "100.00", "line_caps_usd": {"L4_video": "40.00"}},
         {"episode_cap_usd": "100.00", "stop_percent": 90, "line_caps_usd": {"L4_video": "40.00"}}, "cli")]


async def test_limits_that_the_lines_cannot_take_are_refused_and_nothing_is_written(ledger, server_defaults):
    await ledger.set_episode_limits(OWN, set_limits={"episode_cap_usd": "100.00", "line_caps_usd": {"L4_video": "40.00"}},
                                    reason=WHY, set_by="admin")
    await ledger.init_episode_budget(OWN)
    assert await ledger.reserve(OWN, "L4_video", 20_000_000, "clips")
    before_lines = await _lines(server_defaults, OWN)
    before = await ledger.get_episode_limits(OWN, history=True)
    # below what the line holds
    assert "L4_video" in await _refusal(ledger.set_episode_limits(
        OWN, set_limits={"line_caps_usd": {"L4_video": "10.00"}}, reason=WHY, set_by="admin"))
    # line caps over the episode stop: $4 + $8 + $16 + $40 = $68 > 80% of $80
    assert "exceeds episode stop" in await _refusal(ledger.set_episode_limits(
        OWN, set_limits={"episode_cap_usd": "80.00"}, reason=WHY, set_by="admin"))
    # no reason
    assert "reason" in await _refusal(ledger.set_episode_limits(
        OWN, set_limits={"stop_percent": 90}, reason=" ", set_by="admin"), EpisodeLimitsError)
    assert await _lines(server_defaults, OWN) == before_lines
    assert await ledger.get_episode_limits(OWN, history=True) == before


async def test_an_episode_with_no_lines_yet_is_checked_but_has_nothing_to_move(ledger, server_defaults):
    assert "exceeds episode stop" in await _refusal(ledger.set_episode_limits(
        OWN, set_limits={"line_caps_usd": {"L4_video": "30.00"}}, reason=WHY, set_by="admin"))  # $58 > $48
    result = await _accepted(ledger.set_episode_limits(
        OWN, set_limits={"line_caps_usd": {"L4_video": "30.00"}, "episode_cap_usd": "80.00"}, reason=WHY, set_by="admin"))
    assert result["lines"] == {"changed": [], "skipped": [], "unchanged": []}
    assert await _lines(server_defaults, OWN) == {}


async def test_dry_run_reports_and_writes_nothing(ledger, server_defaults):
    await ledger.init_episode_budget(OWN)
    result = await ledger.set_episode_limits(OWN, set_limits={"episode_cap_usd": "100.00", "line_caps_usd": {"L4_video": "40.00"}},
                                             reason=WHY, set_by="admin", dry_run=True)
    assert result["dry_run"] and result["changed"] and result["limits"]["episode_cap_usd"]["value"] == "100.00"
    assert [c["line"] for c in result["lines"]["changed"]] == ["L4_video"]
    assert await ledger.episode_limits(OWN) is None
    assert (await _lines(server_defaults, OWN))["L4_video"] == (16_000_000, 12_800_000)
    assert (await ledger.get_episode_limits(OWN, history=True))["changes"] == []


async def test_clearing_puts_the_episode_back_on_the_defaults(ledger, server_defaults):
    await ledger.set_episode_limits(OWN, set_limits={"episode_cap_usd": "100.00", "max_shot_retries": 3},
                                    reason=WHY, set_by="admin")
    await ledger.set_episode_limits(OWN, clear=["max_shot_retries"], reason="back to one", set_by="admin")
    assert (await ledger.episode_limits(OWN)).public() == {"episode_cap_usd": "100.00"}
    assert (await ledger.episode_settings(OWN)).max_shot_retries == 1
    await ledger.set_episode_limits(OWN, clear=["episode_cap_usd"], reason="back to the defaults", set_by="admin")
    assert await ledger.episode_limits(OWN) is None
    described = await ledger.get_episode_limits(OWN, history=True)
    assert {v["source"] for v in described["limits"].values()} == {"server"}
    assert [c["after"] for c in described["changes"]] == [
        {"episode_cap_usd": "100.00", "max_shot_retries": 3}, {"episode_cap_usd": "100.00"}, {}]


async def test_a_ledger_made_before_episode_limits_reads_none(tmp_path, monkeypatch):
    """An existing studio DB has no episode_limits table until init_db runs: no limits, not an error."""
    for name in LIMIT_ENV:
        monkeypatch.delenv(name, raising=False)
    db_path = str(tmp_path / "old.db")
    async with aiosqlite.connect(db_path) as db:
        await db.execute("CREATE TABLE budget_lines (line_id TEXT PRIMARY KEY)")
        await db.commit()
    ledger = BudgetLedger(db_path)
    assert await ledger.episode_limits(OWN) is None
    assert (await ledger.episode_settings(OWN)).episode_cap_usd_micros == 60_000_000


# ------------------------------------------------------------------ preflight, moderation, GAP-73 lift, judges

async def test_preflight_checks_the_episodes_own_line_caps_against_its_own_stop(server_defaults, tmp_path, monkeypatch):
    from tests.test_preflight_line_caps import _budget_problems, _run_preflight

    ledger = BudgetLedger(str(tmp_path / "test.db"))
    await ledger.set_episode_limits(OWN, set_limits={"line_caps_usd": {"L4_video": "118.40"}, "episode_cap_usd": "160.00",
                                                     "stop_percent": 94}, reason=WHY, set_by="admin")
    assert _budget_problems(await _run_preflight(tmp_path, monkeypatch, OWN)) == []
    # line caps an episode got while the server cap was $200, without a cap of its own: once the env is
    # back on $60 its $146.40 of lines is over the server cap and stop
    monkeypatch.setenv("EPISODE_CAP_USD", "200.00")
    await ledger.set_episode_limits(OTHER, set_limits={"line_caps_usd": {"L4_video": "118.40"}}, reason=WHY,
                                    set_by="admin")
    monkeypatch.delenv("EPISODE_CAP_USD")
    problems = _budget_problems(await _run_preflight(tmp_path, monkeypatch, OTHER))
    assert len(problems) == 2 and "146.40" in problems[0] and "60.00" in problems[0] and "48.00" in problems[1]


async def test_moderation_retries_use_the_episodes_own_paid_retry_limit(ledger, server_defaults):
    from hfvg.activities.moderation_recovery import _budget_check

    await ledger.init_episode_budget(OWN)
    request = {"episode_id": OWN, "shot_id": "A01", "kind": "still", "db_path": server_defaults, "paid_retries_used": 1}
    assert "max 1 per shot per round" in await _budget_check(request, 2, 100_000)
    await ledger.set_episode_limits(OWN, set_limits={"max_paid_retries_per_shot_per_round": 2}, reason=WHY, set_by="admin")
    assert await _budget_check(request, 2, 100_000) is None
    assert "max 2 per shot per round" in await _budget_check({**request, "paid_retries_used": 2}, 3, 100_000)


async def test_a_granted_recompose_clip_gets_one_slot_over_the_episodes_own_limit(ledger, server_defaults):
    """GAP-73: the workflow sizes the lift from its worker's default (here 1 + 1 = 2); an episode whose own
    limit is 3 gets 4 for that clip, not 3."""
    from temporalio.testing import ActivityEnvironment

    from hfvg.activities.studio_generation import check_round_budget_activity

    await ledger.set_episode_limits(OWN, set_limits={"max_paid_retries_per_shot_per_round": 3}, reason=WHY,
                                    set_by="admin")
    await ledger.init_episode_budget(OWN)
    for n in (1, 2, 3):
        await _accepted(ledger.authorize_round_spend(OWN, ROUND_G3_CLIPS, "A01", f"clip-a-c{n}", 100_000, retry_key=f"c{n}"))
    run = ActivityEnvironment().run
    assert "max 3 per shot per round" in await _refusal(
        run(check_round_budget_activity, OWN, ROUND_G3_CLIPS, "A01", "clip-a-v3", "kling", 5.0, "rc3"), Exception)
    result = await _accepted(
        run(check_round_budget_activity, OWN, ROUND_G3_CLIPS, "A01", "clip-a-v3", "kling", 5.0, "rc3", None, 2))
    assert result["authorized"] and result["dry_check"]


async def test_the_qc_judge_line_is_sized_with_the_episodes_stop_percent(ledger, monkeypatch):
    from hfvg.qc import judge_budget, judges

    seen = []

    def sized(episode_id, model, percent):
        seen.append((episode_id, percent))
        return 1_000_000
    monkeypatch.setattr(judge_budget, "episode_line_cap_usd_micros", sized)
    await ledger.set_episode_limits(OWN, set_limits={"stop_percent": 94}, reason=WHY, set_by="admin")
    assert await judges._new_line_cap(ledger, OWN, judges.LINE_CAP_AUTO, "judge-model") == 1_000_000
    await judges._new_line_cap(ledger, OTHER, judges.LINE_CAP_AUTO, "judge-model")
    assert seen == [(OWN, 94), (OTHER, 80)]


# ------------------------------------------------------------------ run report

async def test_the_run_report_shows_the_limits_and_where_each_comes_from(ledger, server_defaults, tmp_path, monkeypatch):
    from temporalio.testing import ActivityEnvironment

    from hfvg.activities.run_report import generate_run_report

    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    await ledger.set_episode_limits(OWN, set_limits=BIG, reason=WHY, set_by="admin")
    await ledger.init_episode_budget(OWN)
    paths = await ActivityEnvironment().run(
        generate_run_report, OWN, False, "2026-12-01T10:00:00", "2026-12-01T11:00:00", None, None, False, 1, [],
        "complete", None, {"clip_retries": {"A01": 3}, "max_paid_retries_per_shot_per_round": 1})
    report = json.loads(Path(paths["json_path"]).read_text())
    assert report["rounds"]["max_paid_retries_per_shot_per_round"] == 4, "the episode's limit, not the worker's"
    assert (report["rounds"]["round_cap"], report["rounds"]["round_stop"]) == (25_000_000, 23_500_000)
    assert report["rounds"]["clip_retries"] == {"A01": 3}
    assert report["budget_usd"]["episode_cap"] == 160_000_000
    assert report["limits"] is not None, "the limits the episode ran under"
    assert report["limits"]["limits"]["stop_percent"] == {"value": 94, "source": "episode", "server_default": 80}
    assert report["limits"]["line_caps_usd"]["L4_video"]["source"] == "episode"
    md = Path(paths["md_path"]).read_text()
    assert "## Limits" in md
    assert "- episode_cap_usd: 160.00 (this episode's own setting; server default 60.00)" in md
    assert "- max_paid_retries_per_shot_per_round: 4 (this episode's own setting; server default 1)" in md
    assert "L4_video 118.40 (this episode's own setting)" in md and "L2_drafts 8.00 (default)" in md
    assert "max paid retries per shot per round: 4" in md

    other = await ActivityEnvironment().run(
        generate_run_report, OTHER, False, "2026-12-01T10:00:00", "2026-12-01T11:00:00", None, None, False, 1, [])
    md = Path(other["md_path"]).read_text()
    assert "- episode_cap_usd: 60.00 (server default)" in md and "own setting" not in md


# ------------------------------------------------------------------ API

SECRET = "test-secret-episode-limits-0123456789abcdef"


@pytest.fixture
def api(server_defaults, monkeypatch):
    from fastapi.testclient import TestClient

    import api.main as api_main
    from hfvg.studio_db import init_studio_db

    asyncio.run(init_studio_db(server_defaults))
    monkeypatch.setattr(api_main, "DATABASE_PATH", server_defaults)
    monkeypatch.setenv("ADMIN_SECRET", SECRET)
    return api_main, TestClient(api_main.app, headers={"Authorization": f"Bearer {SECRET}"})


def test_admins_set_and_everyone_reads_an_episodes_limits(api):
    api_main, c = api
    r = c.get(f"/api/budget/{OWN}/limits")
    assert r.status_code == 200 and {v["source"] for v in r.json()["limits"].values()} == {"server"}, r.text
    r = c.post(f"/api/budget/{OWN}/limits", json={"limits": BIG, "reason": WHY, "dry_run": True})
    assert r.status_code == 200 and r.json()["dry_run"] and r.json()["changed"], r.text
    assert c.get(f"/api/budget/{OWN}/limits").json()["episode_setting"] is None
    r = c.post(f"/api/budget/{OWN}/limits", json={"limits": BIG, "reason": WHY})
    assert r.status_code == 200, r.text
    assert r.json()["limits"]["episode_cap_usd"] == {"value": "160.00", "source": "episode", "server_default": "60.00"}
    shown = c.get(f"/api/budget/{OWN}/limits", params={"history": "true"}).json()
    assert shown["episode_setting"]["max_shot_retries"] == 4 and len(shown["changes"]) == 1
    assert shown["episode_setting_info"]["set_by"] == "admin"
    budget = c.get(f"/api/episodes/{OWN}/budget").json()
    assert budget["stop_percent"] == 94 and budget["episode_cap_usd"] == "160.00" and budget["episode_stop_usd"] == "150.40"
    assert budget["limits"]["limits"]["round_cap_usd"]["source"] == "episode"
    assert c.get(f"/api/episodes/{OTHER}/budget").json()["stop_percent"] == 80

    async def audit():
        async with aiosqlite.connect(api_main.DATABASE_PATH) as db:
            return await (await db.execute(
                "SELECT details FROM audit_log WHERE episode_id = ? AND action = 'episode_limits'", (OWN,))).fetchall()
    [(details,)] = asyncio.run(audit())
    assert json.loads(details)["reason"] == WHY and json.loads(details)["after"]["stop_percent"] == 94


def test_bad_or_refused_limits_are_422_or_409(api):
    _api_main, c = api
    r = c.post(f"/api/budget/{OWN}/limits", json={"limits": {"stop_percent": 0}, "reason": WHY})
    assert r.status_code == 422 and "from 1 to 100" in r.json()["detail"], r.text
    r = c.post(f"/api/budget/{OWN}/limits", json={"limits": {"gc01_headroom_usd": "0"}, "reason": WHY})
    assert r.status_code == 422 and "unknown limit" in r.json()["detail"], r.text
    r = c.post(f"/api/budget/{OWN}/limits", json={"limits": {"line_caps_usd": {"L4_video": "100.00"}}, "reason": WHY})
    assert r.status_code == 409 and "exceeds episode stop" in r.json()["detail"], r.text
    assert c.post(f"/api/budget/{OWN}/limits", json={"limits": {"stop_percent": 90}}).status_code == 422  # no reason
    assert c.post("/api/budget/ep90x!/limits", json={"limits": {}, "reason": WHY}).status_code in (400, 404)
    assert c.get(f"/api/budget/{OWN}/limits").json()["episode_setting"] is None


def test_changing_limits_is_admin_only_and_reading_them_is_not(api):
    api_main = api[0]
    routes = {(m, r.path): r.endpoint for r in api_main.app.routes if getattr(r, "path", "").endswith("/limits")
              for m in getattr(r, "methods", ())}
    assert getattr(routes[("POST", "/api/budget/{episode_id}/limits")], "allow_members", False) is False
    assert getattr(routes[("GET", "/api/budget/{episode_id}/limits")], "allow_members", False) is True
    from fastapi.testclient import TestClient
    anonymous = TestClient(api_main.app)
    r = anonymous.post(f"/api/budget/{OWN}/limits", json={"limits": {"stop_percent": 90}, "reason": WHY})
    assert r.status_code in (401, 403), r.text


def test_retry_routes_send_the_episodes_own_retry_limit_only_when_it_has_one(api, monkeypatch):
    from tests.test_retry_prompt_preflight import _Client, _Handle

    api_main, c = api
    monkeypatch.setenv("DRY_RUN", "true")
    h = _Handle("A calm pool at blue hour.")
    monkeypatch.setattr(api_main, "temporal_client", _Client(h))
    sent = []

    async def _exec(ep, name, args, what):
        sent.append((name, list(args)))
        return {"status": "queued", "retry": 1, "job_id": "j"}
    monkeypatch.setattr(api_main, "_execute_episode_update", _exec)

    async def allowed(*_a, **_k):
        return None
    monkeypatch.setattr(api_main, "_refuse_ended_run", allowed)
    monkeypatch.setattr(api_main, "_refuse_if_paid_gates_fail", allowed)
    monkeypatch.setattr(api_main, "_refuse_retry_clip_prompt", allowed)

    # on the server defaults the updates keep their old argument shapes
    assert c.post(f"/api/episodes/{OWN}/shots/A01/retry").status_code == 200
    assert c.post(f"/api/episodes/{OWN}/shots/A01/retry-clip", json={"reason": "jitter"}).status_code == 200
    assert h.updates[-1] == ("retry_shot", ("A01",)) and sent[-1] == ("retry_clip", ["A01", "jitter", None])

    c.post(f"/api/budget/{OWN}/limits", json={"limits": {"max_shot_retries": 3, "max_paid_retries_per_shot_per_round": 2},
                                              "reason": WHY}).raise_for_status()
    assert c.post(f"/api/episodes/{OWN}/shots/A01/retry").status_code == 200
    assert h.updates[-1] == ("retry_shot", ["A01", None, 3])
    r = c.post(f"/api/episodes/{OWN}/shots/A01/retry", json={"prompt_append": "warmer light", "reason": "t"})
    assert r.status_code == 200 and h.updates[-1] == ("retry_shot", ["A01", "warmer light", 3]), r.text
    assert c.post(f"/api/episodes/{OWN}/shots/A01/retry-clip", json={"reason": "jitter"}).status_code == 200
    assert sent[-1] == ("retry_clip", ["A01", "jitter", None, None, None, 2])
    r = c.post(f"/api/episodes/{OWN}/shots/A01/retry-clip",
               json={"reason": "jitter", "duration_s": 5, "clip_route": {"model": "kling"}})
    assert r.status_code == 200 and sent[-1] == ("retry_clip", ["A01", "jitter", None, 5, {"model": "kling"}, 2])
    # another episode is not affected
    assert c.post(f"/api/episodes/{OTHER}/shots/A01/retry-clip", json={"reason": "jitter"}).status_code == 200
    assert sent[-1] == ("retry_clip", ["A01", "jitter", None])


# ------------------------------------------------------------------ CLI

def test_the_cli_shows_and_sets_an_episodes_limits(server_defaults):
    from click.testing import CliRunner

    from hfvg.cli import cli

    runner = CliRunner()
    shown = runner.invoke(cli, ["budget", "limits", OWN])
    assert shown.exit_code == 0, shown.output
    assert json.loads(shown.output)["limits"]["episode_cap_usd"]["source"] == "server"
    refused = runner.invoke(cli, ["budget", "limits", OWN, "--set", "stop_percent=90"])
    assert refused.exit_code != 0 and "--reason is required" in refused.output
    bad = runner.invoke(cli, ["budget", "limits", OWN, "--set", "stop_percent=0", "--reason", WHY])
    assert bad.exit_code != 0 and "from 1 to 100" in bad.output
    malformed = runner.invoke(cli, ["budget", "limits", OWN, "--set", "stop_percent", "--reason", WHY])
    assert malformed.exit_code != 0 and "NAME=VALUE" in malformed.output
    over = runner.invoke(cli, ["budget", "limits", OWN, "--line-cap", "L4_video=100.00", "--reason", WHY])
    assert over.exit_code == 1 and "exceeds episode stop" in over.output
    ok = runner.invoke(cli, ["budget", "limits", OWN, "--set", "episode_cap_usd=160.00", "--set", "stop_percent=94",
                             "--set", "max_shot_retries=4", "--line-cap", "L4_video=118.40", "--reason", WHY])
    assert ok.exit_code == 0, ok.output
    assert json.loads(ok.output)["after"] == {"episode_cap_usd": "160.00", "stop_percent": 94, "max_shot_retries": 4,
                                              "line_caps_usd": {"L4_video": "118.40"}}
    dropped = runner.invoke(cli, ["budget", "limits", OWN, "--line-cap", "L4_video=none", "--clear", "max_shot_retries",
                                  "--reason", "back to the default line cap"])
    assert dropped.exit_code == 0, dropped.output
    history = json.loads(runner.invoke(cli, ["budget", "limits", OWN, "--history"]).output)
    assert history["episode_setting"] == {"episode_cap_usd": "160.00", "stop_percent": 94}
    assert [c["set_by"] for c in history["changes"]] == ["cli", "cli"]


def test_the_cli_retry_sends_the_episodes_own_shot_retry_limit(server_defaults, monkeypatch):
    from click.testing import CliRunner

    import hfvg.cli as cli_mod
    from tests.test_retry_prompt_preflight import _Client, _Handle

    h = _Handle("A calm pool at blue hour.")

    async def connect(*_a, **_k):
        return _Client(h)
    monkeypatch.setattr(cli_mod.Client, "connect", connect)
    runner = CliRunner()
    assert runner.invoke(cli_mod.cli, ["retry-shot", OWN, "A01"]).exit_code == 0
    asyncio.run(BudgetLedger(server_defaults).set_episode_limits(
        OWN, set_limits={"max_shot_retries": 3}, reason=WHY, set_by="cli"))
    assert runner.invoke(cli_mod.cli, ["retry-shot", OWN, "A01"]).exit_code == 0
    assert runner.invoke(cli_mod.cli, ["retry-shot", OTHER, "A01"]).exit_code == 0
    assert h.updates == [("retry_shot", ("A01",)), ("retry_shot", ["A01", None, 3]), ("retry_shot", ("A01",))]
