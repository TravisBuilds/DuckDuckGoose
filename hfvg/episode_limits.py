"""Per-episode budget and retry limits (docs/EPISODE-LIMITS.md).

Every episode runs under the server-wide env values unless an admin gave it its own value for a
limit (``POST /api/budget/{episode_id}/limits`` or ``hfvg budget limits``). The setting is a row of
the studio DB keyed by the episode id, next to the episode's budget lines: an episode's limits are
its data, and no code names an episode. A limit the episode does not set follows the env (line
caps: the gate policy, then the defaults); clearing a setting puts the episode back on the default.

An episode can set: the episode cap, the stop percent (episode, lines and review rounds), the review
round cap, the still retries per shot, the paid retries per shot per round and its Higgsfield line
caps. The GC.01 balance gate (headroom and a recent balance) and the G1 estimates guard are
server-wide; an episode setting never relaxes them.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from typing import Any

import aiosqlite

from hfvg.pricing import micros_to_usd_str, usd_to_micros

LIMITS_TABLE = """
    CREATE TABLE IF NOT EXISTS episode_limits (
        episode_id TEXT PRIMARY KEY,
        episode_cap_usd_micros INTEGER,
        stop_percent INTEGER,
        round_cap_usd_micros INTEGER,
        max_shot_retries INTEGER,
        max_paid_retries_per_shot_per_round INTEGER,
        line_caps_json TEXT,
        reason TEXT NOT NULL,
        set_by TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
"""
CHANGES_TABLE = """
    CREATE TABLE IF NOT EXISTS episode_limit_changes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        episode_id TEXT NOT NULL,
        before_json TEXT NOT NULL,
        after_json TEXT NOT NULL,
        reason TEXT NOT NULL,
        set_by TEXT NOT NULL,
        changed_at TEXT NOT NULL
    )
"""

# The settable limits: API name -> (stored field, kind). "usd" values are USD strings in and out
# and integer usd_micros in the DB.
SETTINGS: dict[str, tuple[str, str]] = {
    "episode_cap_usd": ("episode_cap_usd_micros", "usd"),
    "stop_percent": ("stop_percent", "percent"),
    "round_cap_usd": ("round_cap_usd_micros", "usd"),
    "max_shot_retries": ("max_shot_retries", "count"),
    "max_paid_retries_per_shot_per_round": ("max_paid_retries_per_shot_per_round", "count"),
}
LINE_CAPS = "line_caps_usd"
SETTING_NAMES = (*SETTINGS, LINE_CAPS)

# A typo guard, not a policy: retries stay bounded by the round and episode caps either way.
MAX_RETRY_SETTING = 20
HIGGSFIELD_LINE_RE = re.compile(r"^L[0-9]+_[a-z0-9_]+$")


class EpisodeLimitsError(ValueError):
    """An episode limit setting was refused (nothing was written)."""


@dataclass(frozen=True)
class EpisodeLimits:
    """An episode's own limits; None (or a line missing from line_caps_usd_micros) = the default."""

    episode_cap_usd_micros: int | None = None
    stop_percent: int | None = None
    round_cap_usd_micros: int | None = None
    max_shot_retries: int | None = None
    max_paid_retries_per_shot_per_round: int | None = None
    line_caps_usd_micros: dict[str, int] = field(default_factory=dict)

    def is_empty(self) -> bool:
        return all(getattr(self, f.name) in (None, {}) for f in fields(self))

    def public(self) -> dict[str, Any]:
        """The set limits in API form (USD strings), unset ones left out."""
        out: dict[str, Any] = {}
        for name, (attr, kind) in SETTINGS.items():
            value = getattr(self, attr)
            if value is not None:
                out[name] = micros_to_usd_str(value) if kind == "usd" else value
        if self.line_caps_usd_micros:
            out[LINE_CAPS] = {line: micros_to_usd_str(v) for line, v in sorted(self.line_caps_usd_micros.items())}
        return out


def _usd(name: str, value: Any) -> int:
    if isinstance(value, (bool, float)) or not isinstance(value, (str, int)):
        raise EpisodeLimitsError(f"{name} must be a USD amount like \"60.00\", got {value!r}")
    try:
        micros = usd_to_micros(value.strip() if isinstance(value, str) else value)
    except (TypeError, ValueError):
        raise EpisodeLimitsError(f"{name} must be a USD amount like \"60.00\", got {value!r}") from None
    if micros <= 0:
        raise EpisodeLimitsError(f"{name} must be more than 0 USD, got {value!r}")
    return micros


def _whole(name: str, value: Any, low: int, high: int) -> int:
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise EpisodeLimitsError(f"{name} must be a whole number from {low} to {high}, got {value!r}")
    return value


def _parse(name: str, value: Any) -> int:
    kind = SETTINGS[name][1]
    if kind == "usd":
        return _usd(name, value)
    if kind == "percent":
        return _whole(name, value, 1, 100)
    return _whole(name, value, 0, MAX_RETRY_SETTING)


def apply_limit_changes(current: EpisodeLimits | None, set_limits: dict[str, Any] | None,
                        clear: list[str] | tuple[str, ...] = (), *,
                        reserved_lines: tuple[str, ...] = ()) -> EpisodeLimits:
    """The episode's limits after setting ``set_limits`` and clearing the names in ``clear``.

    ``line_caps_usd`` merges per line (a null value clears that line); clearing ``line_caps_usd``
    clears every line. Raises EpisodeLimitsError for an unknown name or an invalid value."""
    set_limits = dict(set_limits or {})
    unknown = sorted(set(set_limits) - set(SETTING_NAMES)) + sorted(set(clear) - set(SETTING_NAMES))
    if unknown:
        raise EpisodeLimitsError(f"unknown limit(s) {', '.join(unknown)}; the limits are {', '.join(SETTING_NAMES)}")
    both = sorted(set(set_limits) & set(clear))
    if both:
        raise EpisodeLimitsError(f"{', '.join(both)} both set and cleared")
    current = current or EpisodeLimits()
    values = {f.name: getattr(current, f.name) for f in fields(current)}
    lines = dict(current.line_caps_usd_micros)
    for name in clear:
        if name == LINE_CAPS:
            lines = {}
        else:
            values[SETTINGS[name][0]] = None
    for name, value in set_limits.items():
        if name != LINE_CAPS:
            values[SETTINGS[name][0]] = _parse(name, value)
            continue
        if not isinstance(value, dict) or not value:
            raise EpisodeLimitsError(f"{LINE_CAPS} must be an object of line name -> USD (null clears a line)")
        for line, usd in value.items():
            if not isinstance(line, str) or not HIGGSFIELD_LINE_RE.match(line) or line in reserved_lines:
                raise EpisodeLimitsError(
                    f"{line!r} is not a Higgsfield budget line an episode can cap (e.g. L1_refs, L4_video)")
            if usd is None:
                lines.pop(line, None)
            else:
                lines[line] = _usd(f"{LINE_CAPS}.{line}", usd)
    values["line_caps_usd_micros"] = lines
    return EpisodeLimits(**values)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


async def ensure_tables(db) -> None:
    await db.execute(LIMITS_TABLE)
    await db.execute(CHANGES_TABLE)


async def read_episode_limits(db, episode_id: str) -> EpisodeLimits | None:
    """The episode's own limits (None when it has none), read on the caller's connection so a
    ledger transaction sees the same row it checks against."""
    try:
        async with db.execute("""
            SELECT episode_cap_usd_micros, stop_percent, round_cap_usd_micros, max_shot_retries,
                   max_paid_retries_per_shot_per_round, line_caps_json
            FROM episode_limits WHERE episode_id = ?
        """, (episode_id,)) as cur:
            row = await cur.fetchone()
    except aiosqlite.OperationalError as e:
        if "no such table" in str(e):
            return None  # a ledger made before episode limits existed has none (init_db adds the table)
        raise
    if row is None:
        return None
    cap, percent, round_cap, shot_retries, paid_retries, lines_json = row
    return EpisodeLimits(cap, percent, round_cap, shot_retries, paid_retries, json.loads(lines_json or "{}"))


async def read_limit_info(db, episode_id: str) -> dict[str, Any] | None:
    try:
        async with db.execute(
            "SELECT reason, set_by, updated_at FROM episode_limits WHERE episode_id = ?", (episode_id,)
        ) as cur:
            row = await cur.fetchone()
    except aiosqlite.OperationalError as e:
        if "no such table" in str(e):
            return None
        raise
    return dict(zip(("reason", "set_by", "updated_at"), row)) if row else None


async def read_limit_changes(db, episode_id: str) -> list[dict[str, Any]]:
    try:
        async with db.execute("""
            SELECT before_json, after_json, reason, set_by, changed_at FROM episode_limit_changes
            WHERE episode_id = ? ORDER BY id
        """, (episode_id,)) as cur:
            rows = await cur.fetchall()
    except aiosqlite.OperationalError as e:
        if "no such table" in str(e):
            return []
        raise
    return [{"before": json.loads(b), "after": json.loads(a), "reason": reason, "set_by": by, "changed_at": at}
            for b, a, reason, by, at in rows]


async def write_episode_limits(db, episode_id: str, before: EpisodeLimits | None, after: EpisodeLimits, *,
                               reason: str, set_by: str) -> None:
    """Store ``after`` (an empty setting deletes the row) and log the change, in the caller's
    transaction."""
    now = _now_iso()
    if after.is_empty():
        await db.execute("DELETE FROM episode_limits WHERE episode_id = ?", (episode_id,))
    else:
        await db.execute("""
            INSERT INTO episode_limits (episode_id, episode_cap_usd_micros, stop_percent, round_cap_usd_micros,
                                        max_shot_retries, max_paid_retries_per_shot_per_round, line_caps_json,
                                        reason, set_by, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(episode_id) DO UPDATE SET
                episode_cap_usd_micros = excluded.episode_cap_usd_micros,
                stop_percent = excluded.stop_percent,
                round_cap_usd_micros = excluded.round_cap_usd_micros,
                max_shot_retries = excluded.max_shot_retries,
                max_paid_retries_per_shot_per_round = excluded.max_paid_retries_per_shot_per_round,
                line_caps_json = excluded.line_caps_json,
                reason = excluded.reason, set_by = excluded.set_by, updated_at = excluded.updated_at
        """, (episode_id, after.episode_cap_usd_micros, after.stop_percent, after.round_cap_usd_micros,
              after.max_shot_retries, after.max_paid_retries_per_shot_per_round,
              json.dumps(after.line_caps_usd_micros, sort_keys=True) if after.line_caps_usd_micros else None,
              reason, set_by, now))
    await db.execute("""
        INSERT INTO episode_limit_changes (episode_id, before_json, after_json, reason, set_by, changed_at)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (episode_id, json.dumps((before or EpisodeLimits()).public(), sort_keys=True),
          json.dumps(after.public(), sort_keys=True), reason, set_by, now))
