"""An episode without a show.json gets the neutral default profile (docs/SHOW-PROFILE.md): only a pin
(``show_profile_pin.json``, an explicit opt-in or the pins migration for episodes that started a run
under the old fallback) puts it on the legacy adapter. Synthetic episodes only."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from hfvg import paths
from hfvg.compat import legacy_show
from hfvg.migrations import (
    SHOW_PROFILE_PIN_REASON,
    SHOW_PROFILE_PINS_MIGRATION,
    apply_show_profile_pins_sync,
    migrate_show_profile_pins,
    run_all_migrations,
    started_legacy_episodes,
)
from hfvg.show_profile import (
    PIN_FILE,
    PIN_SCHEMA,
    PROFILE_FILE,
    ShowProfileError,
    declared_source,
    episode_pin,
    neutral_profile,
    profile_digest,
    read_pin,
    remove_pin,
    resolve_show_profile,
    started_before_neutral_default,
    write_pin,
)

SERIES_SHOT = {"id": "A01", "prompt": "A courier crosses the square at noon.", "count": 1, "characters": ["D"],
               "wet": False, "model": "kling", "duration": 6, "end_frame": False, "ref_keys": [],
               "duck_present": True, "antler_character": "M"}
SHOW = {"schema": "hfvg.show/1", "name": "Harbor Nights"}


@pytest.fixture(autouse=True)
def _no_overrides(monkeypatch):
    for name in ("HFVG_SHOW_PROFILE_PATH", "PROMPT_LINT_KIT_PATH", "SHOTS_JSON_PATH", "REFS_JSON_PATH"):
        monkeypatch.delenv(name, raising=False)


def _episode(episode_id: str, *, kit: dict | None = None, shots: bool = True) -> Path:
    """A folder with the files the old fallback read through the adapter: a prompt_kit.json and a
    shots.json whose shot carries the first series' keys."""
    folder = paths.episode_dir(episode_id)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "prompt_kit.json").write_text(json.dumps(kit if kit is not None else {"style": "s"}))
    if shots:
        (folder / "shots.json").write_text(json.dumps({"shots": [SERIES_SHOT]}))
    return folder


def _pin(episode_id: str) -> dict:
    return write_pin(episode_id, reason="an episode of the first series", pinned_by="test")


def _problems(call) -> tuple[str, list[str]]:
    """(where, problems) of the ShowProfileError ``call`` raises; ("", []) when it raises none."""
    try:
        call()
    except ShowProfileError as e:
        return e.where, e.problems
    return "", []


# ---------------------------------------------------------------- resolution


def test_an_episode_with_only_a_prompt_kit_and_shots_gets_the_neutral_default():
    _episode("ep80")
    profile = resolve_show_profile("ep80")
    assert profile.source == "default" and profile == neutral_profile()
    assert profile_digest(profile) == profile_digest(neutral_profile())
    assert (profile.character_codes, profile.shot_flags, profile.flag_figures, profile.motion_suggestions) == \
        ({}, (), (), ())
    assert profile.lint.required_clauses == () and profile.lint.forbid_near == ()
    assert declared_source("ep80") is None and episode_pin("ep80") is None


def test_a_pin_puts_the_episode_on_the_legacy_adapter():
    folder = _episode("ep81")
    pin = _pin("ep81")
    assert pin["profile"] == "legacy-adapter" and pin["reason"] == "an episode of the first series"
    assert pin["pinned_by"] == "test" and pin["pinned_at"]
    profile = resolve_show_profile("ep81")
    assert profile.source == "legacy-adapter"
    assert profile_digest(profile) == profile_digest(legacy_show.adapter_profile(folder))
    assert profile_digest(profile) != profile_digest(neutral_profile())


def test_show_json_then_pin_then_the_env_profile_then_the_neutral_default(tmp_path, monkeypatch):
    env_profile = tmp_path / "env-show.json"
    env_profile.write_text(json.dumps({**SHOW, "name": "Deployment Show"}))
    _episode("ep82")
    assert resolve_show_profile("ep82").source == "default"
    monkeypatch.setenv("HFVG_SHOW_PROFILE_PATH", str(env_profile))
    assert resolve_show_profile("ep82").source == "env" and declared_source("ep82") == "env"
    _pin("ep82")
    assert resolve_show_profile("ep82").source == "legacy-adapter" and declared_source("ep82") is None
    (paths.episode_dir("ep82") / PROFILE_FILE).write_text(json.dumps(SHOW))
    profile = resolve_show_profile("ep82")
    assert (profile.source, profile.name) == ("episode", "Harbor Nights") and declared_source("ep82") == "episode"


BAD_PINS = {
    "not-json": ("{pinned", "cannot read the pin"),
    "not-an-object": (json.dumps(["legacy-adapter"]), "a pin is a JSON object"),
    "other-schema": (json.dumps({"schema": "hfvg.show-pin/2", "profile": "legacy-adapter"}),
                     f"schema must be {PIN_SCHEMA!r}"),
    "no-profile": (json.dumps({"schema": PIN_SCHEMA}), "profile must be one of ['legacy-adapter'], got None"),
    "other-profile": (json.dumps({"profile": "first-series"}), "got 'first-series'"),
    "reason-not-text": (json.dumps({"profile": "legacy-adapter", "reason": 7}), "reason must be a string"),
    "unknown-key": (json.dumps({"profile": "legacy-adapter", "series": "x"}), "unknown keys ['series']"),
}


@pytest.mark.parametrize("name", sorted(BAD_PINS))
def test_a_pin_that_does_not_validate_raises_never_falls_back(name):
    text, expected = BAD_PINS[name]
    folder = _episode("ep83")
    (folder / PIN_FILE).write_text(text)
    for call in (lambda: read_pin(folder), lambda: episode_pin("ep83"), lambda: resolve_show_profile("ep83")):
        where, problems = _problems(call)
        assert where == str(folder / PIN_FILE) and any(expected in p for p in problems), (where, problems)


def test_write_pin_refuses_what_it_cannot_pin():
    folder = _episode("ep84")
    cases = {
        "other profile": (lambda: write_pin("ep84", reason="r", pinned_by="t", profile="default"),
                          "profile must be one of ['legacy-adapter'], got 'default'"),
        "no reason": (lambda: write_pin("ep84", reason="  ", pinned_by="t"), "a pin needs a reason"),
        "no folder": (lambda: write_pin("ep-none", reason="r", pinned_by="t"), "no episode folder"),
    }
    for case, (call, expected) in cases.items():
        _, problems = _problems(call)
        assert any(expected in p for p in problems), (case, problems)
    (folder / PROFILE_FILE).write_text(json.dumps(SHOW))
    _, problems = _problems(lambda: write_pin("ep84", reason="r", pinned_by="t"))
    assert problems == [f"the episode has its own {PROFILE_FILE}, which is read before any pin"]
    assert not (folder / PIN_FILE).exists() and not list(folder.glob(f".{PIN_FILE}*"))


def test_write_pin_replaces_and_remove_pin_drops_the_pin():
    folder = _episode("ep85")
    _pin("ep85")
    again = write_pin("ep85", reason="  kept for the reshoot ", pinned_by="cli")
    assert again["reason"] == "kept for the reshoot" and again["pinned_by"] == "cli"
    assert json.loads((folder / PIN_FILE).read_text())["schema"] == PIN_SCHEMA
    assert not list(folder.glob(f".{PIN_FILE}*")), "written through a temporary file, none left"
    assert remove_pin("ep85") is True and remove_pin("ep85") is False
    assert episode_pin("ep85") is None and resolve_show_profile("ep85").source == "default"


def test_which_episodes_started_before_the_neutral_default(monkeypatch, tmp_path):
    _episode("ep86")
    _episode("ep86s", shots=True, kit={})
    (paths.episode_dir("ep86s") / "prompt_kit.json").unlink()
    paths.episode_dir("ep86e").mkdir(parents=True)
    assert started_before_neutral_default("ep86") and started_before_neutral_default("ep86s")
    assert not started_before_neutral_default("ep86e"), "a folder without a kit or shots got the neutral default"
    assert not started_before_neutral_default("ep-none")
    kit = tmp_path / "kit.json"
    kit.write_text("{}")
    monkeypatch.setenv("PROMPT_LINT_KIT_PATH", str(kit))
    assert started_before_neutral_default("ep86e"), "the override was read through the adapter for every episode"
    monkeypatch.delenv("PROMPT_LINT_KIT_PATH")
    _pin("ep86")
    assert not started_before_neutral_default("ep86"), "already pinned"
    (paths.episode_dir("ep86s") / PROFILE_FILE).write_text(json.dumps(SHOW))
    assert not started_before_neutral_default("ep86s"), "its show.json was read before the fallback"
    monkeypatch.setenv("HFVG_SHOW_PROFILE_PATH", str(tmp_path / "env-show.json"))
    _episode("ep86x")
    assert not started_before_neutral_default("ep86x"), "the env profile was read before the fallback"


# ---------------------------------------------------------------- what reads a profile without an episode


def test_the_readers_without_a_profile_get_the_neutral_default():
    from hfvg.draft_repair import TABLE_HEADER, TABLE_SEPARATOR
    from hfvg.edit_plan import reuse_shot_meta
    from hfvg.episode_parser import parse_beatmap_text
    from hfvg.moderation_lint import show_profile
    from hfvg.qc.headcount import register_flag_figures, show_flag_figures
    from hfvg.qc.prompt_validation import suggest_ambient_motion
    from hfvg.shot_data import parse_shots

    series = legacy_show.series_profile()
    meta = parse_shots({"shots": [SERIES_SHOT]})["A01"]["shot_meta"]
    assert not {"duck", "antler", "duck_declared"} & set(meta) and "flags" not in meta
    assert {"duck", "antler", "duck_declared"} <= set(parse_shots({"shots": [SERIES_SHOT]}, series)["A01"]["shot_meta"])

    beatmap = (f"# Episode Beatmap\n\n{TABLE_HEADER}\n{TABLE_SEPARATOR}\n"
               "| 1 | A01 | 5.5s (6s) | Harbor | Night | D | A courier waits | Intro | - | - | K |\n")
    assert [s["shot_id"] for s in parse_beatmap_text(beatmap)] == ["A01"]
    assert not [s for s in parse_beatmap_text(beatmap) if "duck_role" in s]
    assert [s["duck_role"] for s in parse_beatmap_text(beatmap, series)] == ["host"]

    assert show_profile() == neutral_profile() and show_profile(episode_id=None) == neutral_profile()
    assert show_flag_figures() == show_flag_figures(None) == () and register_flag_figures(series)
    reused = {"id": "A01", "count": 1, "characters": ["D"], "duck_present": True}
    assert reuse_shot_meta(reused) == {"count": 1, "characters": ["D"], "qc_fail_if": []}
    assert reuse_shot_meta(reused, series)["duck"] is True
    room = {"room": "Pond", "tags": ["duck", "moose"], "tod": "Day"}
    assert suggest_ambient_motion(room) == suggest_ambient_motion(room, neutral_profile())
    assert suggest_ambient_motion(room) != suggest_ambient_motion(room, series)


# ---------------------------------------------------------------- the pins migration


def _ledger(db_path: Path, episode_ids: list[str]) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS budget_lines (episode_id TEXT, provider TEXT, line_name TEXT)")
    conn.executemany("INSERT INTO budget_lines VALUES (?, 'higgsfield', 'L2_drafts')", [(e,) for e in episode_ids])
    conn.commit()
    return conn


def test_the_migration_pins_the_episodes_that_started_under_the_adapter_once(tmp_path):
    _episode("ep90")                                              # started under the adapter: pinned
    _episode("ep91")                                              # never started: not pinned
    _episode("ep92")
    (paths.episode_dir("ep92") / PROFILE_FILE).write_text(json.dumps(SHOW))   # its own show.json
    _episode("ep93")
    earlier = write_pin("ep93", reason="pinned by hand", pinned_by="cli")      # already pinned
    paths.episode_dir("ep94").mkdir(parents=True)                 # no kit, no shots: neutral already
    conn = _ledger(tmp_path / "ledger.db", ["ep90", "ep90", "ep92", "ep93", "ep94", "ep-gone", "../ep90", "ep 90"])

    assert started_legacy_episodes(conn) == ["ep90"]
    assert apply_show_profile_pins_sync(conn) == ["ep90"]
    pin = episode_pin("ep90")
    assert pin["reason"] == SHOW_PROFILE_PIN_REASON and pin["pinned_by"] == f"migration {SHOW_PROFILE_PINS_MIGRATION}"
    assert resolve_show_profile("ep90").source == "legacy-adapter"
    assert episode_pin("ep93") == earlier and episode_pin("ep91") is None and episode_pin("ep94") is None
    assert not (paths.episode_dir("ep92") / PIN_FILE).exists()
    applied = conn.execute("SELECT applied_at FROM schema_migrations WHERE version = ?",
                           (SHOW_PROFILE_PINS_MIGRATION,)).fetchone()
    assert applied and applied[0]

    # once: an episode that starts later under this code keeps the neutral default
    conn.executemany("INSERT INTO budget_lines VALUES (?, 'higgsfield', 'L2_drafts')", [("ep91",)])
    assert apply_show_profile_pins_sync(conn) is None and episode_pin("ep91") is None


def test_the_migration_pins_nothing_when_the_env_profile_was_the_fallback(tmp_path, monkeypatch):
    env_profile = tmp_path / "env-show.json"
    env_profile.write_text(json.dumps(SHOW))
    monkeypatch.setenv("HFVG_SHOW_PROFILE_PATH", str(env_profile))
    _episode("ep95")
    conn = _ledger(tmp_path / "ledger.db", ["ep95"])
    assert apply_show_profile_pins_sync(conn) == [] and episode_pin("ep95") is None


def test_a_pin_that_cannot_be_written_leaves_the_migration_to_run_again(tmp_path, monkeypatch):
    import hfvg.show_profile as show_profile_module

    _episode("ep96")
    conn = _ledger(tmp_path / "ledger.db", ["ep96"])
    real = show_profile_module.write_pin

    def fail(*args, **kwargs):
        raise OSError("read-only episode folder")

    monkeypatch.setattr(show_profile_module, "write_pin", fail)
    try:
        apply_show_profile_pins_sync(conn)
        raised = None
    except OSError as e:
        raised = e
    assert raised is not None and str(raised) == "read-only episode folder", "a pin that cannot be written raises"
    assert not conn.execute("SELECT 1 FROM schema_migrations WHERE version = ?",
                            (SHOW_PROFILE_PINS_MIGRATION,)).fetchone()
    monkeypatch.setattr(show_profile_module, "write_pin", real)
    assert apply_show_profile_pins_sync(conn) == ["ep96"]


async def _started(episode_id: str, db_path: str) -> None:
    from hfvg.budget import BudgetLedger

    _episode(episode_id)
    ledger = BudgetLedger(db_path)
    await ledger.init_db()
    await ledger.init_episode_budget(episode_id)


@pytest.mark.asyncio
async def test_the_api_start_migrations_pin_the_started_episodes(tmp_path):
    db_path = str(tmp_path / "studio.db")
    await _started("ep97", db_path)
    await run_all_migrations(db_path)
    pin = episode_pin("ep97")
    assert pin is not None and pin["pinned_by"] == f"migration {SHOW_PROFILE_PINS_MIGRATION}"
    assert await migrate_show_profile_pins(db_path) is None


@pytest.mark.asyncio
async def test_the_worker_pins_the_started_episodes_before_it_connects(monkeypatch):
    import os

    from hfvg import worker

    class ConnectReachedError(Exception):
        pass

    async def connect(*args, **kwargs):
        raise ConnectReachedError

    await _started("ep97w", os.environ["DATABASE_PATH"])
    monkeypatch.setattr(worker.Client, "connect", connect)
    with pytest.raises(ConnectReachedError):
        await worker.main()
    pin = episode_pin("ep97w")
    assert pin is not None and pin["pinned_by"] == f"migration {SHOW_PROFILE_PINS_MIGRATION}"


# ---------------------------------------------------------------- the CLI


def _cli(*args: str):
    from click.testing import CliRunner

    from hfvg.cli import cli

    return CliRunner().invoke(cli, ["show-profile", *args])


@pytest.mark.asyncio
async def test_the_cli_shows_pins_and_unpins_with_an_audit_trail(tmp_path):
    import os

    from hfvg.studio_db import init_studio_db

    await init_studio_db(os.environ["DATABASE_PATH"])
    _episode("ep98")
    shown = _cli("show", "ep98")
    assert shown.exit_code == 0, shown.output
    report = json.loads(shown.output)
    assert (report["source"], report["pin"], report["gate_policy"]["from"]) == ("default", None, "neutral")

    pinned = _cli("pin", "ep98", "--reason", "finishes the first series")
    assert pinned.exit_code == 0, pinned.output
    report = json.loads(pinned.output)
    assert report["source"] == "legacy-adapter" and report["pin"]["reason"] == "finishes the first series"
    assert report["pin"]["pinned_by"] == "cli" and report["gate_policy"]["from"] == "deployment"

    unpinned = _cli("unpin", "ep98", "--reason", "moves to its own show.json")
    assert unpinned.exit_code == 0 and json.loads(unpinned.output)["source"] == "default", unpinned.output
    again = _cli("unpin", "ep98", "--reason", "twice")
    assert again.exit_code != 0 and "ep98 has no pin" in again.output

    with sqlite3.connect(os.environ["DATABASE_PATH"]) as db:
        rows = db.execute("SELECT action, details, user FROM audit_log WHERE episode_id = 'ep98' ORDER BY id").fetchall()
    assert rows == [("show_profile_pin", "Pinned to the legacy-adapter profile: finishes the first series", "cli"),
                    ("show_profile_unpin", "Pin dropped: moves to its own show.json", "cli")]

    (paths.episode_dir("ep98") / PROFILE_FILE).write_text(json.dumps(SHOW))
    refused = _cli("pin", "ep98", "--reason", "too late")
    assert refused.exit_code != 0 and f"has its own {PROFILE_FILE}" in refused.output
    (paths.episode_dir("ep98") / PROFILE_FILE).write_text(json.dumps({"schema": "hfvg.show/0"}))
    broken = _cli("show", "ep98")
    assert broken.exit_code == 1 and json.loads(broken.output)["ok"] is False


def test_the_cli_previews_the_pins_without_writing_then_applies_them(tmp_path, monkeypatch):
    db_path = tmp_path / "ledger.db"
    _ledger(db_path, ["ep99"]).close()
    monkeypatch.setenv("DATABASE_PATH", str(db_path))
    _episode("ep99")

    preview = _cli("pin-started")
    assert preview.exit_code == 0, preview.output
    assert json.loads(preview.output) == {"migration": SHOW_PROFILE_PINS_MIGRATION, "applied_at": None,
                                          "would_pin": ["ep99"]}
    assert episode_pin("ep99") is None
    with sqlite3.connect(db_path) as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'schema_migrations'").fetchone()

    applied = _cli("pin-started", "--apply")
    assert applied.exit_code == 0, applied.output
    assert json.loads(applied.output) == {"migration": SHOW_PROFILE_PINS_MIGRATION, "applied_before": False,
                                          "pinned": ["ep99"]}
    assert episode_pin("ep99")["pinned_by"] == f"migration {SHOW_PROFILE_PINS_MIGRATION}"
    after = json.loads(_cli("pin-started").output)
    assert after["applied_at"] and after["would_pin"] == []
    assert json.loads(_cli("pin-started", "--apply").output)["applied_before"] is True
