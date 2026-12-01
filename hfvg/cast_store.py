"""Cast library store: series, characters, character versions (outfits) and their reference images.

Rows live in the studio DB (tables from the cast library migration, hfvg.migrations); image files
live under :func:`cast_root` (``CAST_STORAGE_DIR``, default ``<DATA_DIR>/cast``), content-addressed
by sha256 and written once (never overwritten). Nothing here is served statically: the API streams
files to authenticated studio members only.

Libraries: an episode linked to a series uses the series library (shared by every episode of the
series); an episode without a series has its own library. Character ids in shots.json are the
character's ``slug`` (unique per library).

Locked versions (approved character sheets) are immutable: no uploads, no sheet changes, no image
deletion; the lock records a content hash over the character snapshot and the sheet image hashes,
and :func:`verify_lock` re-checks it (and the files on disk) before a locked sheet is used. Only an
admin may replace the sheet pictures of a locked look (:func:`reopen_sheets`, :func:`relock_sheets`):
the old pictures are archived, never deleted, and stay the look's identity refs (and what its lock
hash covers) until the new sheet is locked; its words, uploads and the lock itself stay.

Sync sqlite3: the planner runs inside activities and the API calls these through a worker thread.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from hfvg.cast_prompt import SLUG_RE, character_clause, reference_clause, slugify
from hfvg.genre_presets import Gate
from hfvg.paths import data_dir

ALLOWED_FORMATS = {"PNG": ("png", "image/png"), "JPEG": ("jpg", "image/jpeg"), "WEBP": ("webp", "image/webp")}
DEFAULT_MAX_BYTES = 15 * 1024 * 1024
# The short side below which a picture is refused as unusable. Pictures from here up to
# SHARPEN_BELOW_PX are accepted with a plain note, and upscaled before a model sees them
# (hfvg.image_normalize, REF_MIN_SHORT_SIDE).
DEFAULT_MIN_PX = 128
SMALL_IMAGE_PX = 256
SHARPEN_BELOW_PX = 512
SMALL_IMAGE_NOTE = "Small image, we'll sharpen it up."
VERY_SMALL_IMAGE_NOTE = "Very small image: we'll sharpen it up, but a bigger one will look sharper."
MAX_PIXELS = 40_000_000
MAX_UPLOADS_PER_VERSION = 12
MAX_CHARACTERS_PER_LIBRARY = 40
THUMB_PX = 384
NAME_MAX = 60
ROLE_MAX = 80
DESCRIPTION_MAX = 600
OUTFIT_MAX = 600
LABEL_MAX = 60
REASON_MAX = 300
POSE_MAX = 200
LOCK_REVISE_ACTION = "version_lock_revise"
SHEET_REOPEN_ACTION = "version_sheet_reopen"
SHEET_RELOCK_ACTION = "version_sheet_relock"
SHEET_REOPEN_CANCEL_ACTION = "version_sheet_reopen_cancel"
# The status of a locked sheet picture an admin's reopen replaced: kept (row and file), never deleted
# or reused, and still what the lock hash covers until the sheet is locked again.
ARCHIVED = "archived"

# How a character's body is built; its sheet pictures are framed for it (hfvg.cast_sheets). A
# character's own sheet pose, when it has one, replaces the body type's pose. These are the built-in
# body types; a show adds its own (show profile ``body_presets``, hfvg.show_profile; body_types()).
BODY_TYPES = ("humanoid", "four_legged", "other")
BODY_LABELS = {"humanoid": "Two legs, like a person", "four_legged": "Four legs", "other": "Another kind of body"}
DEFAULT_BODY_TYPE = "humanoid"
BODY_TYPE_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")

# Rights attestation for every upload: the creator made the image or owns the rights to use it.
RIGHTS_VALUES = ("original", "owned")
# Images of a real person need the person's consent (the wizard's likeness-consent concept).
LIKENESS_CONSENT = Gate.LIKENESS_CONSENT.value

MASTER_ROLE = "master"
OPTION_ROLE = "master_option"
UPLOAD_ROLE = "upload"
TURNAROUND_ROLES = ("turnaround_front", "turnaround_three_quarter", "turnaround_side", "turnaround_back")
HEAD_ROLE = "head_sheet"
SHEET_ROLES = (MASTER_ROLE, *TURNAROUND_ROLES, HEAD_ROLE)
ROLES = (UPLOAD_ROLE, OPTION_ROLE, *SHEET_ROLES)
# Identity refs of a locked version, most useful first (the planner keeps this order).
IDENTITY_ORDER = (MASTER_ROLE, HEAD_ROLE, "turnaround_three_quarter", "turnaround_side", "turnaround_back",
                  "turnaround_front")
SHEET_STAGES = ("none", "options_ready", "master_picked", "turnaround_ready")

# Reference assets: places and outfits live in the cast library as entries of their kind
# (cast_reference_kinds), with the same versions, uploads, sheet steps, locks, revisions and reopens as
# a character. Their sheet is a main view picked from options (MASTER_ROLE) and the further views of
# the show profile's sheet.place / sheet.outfit (``view_<id>``, in place of the turnaround). An entry
# without a kind row is a character; character listings never include references.
CHARACTER_KIND = "character"
REFERENCE_KINDS = ("place", "outfit")
ASSET_KINDS = (CHARACTER_KIND, *REFERENCE_KINDS)
MAX_REFERENCES_PER_KIND = 40
VIEW_ROLE_PREFIX = "view_"
VIEW_ROLE_RE = re.compile(r"^view_[a-z][a-z0-9_]{0,23}$")
# A WHERE condition on cast_characters rows: characters only (no places or outfits)
CHARACTERS_ONLY_SQL = "character_id NOT IN (SELECT character_id FROM cast_reference_kinds)"
_SHEET_SQL = f"(role IN ({', '.join('?' for _ in SHEET_ROLES)}) OR role LIKE 'view\\_%' ESCAPE '\\')"
_FURTHER_SQL = f"(role IN ({', '.join('?' for _ in (*TURNAROUND_ROLES, HEAD_ROLE))}) OR role LIKE 'view\\_%' ESCAPE '\\')"


def is_view_role(role: Any) -> bool:
    return isinstance(role, str) and bool(VIEW_ROLE_RE.match(role))


def is_sheet_role(role: Any) -> bool:
    """A picture of a sheet a lock covers: a character's master, turnaround and head sheet, or a place's
    or outfit's main view (master) and further views."""
    return role in SHEET_ROLES or is_view_role(role)


def _role_rank(role: str) -> tuple[int, str]:
    """Identity order: the character roles as IDENTITY_ORDER, a reference's further views after its main
    view (by name; the planner puts them in the show's view order)."""
    return (IDENTITY_ORDER.index(role), "") if role in IDENTITY_ORDER else (len(IDENTITY_ORDER), role)


class CastError(ValueError):
    """A cast library request that cannot be done (status: the HTTP status the API answers)."""
    status = 400


class CastNotFound(CastError):
    status = 404


class CastConflict(CastError):
    status = 409


class CastForbidden(CastError):
    status = 403


class UploadTooLarge(CastError):
    status = 413


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(6)}"


def db_path() -> str:
    return os.getenv("DATABASE_PATH", "./data/studio.db")


def cast_root() -> Path:
    value = os.getenv("CAST_STORAGE_DIR", "").strip()
    return Path(value) if value else data_dir() / "cast"


def max_upload_bytes() -> int:
    return _env_int("CAST_UPLOAD_MAX_BYTES", DEFAULT_MAX_BYTES)


def min_image_px() -> int:
    return _env_int("CAST_MIN_IMAGE_PX", DEFAULT_MIN_PX)


def sharpen_below_px() -> int:
    """The short side under which a reference is upscaled for the models (the normalizer's REF_MIN_SHORT_SIDE)."""
    return _env_int("REF_MIN_SHORT_SIDE", SHARPEN_BELOW_PX)


def size_note(width: Any, height: Any) -> str | None:
    """The plain note for an accepted picture whose short side is under sharpen_below_px(), else None."""
    if isinstance(width, bool) or isinstance(height, bool) or not isinstance(width, int) or not isinstance(height, int):
        return None
    short = min(width, height)
    if short <= 0 or short >= sharpen_below_px():
        return None
    return VERY_SMALL_IMAGE_NOTE if short < SMALL_IMAGE_PX else SMALL_IMAGE_NOTE


def size_limits() -> dict:
    """The picture size limits the upload forms show."""
    return {"min_image_px": min_image_px(), "small_image_px": SMALL_IMAGE_PX, "sharpen_below_px": sharpen_below_px()}


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as e:
        raise CastError(f"{name} must be a whole number, got {raw!r}") from e
    if value <= 0:
        raise CastError(f"{name} must be positive, got {value}")
    return value


@contextmanager
def connect(path: str | None = None) -> Iterator[sqlite3.Connection]:
    """A connection with the cast, props, universe, concept frame, kept start, character body, sheet
    reopen and reference kind tables present (the migrations run if this DB never had them)."""
    from hfvg.migrations import (
        apply_cast_library_sync,
        apply_cast_sheet_pose_sync,
        apply_cast_sheet_reopen_sync,
        apply_concept_frames_sync,
        apply_kept_starts_sync,
        apply_props_library_sync,
        apply_reference_sheets_sync,
        apply_universe_board_sync,
        apply_universe_story_sync,
        apply_universe_sync,
    )
    target = path or db_path()
    if target not in (":memory:",) and not target.startswith("file:"):
        Path(target).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, timeout=30, isolation_level=None, uri=target.startswith("file:"))
    conn.row_factory = sqlite3.Row
    try:
        apply_cast_library_sync(conn)
        apply_props_library_sync(conn)
        apply_universe_sync(conn)
        apply_universe_board_sync(conn)
        apply_universe_story_sync(conn)
        apply_concept_frames_sync(conn)
        apply_kept_starts_sync(conn)
        apply_cast_sheet_pose_sync(conn)
        apply_cast_sheet_reopen_sync(conn)
        apply_reference_sheets_sync(conn)
        yield conn
    finally:
        conn.close()


@contextmanager
def _tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def audit(conn: sqlite3.Connection, actor: str | None, action: str, *, series_id: str | None = None,
          episode_id: str | None = None, character_id: str | None = None, image_id: str | None = None,
          details: dict | str | None = None) -> None:
    text = details if isinstance(details, str) or details is None else json.dumps(details, sort_keys=True)
    conn.execute(
        "INSERT INTO cast_audit_log (timestamp, actor, action, series_id, episode_id, character_id, image_id, "
        "details) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (_now(), actor, action, series_id, episode_id, character_id, image_id, text))


def log_event(actor: str | None, action: str, **fields: Any) -> None:
    """One audit row on its own (events the API decides, such as a sheet request)."""
    with connect() as conn, _tx(conn):
        audit(conn, actor, action, **fields)


def list_audit(*, character_id: str | None = None, episode_id: str | None = None, limit: int = 100) -> list[dict]:
    clauses, params = [], []
    if character_id:
        clauses.append("character_id = ?")
        params.append(character_id)
    if episode_id:
        clauses.append("episode_id = ?")
        params.append(episode_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with connect() as conn:
        rows = conn.execute(f"SELECT * FROM cast_audit_log {where} ORDER BY id DESC LIMIT ?",
                            (*params, max(1, min(limit, 500)))).fetchall()
    return [dict(r) for r in rows]


# ------------------------------------------------------------------------------------- text fields

def _clean(value: Any, field: str, limit: int, required: bool = False) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise CastError(f"{field} must be text")
    text = " ".join(value.split())
    if required and not text:
        raise CastError(f"{field} is required")
    if len(text) > limit:
        raise CastError(f"{field} is {len(text)} characters; keep it under {limit}")
    return text


# ------------------------------------------------------------------------------------- series

def create_series(name: str, owner_user_id: str | None, actor: str | None = None) -> dict:
    name = _clean(name, "Series name", NAME_MAX, required=True)
    sid = _new_id("sr")
    now = _now()
    with connect() as conn, _tx(conn):
        conn.execute("INSERT INTO series (series_id, name, owner_user_id, created_at, updated_at) "
                     "VALUES (?, ?, ?, ?, ?)", (sid, name, owner_user_id, now, now))
        audit(conn, actor, "series_create", series_id=sid, details={"name": name})
    return get_series(sid)


def get_series(series_id: str) -> dict:
    with connect() as conn:
        row = conn.execute("SELECT * FROM series WHERE series_id = ?", (series_id,)).fetchone()
        if not row:
            raise CastNotFound(f"Series {series_id} not found")
        episodes = [r[0] for r in conn.execute(
            "SELECT episode_id FROM episode_series WHERE series_id = ? ORDER BY episode_id", (series_id,))]
    return {**dict(row), "episodes": episodes}


def list_series() -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT s.*, (SELECT COUNT(*) FROM episode_series e WHERE e.series_id = s.series_id) "
                            "AS episode_count FROM series s ORDER BY s.name COLLATE NOCASE").fetchall()
        links = conn.execute("SELECT series_id, episode_id FROM episode_series ORDER BY episode_id").fetchall()
    episodes: dict[str, list[str]] = {}
    for series_id, episode_id in links:
        episodes.setdefault(series_id, []).append(episode_id)
    return [{**dict(r), "episodes": episodes.get(r["series_id"], [])} for r in rows]


def episode_series_id(episode_id: str) -> str | None:
    with connect() as conn:
        row = conn.execute("SELECT series_id FROM episode_series WHERE episode_id = ?", (episode_id,)).fetchone()
    return row[0] if row else None


def library_for_episode(episode_id: str) -> tuple[str, str]:
    """("series", series_id) when the episode belongs to a series, else ("episode", episode_id)."""
    sid = episode_series_id(episode_id)
    return ("series", sid) if sid else ("episode", episode_id)


def link_episode(episode_id: str, series_id: str | None, actor: str | None = None) -> dict:
    """Put the episode in a series (its own characters, props and places move into the series
    library) or take it out (series_id None; the series keeps them). Refused when a moved
    character's or prop's id is already used in the series."""
    with connect() as conn, _tx(conn):
        current = conn.execute("SELECT series_id FROM episode_series WHERE episode_id = ?", (episode_id,)).fetchone()
        if series_id is None:
            if current:
                conn.execute("DELETE FROM episode_series WHERE episode_id = ?", (episode_id,))
                audit(conn, actor, "series_unlink", series_id=current[0], episode_id=episode_id)
            return {"episode_id": episode_id, "series_id": None, "moved_characters": [], "moved_props": []}
        if not conn.execute("SELECT 1 FROM series WHERE series_id = ?", (series_id,)).fetchone():
            raise CastNotFound(f"Series {series_id} not found")
        if current and current[0] == series_id:
            return {"episode_id": episode_id, "series_id": series_id, "moved_characters": [], "moved_props": []}
        clash = sorted((place_slugs(conn, ("episode", episode_id), "cast") & place_slugs(conn, ("series", series_id), "props"))
                       | (place_slugs(conn, ("episode", episode_id), "props")
                          & place_slugs(conn, ("series", series_id), "cast")))
        if clash:
            raise CastConflict(f"The series already has places with the ids {clash}; delete this episode's copies "
                               "(and use the series' places) before adding it to the series")
        moved = _move_to_series(conn, "cast_characters", episode_id, series_id, (
            "The series already has characters with the ids {clash}; delete this episode's copies (and use "
            "the series' characters) before adding it to the series"))
        moved_props = _move_to_series(conn, "prop_items", episode_id, series_id, (
            "The series already has props or places with the ids {clash}; delete this episode's copies (and "
            "use the series' ones) before adding it to the series"))
        conn.execute("INSERT OR REPLACE INTO episode_series (episode_id, series_id, linked_at, linked_by) "
                     "VALUES (?, ?, ?, ?)", (episode_id, series_id, _now(), actor))
        audit(conn, actor, "series_link", series_id=series_id, episode_id=episode_id,
              details={"moved_characters": moved, "moved_props": moved_props,
                       "previous_series": current[0] if current else None})
    return {"episode_id": episode_id, "series_id": series_id, "moved_characters": moved, "moved_props": moved_props}


def _move_to_series(conn, table: str, episode_id: str, series_id: str, clash_message: str) -> list[str]:
    """Move the episode library's rows of ``table`` into the series library; the slugs moved."""
    own = [r[0] for r in conn.execute(f"SELECT slug FROM {table} WHERE library_kind = 'episode' AND library_id = ? "
                                      "ORDER BY slug", (episode_id,))]
    taken = {r[0] for r in conn.execute(f"SELECT slug FROM {table} WHERE library_kind = 'series' AND library_id = ?",
                                        (series_id,))}
    clash = sorted(slug for slug in own if slug in taken)
    if clash:
        raise CastConflict(clash_message.format(clash=clash))
    conn.execute(f"UPDATE {table} SET library_kind = 'series', library_id = ?, updated_at = ? "
                 "WHERE library_kind = 'episode' AND library_id = ?", (series_id, _now(), episode_id))
    return own


def place_slugs(conn, library: tuple[str, str], source: str) -> set[str]:
    """The place ids of a library: its reference places ("cast") or its props library places ("props").
    A shot's ``place`` names one of either, so an id is never used by both."""
    if source == "cast":
        sql = ("SELECT c.slug FROM cast_characters c JOIN cast_reference_kinds r ON r.character_id = c.character_id "
               "WHERE c.library_kind = ? AND c.library_id = ? AND r.kind = 'place'")
    else:
        sql = "SELECT slug FROM prop_items WHERE library_kind = ? AND library_id = ? AND kind = 'place'"
    return {r[0] for r in conn.execute(sql, library)}


# ------------------------------------------------------------------------------------- characters

def _character_row(conn, character_id: str) -> dict:
    """The cast_characters row with its ``kind`` (character, place or outfit) and an outfit's
    ``wearer_id`` (the character it is linked to; None for any other entry)."""
    row = conn.execute("SELECT * FROM cast_characters WHERE character_id = ?", (character_id,)).fetchone()
    if not row:
        raise CastNotFound(f"Character {character_id} not found")
    ref = conn.execute("SELECT kind, wearer_id FROM cast_reference_kinds WHERE character_id = ?",
                       (character_id,)).fetchone()
    return {**dict(row), "kind": ref["kind"] if ref else CHARACTER_KIND, "wearer_id": ref["wearer_id"] if ref else None}


def _version_row(conn, character_id: str, version: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM cast_versions WHERE character_id = ? AND version = ?",
                       (character_id, version)).fetchone()
    if not row:
        raise CastNotFound(f"Version {version} of character {character_id} not found")
    return row


def _reopen_view(row: sqlite3.Row | dict | None) -> dict:
    """A version's reopen state (cast_sheet_reopens row, or none: not reopened)."""
    if not row or not row["sheet_reopen"]:
        return {"sheet_reopen": False, "sheet_reopen_at": None, "sheet_reopen_by": None, "sheet_reopen_images": []}
    try:
        archived = [str(i) for i in json.loads(row["archived_images"] or "[]")]
    except ValueError:
        archived = []
    return {"sheet_reopen": True, "sheet_reopen_at": row["reopened_at"], "sheet_reopen_by": row["reopened_by"],
            "sheet_reopen_images": archived}


def _reopen(conn, character_id: str, version: int) -> dict:
    return _reopen_view(conn.execute("SELECT * FROM cast_sheet_reopens WHERE character_id = ? AND version = ?",
                                     (character_id, version)).fetchone())


def _unique_slug(conn, kind: str, library_id: str, wanted: str, also_taken: frozenset | set = frozenset()) -> str:
    taken = {r[0] for r in conn.execute(
        "SELECT slug FROM cast_characters WHERE library_kind = ? AND library_id = ?", (kind, library_id))}
    taken |= set(also_taken)
    if wanted not in taken:
        return wanted
    for n in range(2, 100):
        candidate = f"{wanted[:29]}-{n}"
        if candidate not in taken:
            return candidate
    raise CastConflict("Too many characters with this name")


def _character_fields(name: str, role: str, description: str, outfit: str, slug: str | None,
                      body_type: str | None = None, sheet_pose: str | None = None,
                      episode_id: str | None = None) -> dict:
    fields = {"name": _clean(name, "Name", NAME_MAX, required=True), "role": _clean(role, "Role", ROLE_MAX),
              "description": _clean(description, "Description", DESCRIPTION_MAX),
              "outfit": _clean(outfit, "Outfit", OUTFIT_MAX), "slug": None,
              "body": _body_fields(body_type, sheet_pose, episode_id)}
    if slug is not None:
        fields["slug"] = str(slug).strip().lower()
        if not SLUG_RE.match(fields["slug"]):
            raise CastError(f"Character id {fields['slug']!r} must be lower-case letters, digits and dashes (max 32)")
    return fields


def _show_body_presets(episode_id: str | None) -> dict:
    from hfvg.show_profile import ShowProfileError, resolve_show_profile

    try:
        return resolve_show_profile(episode_id).body_presets
    except ShowProfileError as e:
        raise CastError(f"The episode's show profile does not load: {e}") from None


def body_types(episode_id: str | None = None) -> tuple[str, ...]:
    """The body types a character may have: the built-ins, then the body presets of the episode's show
    (None: the deployment's show profile). A show.json that does not load is refused, not skipped."""
    return BODY_TYPES + tuple(p for p in _show_body_presets(episode_id) if p not in BODY_TYPES)


def body_presets(episode_id: str | None = None) -> list[dict]:
    """Every body type with its label and where it comes from (``built-in``, or ``show`` for the show's
    own presets and the built-ins it reframes)."""
    presets = _show_body_presets(episode_id)
    rows = [{"value": b, "label": presets[b].label if b in presets else BODY_LABELS[b],
             "source": "show" if b in presets else "built-in"} for b in BODY_TYPES]
    return rows + [{"value": k, "label": p.label, "source": "show"} for k, p in presets.items()
                   if k not in BODY_TYPES]


def _body_fields(body_type: Any, sheet_pose: Any, episode_id: str | None = None) -> dict:
    """The body type and sheet pose a request sets (None leaves that one as it is). A body type is a
    built-in one or a body preset of the episode's show (body_types)."""
    fields: dict[str, str] = {}
    if body_type is not None:
        wanted = body_type.strip().lower() if isinstance(body_type, str) else None
        if wanted not in BODY_TYPES:
            allowed = body_types(episode_id)
            if not (wanted and BODY_TYPE_RE.match(wanted) and wanted in allowed):
                raise CastError(f"Body type must be one of: {', '.join(allowed)}")
        fields["body_type"] = wanted
    if sheet_pose is not None:
        fields["sheet_pose"] = _clean(sheet_pose, "Sheet pose", POSE_MAX)
    return fields


def _body(conn, character_id: str) -> dict:
    """The character's body type and sheet pose (a character without a row is humanoid, no own pose)."""
    row = conn.execute("SELECT body_type, sheet_pose FROM cast_character_bodies WHERE character_id = ?",
                       (character_id,)).fetchone()
    if not row:
        return {"body_type": DEFAULT_BODY_TYPE, "sheet_pose": ""}
    return {"body_type": row["body_type"], "sheet_pose": row["sheet_pose"]}


def _set_body(conn, character_id: str, fields: dict, actor: str | None) -> dict:
    """Store the body fields that differ from the character's, inside the caller's transaction.
    Returns what changed."""
    current = _body(conn, character_id)
    changes = {k: v for k, v in fields.items() if current[k] != v}
    if changes:
        body = {**current, **changes}
        conn.execute("INSERT INTO cast_character_bodies (character_id, body_type, sheet_pose, updated_by, updated_at) "
                     "VALUES (?, ?, ?, ?, ?) ON CONFLICT(character_id) DO UPDATE SET body_type = excluded.body_type, "
                     "sheet_pose = excluded.sheet_pose, updated_by = excluded.updated_by, "
                     "updated_at = excluded.updated_at",
                     (character_id, body["body_type"], body["sheet_pose"], actor, _now()))
    return changes


def _count_kind(conn, library: tuple[str, str], asset_kind: str) -> int:
    if asset_kind == CHARACTER_KIND:
        return conn.execute("SELECT COUNT(*) FROM cast_characters c WHERE c.library_kind = ? AND c.library_id = ? AND "
                            "NOT EXISTS (SELECT 1 FROM cast_reference_kinds r WHERE r.character_id = c.character_id)",
                            library).fetchone()[0]
    return conn.execute("SELECT COUNT(*) FROM cast_characters c JOIN cast_reference_kinds r ON "
                        "r.character_id = c.character_id WHERE c.library_kind = ? AND c.library_id = ? AND r.kind = ?",
                        (*library, asset_kind)).fetchone()[0]


def _insert_character(conn, library: tuple[str, str], fields: dict, actor: str | None,
                      episode_id: str | None, *, asset_kind: str = CHARACTER_KIND, wearer_id: str | None = None) -> str:
    """The character row (or place or outfit: ``asset_kind``) and its version 1, inside the caller's
    transaction. Returns the character id. A place's id is also kept clear of the props library's places."""
    kind, library_id = library
    cid = _new_id("ch")
    now = _now()
    count = _count_kind(conn, library, asset_kind)
    if asset_kind == CHARACTER_KIND and count >= MAX_CHARACTERS_PER_LIBRARY:
        raise CastConflict(f"This cast already has {count} characters (the limit is {MAX_CHARACTERS_PER_LIBRARY})")
    if asset_kind != CHARACTER_KIND and count >= MAX_REFERENCES_PER_KIND:
        raise CastConflict(f"This library already has {count} {asset_kind}s (the limit is {MAX_REFERENCES_PER_KIND})")
    prop_places = place_slugs(conn, library, "props") if asset_kind == "place" else set()
    slug = fields["slug"]
    if slug is not None:
        taken = conn.execute("SELECT character_id FROM cast_characters WHERE library_kind = ? AND library_id = ? "
                             "AND slug = ?", (kind, library_id, slug)).fetchone()
        if taken:
            other = _character_row(conn, taken[0])["kind"]
            if other == CHARACTER_KIND:
                raise CastConflict(f"A character with the id {slug!r} already exists in this cast")
            raise CastConflict(f"A {other} with the id {slug!r} already exists in this library")
        if slug in prop_places:
            raise CastConflict(f"The props library already has a place with the id {slug!r}; use it, or pick "
                               "another id")
    else:
        slug = _unique_slug(conn, kind, library_id, slugify(fields["name"]), prop_places)
    conn.execute("INSERT INTO cast_characters (character_id, library_kind, library_id, slug, name, role, "
                 "description, created_by, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (cid, kind, library_id, slug, fields["name"], fields["role"], fields["description"], actor, now, now))
    conn.execute("INSERT INTO cast_versions (character_id, version, label, outfit, created_by, created_at, "
                 "updated_at) VALUES (?, 1, 'Default', ?, ?, ?, ?)", (cid, fields["outfit"], actor, now, now))
    if asset_kind != CHARACTER_KIND:
        conn.execute("INSERT INTO cast_reference_kinds (character_id, kind, wearer_id, created_at, updated_at) "
                     "VALUES (?, ?, ?, ?, ?)", (cid, asset_kind, wearer_id, now, now))
        audit(conn, actor, "reference_create", episode_id=episode_id, character_id=cid,
              series_id=library_id if kind == "series" else None,
              details={"kind": asset_kind, "slug": slug, "name": fields["name"],
                       **({"wearer_id": wearer_id} if wearer_id else {})})
        return cid
    body = _set_body(conn, cid, fields.get("body") or {}, actor)
    audit(conn, actor, "character_create", episode_id=episode_id, character_id=cid,
          series_id=library_id if kind == "series" else None,
          details={"slug": slug, "name": fields["name"], "role": fields["role"], **body})
    return cid


def create_character(library: tuple[str, str], name: str, role: str = "", description: str = "",
                     slug: str | None = None, actor: str | None = None, *, episode_id: str | None = None,
                     outfit: str = "", body_type: str | None = None, sheet_pose: str | None = None) -> dict:
    """A new character (with version 1) in the library. An explicit slug that is taken is refused;
    a slug made from the name gets a number when taken. Without a body type it is humanoid."""
    fields = _character_fields(name, role, description, outfit, slug, body_type, sheet_pose,
                               _show_episode(library, episode_id))
    with connect() as conn, _tx(conn):
        cid = _insert_character(conn, library, fields, actor, episode_id)
    return get_character(cid)


def _show_episode(library: tuple[str, str], episode_id: str | None) -> str | None:
    """The episode whose show profile names the body presets: the request's, else the library's own
    episode (a series library without an episode reads the deployment's profile)."""
    return episode_id or (library[1] if library[0] == "episode" else None)


def _character_episode(character_id: str) -> str | None:
    """The episode of a character in an episode's own library (None: a series library, or no such
    character: the update then reports that)."""
    with connect() as conn:
        row = conn.execute("SELECT library_kind, library_id FROM cast_characters WHERE character_id = ?",
                           (character_id,)).fetchone()
    return row[1] if row and row[0] == "episode" else None


def create_character_with_upload(library: tuple[str, str], name: str, role: str, description: str, data: bytes, *,
                                 filename: str | None, attestation: dict, actor: str | None,
                                 episode_id: str | None = None, body_type: str | None = None,
                                 sheet_pose: str | None = None) -> dict:
    """A new character whose version 1 starts from a reference picture, in one step. The picture gets
    the checks of add_upload first; the character, its version and the picture (primary) are then
    recorded in one transaction, so a refused picture leaves no character and a refused character
    no picture record."""
    fields = _character_fields(name, role, description, "", None, body_type, sheet_pose,
                               _show_episode(library, episode_id))
    info = inspect_image(data)
    with connect() as conn:
        with _tx(conn):
            cid = _insert_character(conn, library, fields, actor, episode_id)
            image_id, _ = _store_image(conn, cid, 1, data, info, role=UPLOAD_ROLE, source="upload", actor=actor,
                                       filename=filename, attestation=attestation, primary=True)
            audit(conn, actor, "image_upload", episode_id=episode_id, character_id=cid, image_id=image_id,
                  details=_upload_details(1, info, filename, attestation))
    ensure_thumb(info["sha256"], info["ext"])
    return get_character(cid)


def find_character(library: tuple[str, str], slug: str) -> dict | None:
    """The character with this id in the library (a place or an outfit is not a character: None)."""
    with connect() as conn:
        row = conn.execute("SELECT character_id FROM cast_characters c WHERE library_kind = ? AND library_id = ? "
                           "AND slug = ? AND NOT EXISTS (SELECT 1 FROM cast_reference_kinds r WHERE "
                           "r.character_id = c.character_id)", (library[0], library[1], slug)).fetchone()
    return get_character(row[0]) if row else None


# ------------------------------------------------------------------------------- places and outfits

def _reference_kind(kind: Any) -> str:
    if kind not in REFERENCE_KINDS:
        raise CastError(f"kind must be one of {', '.join(REFERENCE_KINDS)}")
    return kind


def _reference_fields(name: str, description: str, details: str, slug: str | None) -> dict:
    fields = _character_fields(name, "", description, details, slug)
    fields["body"] = {}
    return fields


def _wearer(conn, library: tuple[str, str], kind: str, wearer_id: Any) -> str | None:
    """The character an outfit is linked to: a character of the same library (None: not linked)."""
    if wearer_id in (None, ""):
        return None
    if kind != "outfit":
        raise CastError("Only an outfit is linked to a character")
    try:
        row = _character_row(conn, str(wearer_id))
    except CastNotFound:
        raise CastError("An outfit is linked to a character of the same cast") from None
    if row["kind"] != CHARACTER_KIND or (row["library_kind"], row["library_id"]) != tuple(library):
        raise CastError("An outfit is linked to a character of the same cast")
    return row["character_id"]


def create_reference(library: tuple[str, str], kind: str, name: str, description: str = "", details: str = "",
                     slug: str | None = None, actor: str | None = None, *, episode_id: str | None = None,
                     wearer_id: str | None = None) -> dict:
    """A new place or outfit (``kind``) with version 1 in the library, made and locked like a character:
    ``details`` are its version's own words (the outfit text of a character version). An outfit may be
    linked to a character of the library (``wearer_id``); only that character may then wear it."""
    kind = _reference_kind(kind)
    fields = _reference_fields(name, description, details, slug)
    with connect() as conn, _tx(conn):
        wearer = _wearer(conn, library, kind, wearer_id)
        cid = _insert_character(conn, library, fields, actor, episode_id, asset_kind=kind, wearer_id=wearer)
    return get_character(cid)


def create_reference_with_upload(library: tuple[str, str], kind: str, name: str, description: str, data: bytes, *,
                                 filename: str | None, attestation: dict, actor: str | None,
                                 episode_id: str | None = None, wearer_id: str | None = None) -> dict:
    """A new place or outfit whose version 1 starts from a reference photo, in one step (as
    create_character_with_upload)."""
    kind = _reference_kind(kind)
    fields = _reference_fields(name, description, "", None)
    info = inspect_image(data)
    with connect() as conn:
        with _tx(conn):
            wearer = _wearer(conn, library, kind, wearer_id)
            cid = _insert_character(conn, library, fields, actor, episode_id, asset_kind=kind, wearer_id=wearer)
            image_id, _ = _store_image(conn, cid, 1, data, info, role=UPLOAD_ROLE, source="upload", actor=actor,
                                       filename=filename, attestation=attestation, primary=True)
            audit(conn, actor, "image_upload", episode_id=episode_id, character_id=cid, image_id=image_id,
                  details=_upload_details(1, info, filename, attestation))
    ensure_thumb(info["sha256"], info["ext"])
    return get_character(cid)


def set_wearer(character_id: str, wearer_id: str | None, actor: str | None = None,
               episode_id: str | None = None) -> dict:
    """Link an outfit to a character of its library, or unlink it (None). Shots already planned keep
    their picks; the next plan checks them again."""
    with connect() as conn, _tx(conn):
        row = _character_row(conn, character_id)
        if row["kind"] != "outfit":
            raise CastError("Only an outfit is linked to a character")
        wearer = _wearer(conn, (row["library_kind"], row["library_id"]), "outfit", wearer_id)
        if wearer != row["wearer_id"]:
            conn.execute("UPDATE cast_reference_kinds SET wearer_id = ?, updated_at = ? WHERE character_id = ?",
                         (wearer, _now(), character_id))
            audit(conn, actor, "outfit_wearer", episode_id=episode_id, character_id=character_id,
                  details={"before": row["wearer_id"], "after": wearer})
    return get_character(character_id)


def list_references(library: tuple[str, str], kind: str | None = None) -> list[dict]:
    """The places and outfits of the library (``kind``: only that kind), oldest first."""
    kinds = REFERENCE_KINDS if kind is None else (_reference_kind(kind),)
    with connect() as conn:
        ids = [r[0] for r in conn.execute(
            "SELECT c.character_id FROM cast_characters c JOIN cast_reference_kinds r ON r.character_id = "
            f"c.character_id WHERE c.library_kind = ? AND c.library_id = ? AND r.kind IN ({', '.join('?' for _ in kinds)}) "
            "ORDER BY c.created_at, c.slug", (*library, *kinds))]
    return [get_character(cid) for cid in ids]


def find_reference(library: tuple[str, str], kind: str, slug: str) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT c.character_id FROM cast_characters c JOIN cast_reference_kinds r ON "
                           "r.character_id = c.character_id WHERE c.library_kind = ? AND c.library_id = ? AND "
                           "c.slug = ? AND r.kind = ?", (*library, slug, _reference_kind(kind))).fetchone()
    return get_character(row[0]) if row else None


def reference_sheet(kind: str, episode_id: str | None = None):
    """The show profile's sheet of a place or an outfit (show_profile.ReferenceSheet) for the episode
    (None: the deployment's show profile). A show.json that does not load is refused."""
    from hfvg.show_profile import ShowProfileError, resolve_show_profile

    try:
        return resolve_show_profile(episode_id).reference_sheet(_reference_kind(kind))
    except ShowProfileError as e:
        raise CastError(f"The episode's show profile does not load: {e}") from None


def view_role(view_id: str) -> str:
    return VIEW_ROLE_PREFIX + view_id


def _further_roles(character: dict, episode_id: str | None, *, strict: bool = True) -> tuple[str, ...]:
    """The sheet pictures made from the picked main picture: a character's turnaround and head sheet, or
    a place's or outfit's further views (the show's sheet views after the first). ``strict``: a show
    profile that does not load is refused, else the neutral sheet's views count."""
    kind = character.get("kind") or CHARACTER_KIND
    if kind == CHARACTER_KIND:
        return (*TURNAROUND_ROLES, HEAD_ROLE)
    try:
        sheet = reference_sheet(kind, _show_episode((character["library_kind"], character["library_id"]), episode_id))
    except CastError:
        if strict:
            raise
        from hfvg.show_profile import NEUTRAL_REFERENCE_SHEETS
        sheet = NEUTRAL_REFERENCE_SHEETS[kind]
    return tuple(view_role(v.id) for v in sheet.views[1:])


def asset_words(character: dict, description: str, details: str) -> str:
    """The prompt sentence of a character, place or outfit with these words."""
    kind = character.get("kind") or CHARACTER_KIND
    if kind == CHARACTER_KIND:
        return character_clause(character["name"], description, details)
    return reference_clause(kind, character["name"], description, details)


def update_character(character_id: str, *, name: str | None = None, role: str | None = None,
                     description: str | None = None, actor: str | None = None,
                     episode_id: str | None = None, body_type: str | None = None,
                     sheet_pose: str | None = None) -> dict:
    """Edit name, role, description, body type or sheet pose. Locked versions keep the description
    they were locked with and their sheet pictures; the body type and pose frame sheets made later."""
    changes: dict[str, str] = {}
    if name is not None:
        changes["name"] = _clean(name, "Name", NAME_MAX, required=True)
    if role is not None:
        changes["role"] = _clean(role, "Role", ROLE_MAX)
    if description is not None:
        changes["description"] = _clean(description, "Description", DESCRIPTION_MAX)
    show_episode = episode_id
    if show_episode is None and isinstance(body_type, str) and body_type.strip().lower() not in BODY_TYPES:
        show_episode = _character_episode(character_id)
    body = _body_fields(body_type, sheet_pose, show_episode)
    with connect() as conn, _tx(conn):
        if _character_row(conn, character_id)["kind"] != CHARACTER_KIND and body:
            raise CastError("A place or an outfit has no body type or sheet pose")
        body = _set_body(conn, character_id, body, actor)
        if changes or body:
            sets = "".join(f"{k} = ?, " for k in changes)
            conn.execute(f"UPDATE cast_characters SET {sets}updated_at = ? WHERE character_id = ?",
                         (*changes.values(), _now(), character_id))
            audit(conn, actor, "character_update", episode_id=episode_id, character_id=character_id,
                  details={**changes, **body})
    return get_character(character_id)


def delete_character(character_id: str, actor: str | None = None, *, force: bool = False, reason: str = "",
                     episode_id: str | None = None) -> dict:
    """Delete a character and its images. A character with a locked version is protected: only an
    admin request with force and a reason removes it (the API decides who may force)."""
    with connect() as conn:
        row = _character_row(conn, character_id)
        locked = [r[0] for r in conn.execute("SELECT version FROM cast_versions WHERE character_id = ? AND locked = 1",
                                             (character_id,))]
        if locked and not force:
            raise CastConflict(f"{row['name']} has locked character sheets (versions {locked}); locked sheets "
                               "are protected and cannot be deleted")
        if locked and not reason.strip():
            raise CastError("A reason is required to remove a character with locked sheets")
        images = conn.execute("SELECT image_id, sha256, ext, status FROM cast_images WHERE character_id = ?",
                              (character_id,)).fetchall()
        archived = [i["image_id"] for i in images if i["status"] == ARCHIVED]
        with _tx(conn):
            conn.execute("DELETE FROM cast_images WHERE character_id = ?", (character_id,))
            conn.execute("DELETE FROM cast_versions WHERE character_id = ?", (character_id,))
            conn.execute("DELETE FROM cast_sheet_jobs WHERE character_id = ? AND status IN ('completed', 'failed')",
                         (character_id,))
            conn.execute("DELETE FROM character_voices WHERE character_id = ?", (character_id,))
            conn.execute("DELETE FROM cast_character_bodies WHERE character_id = ?", (character_id,))
            conn.execute("DELETE FROM cast_sheet_reopens WHERE character_id = ?", (character_id,))
            conn.execute("DELETE FROM cast_reference_kinds WHERE character_id = ?", (character_id,))
            unlinked = [r[0] for r in conn.execute("SELECT character_id FROM cast_reference_kinds WHERE wearer_id = ?",
                                                   (character_id,))]
            conn.execute("UPDATE cast_reference_kinds SET wearer_id = NULL, updated_at = ? WHERE wearer_id = ?",
                         (_now(), character_id))
            conn.execute("DELETE FROM cast_characters WHERE character_id = ?", (character_id,))
            audit(conn, actor, "character_delete_forced" if locked else "character_delete", episode_id=episode_id,
                  character_id=character_id,
                  details={"slug": row["slug"], "name": row["name"], "images": len(images),
                           **({"kind": row["kind"]} if row["kind"] != CHARACTER_KIND else {}),
                           **({"outfits_unlinked": unlinked} if unlinked else {}),
                           **({"reason": reason.strip(), "locked_versions": locked} if locked else {}),
                           **({"archived_files_kept": archived} if archived else {})})
        for img in images:
            if img["status"] != ARCHIVED:  # an archived sheet picture's file is never removed
                _remove_unreferenced_file(conn, img["sha256"], img["ext"])
    return {"deleted": character_id, "images_removed": len(images)}


def list_characters(library: tuple[str, str]) -> list[dict]:
    """The characters of the library, oldest first (its places and outfits: list_references)."""
    with connect() as conn:
        ids = [r[0] for r in conn.execute(
            "SELECT character_id FROM cast_characters c WHERE library_kind = ? AND library_id = ? AND NOT EXISTS "
            "(SELECT 1 FROM cast_reference_kinds r WHERE r.character_id = c.character_id) "
            "ORDER BY created_at, slug", library)]
    return [get_character(cid) for cid in ids]


def get_character(character_id: str) -> dict:
    with connect() as conn:
        row = _character_row(conn, character_id)
        versions = conn.execute("SELECT * FROM cast_versions WHERE character_id = ? ORDER BY version",
                                (character_id,)).fetchall()
        images = conn.execute("SELECT * FROM cast_images WHERE character_id = ? ORDER BY created_at, image_id",
                              (character_id,)).fetchall()
        jobs = conn.execute("SELECT * FROM cast_sheet_jobs WHERE character_id = ? ORDER BY created_at, job_id",
                            (character_id,)).fetchall()
        reopens = {r["version"]: r for r in conn.execute("SELECT * FROM cast_sheet_reopens WHERE character_id = ?",
                                                          (character_id,))}
        revisions = _lock_revisions(conn, character_id)
        body = _body(conn, character_id)
    out = {**row, **body}
    out["versions"] = []
    for v in versions:
        vd = dict(v)
        vd["locked"] = bool(vd["locked"])
        vd.update(_reopen_view(reopens.get(v["version"])))
        vd["images"] = [_image_view(dict(i)) for i in images if i["version"] == v["version"]]
        vd["sheet_jobs"] = [dict(j) for j in jobs if j["version"] == v["version"]]
        vd["lock_revisions"] = [r for r in revisions if r.get("version") == v["version"]]
        vd["clause"] = version_clause(out, vd)
        out["versions"].append(vd)
    out["default_version"] = default_version_number(out["versions"])
    return out


def _image_view(row: dict) -> dict:
    row["is_primary"] = bool(row["is_primary"])
    row["placeholder"] = bool(row["placeholder"])
    if row.get("attestation"):
        try:
            row["attestation"] = json.loads(row["attestation"])
        except ValueError:
            pass
    return row


def default_version_number(versions: list[dict]) -> int:
    """The lowest locked version, else the lowest version (1). Locking a later outfit never changes
    the look of shots that did not pick one."""
    locked = [v["version"] for v in versions if v.get("locked")]
    if locked:
        return min(locked)
    return min((v["version"] for v in versions), default=1)


def version_clause(character: dict, version: dict) -> str:
    """The prompt sentence for this character version: the locked description once locked."""
    if version.get("locked") and version.get("locked_description"):
        return version["locked_description"]
    return asset_words(character, character.get("description") or "", version.get("outfit") or "")


def create_version(character_id: str, *, label: str = "", outfit: str = "", derive_from_version: int | None = None,
                   actor: str | None = None, episode_id: str | None = None) -> dict:
    """A new version (outfit) of the character. ``derive_from_version`` must be a LOCKED version of the
    same character: its locked master is the identity reference of the new sheet (never scene stills)."""
    label = _clean(label, "Label", LABEL_MAX) or "New outfit"
    outfit = _clean(outfit, "Outfit", OUTFIT_MAX)
    now = _now()
    with connect() as conn, _tx(conn):
        _character_row(conn, character_id)
        if derive_from_version is not None:
            src = _version_row(conn, character_id, int(derive_from_version))
            if not src["locked"]:
                raise CastConflict(f"Version {derive_from_version} is not locked yet; a new outfit is derived "
                                   "from a locked (approved) character sheet")
            if not any(i["role"] == MASTER_ROLE for i in _locked_images(conn, character_id, int(derive_from_version))):
                raise CastConflict(f"Version {derive_from_version} has no locked master image to derive from")
        n = conn.execute("SELECT COALESCE(MAX(version), 0) + 1 FROM cast_versions WHERE character_id = ?",
                         (character_id,)).fetchone()[0]
        conn.execute("INSERT INTO cast_versions (character_id, version, label, outfit, derived_from_version, "
                     "created_by, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                     (character_id, n, label, outfit, derive_from_version, actor, now, now))
        audit(conn, actor, "version_create", episode_id=episode_id, character_id=character_id,
              details={"version": n, "label": label, "derived_from_version": derive_from_version})
    return get_version(character_id, n)


def get_version(character_id: str, version: int) -> dict:
    character = get_character(character_id)
    for v in character["versions"]:
        if v["version"] == int(version):
            return {**v, "character": {k: character[k] for k in ("character_id", "slug", "name", "role",
                                                                 "description", "library_kind", "library_id")}}
    raise CastNotFound(f"Version {version} of {character['name']} not found")


def update_version(character_id: str, version: int, *, label: str | None = None, outfit: str | None = None,
                   actor: str | None = None, episode_id: str | None = None) -> dict:
    changes: dict[str, str] = {}
    if label is not None:
        changes["label"] = _clean(label, "Label", LABEL_MAX)
    if outfit is not None:
        changes["outfit"] = _clean(outfit, "Outfit", OUTFIT_MAX)
    with connect() as conn, _tx(conn):
        row = _version_row(conn, character_id, version)
        if row["locked"] and changes:
            raise CastConflict(f"Version {version} is locked; create a new version to change it")
        if changes:
            sets = ", ".join(f"{k} = ?" for k in changes)
            conn.execute(f"UPDATE cast_versions SET {sets}, updated_at = ? WHERE character_id = ? AND version = ?",
                         (*changes.values(), _now(), character_id, version))
            audit(conn, actor, "version_update", episode_id=episode_id, character_id=character_id,
                  details={"version": version, **changes})
    return get_version(character_id, version)


def _require_unlocked(conn, character_id: str, version: int, *, sheet: bool = False) -> sqlite3.Row:
    """The version row when it may change. A locked version refuses, except a sheet step (``sheet``)
    while an admin has reopened its sheet pictures (reopen_sheets): its words, uploads and lock stay."""
    row = _version_row(conn, character_id, version)
    if row["locked"]:
        if sheet and _reopen(conn, character_id, version)["sheet_reopen"]:
            return row
        raise CastConflict(f"Version {version} is locked (approved); locked character sheets cannot be changed. "
                           "Create a new version for a new outfit.")
    return row


# ------------------------------------------------------------------------------------- images

def inspect_image(data: bytes, *, max_bytes: int | None = None, min_px: int | None = None) -> dict:
    """Validate an image upload: PNG, JPG or WebP that really decodes, not animated, each side at
    least ``min_px`` and at most ``max_bytes``. Returns format, ext, mime, width, height, bytes, sha256."""
    from PIL import Image, UnidentifiedImageError

    max_bytes = max_upload_bytes() if max_bytes is None else max_bytes
    min_px = min_image_px() if min_px is None else min_px
    if not data:
        raise CastError("The file is empty")
    if len(data) > max_bytes:
        raise UploadTooLarge(f"The image is {len(data) / 1_048_576:.1f} MB; the limit is "
                             f"{max_bytes / 1_048_576:.0f} MB")
    damaged = "This image is damaged or incomplete and cannot be read"
    try:
        probe = Image.open(io.BytesIO(data))
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, Image.DecompressionBombError):
        raise CastError("This file is not a readable PNG, JPG or WebP image") from None
    with probe:
        fmt = probe.format
        if fmt not in ALLOWED_FORMATS:
            raise CastError(f"Only PNG, JPG and WebP images are accepted (this file is {fmt or 'another format'})")
        try:
            probe.verify()
        except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
            raise CastError(damaged) from None
    try:
        with Image.open(io.BytesIO(data)) as img:
            if getattr(img, "is_animated", False) and getattr(img, "n_frames", 1) > 1:
                raise CastError("Animated images are not accepted; upload a still image")
            width, height = img.size
            if width * height > MAX_PIXELS:
                raise CastError(f"The image is {width}x{height} px; keep it under {MAX_PIXELS // 1_000_000} megapixels")
            img.load()  # full decode: a truncated or corrupt file fails here
    except CastError:
        raise
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
        raise CastError(damaged) from None
    if min(width, height) < min_px:
        raise CastError(f"The image is {width}x{height} px; each side must be at least {min_px} px: choose a bigger one")
    ext, mime = ALLOWED_FORMATS[fmt]
    return {"format": fmt, "ext": ext, "mime": mime, "width": width, "height": height, "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest()}


def validate_attestation(rights: Any, depicts_real_person: Any, likeness_consent: Any, note: Any = "") -> dict:
    """The rights attestation every upload needs. Real people only with the likeness-consent
    attestation (the person agreed to their likeness being used)."""
    def flag(value: Any, field: str) -> bool:
        if isinstance(value, bool):
            return value
        text = str(value or "").strip().lower()
        if text in ("true", "1", "yes", "on"):
            return True
        if text in ("false", "0", "no", "off", ""):
            return False
        raise CastError(f"{field} must be true or false")

    rights_value = str(rights or "").strip().lower()
    if rights_value not in RIGHTS_VALUES:
        raise CastError("Confirm the image is yours to use: you made it (original) or you own the rights (owned)")
    real = flag(depicts_real_person, "depicts_real_person")
    consent = flag(likeness_consent, LIKENESS_CONSENT)
    if real and not consent:
        raise CastError("Images of a real person need that person's consent: confirm likeness consent, or "
                        "upload an original character instead")
    return {"rights": rights_value, "depicts_real_person": real, LIKENESS_CONSENT: consent,
            "note": _clean(note, "Note", 300), "attested_at": _now()}


def image_file(sha256: str, ext: str) -> Path:
    return cast_root() / "images" / sha256[:2] / f"{sha256}.{ext}"


def thumb_file(sha256: str) -> Path:
    return cast_root() / "thumbs" / f"{sha256}.jpg"


def _write_once(path: Path, data: bytes) -> None:
    """Content-addressed write: an existing file is never overwritten."""
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    tmp.write_bytes(data)
    os.chmod(tmp, 0o640)
    try:
        os.link(tmp, path)  # fails if another writer won the race; the content is identical
    except FileExistsError:
        pass
    except OSError:  # a filesystem without hard links: an atomic rename (identical content if raced)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def ensure_thumb(sha256: str, ext: str) -> Path:
    from PIL import Image, ImageOps
    out = thumb_file(sha256)
    if out.exists():
        return out
    with Image.open(image_file(sha256, ext)) as img:
        img = ImageOps.exif_transpose(img)
        img.thumbnail((THUMB_PX, THUMB_PX))
        buf = io.BytesIO()
        img.convert("RGB").save(buf, "JPEG", quality=85)
    _write_once(out, buf.getvalue())
    return out


def _store_image(conn, character_id: str, version: int, data: bytes, info: dict, *, role: str, source: str,
                 actor: str | None, filename: str | None = None, attestation: dict | None = None,
                 job_id: str | None = None, placeholder: bool = False, primary: bool = False) -> tuple[str, bool]:
    """(image_id, created). The same bytes for the same version return the existing row; an archived
    sheet picture is never made active again."""
    existing = conn.execute("SELECT image_id, status FROM cast_images WHERE character_id = ? AND version = ? "
                            "AND sha256 = ?", (character_id, version, info["sha256"])).fetchone()
    if existing:
        if existing["status"] == ARCHIVED:
            raise CastConflict("This picture is one of the archived sheet pictures of this look; archived "
                               "pictures stay archived, so make a new one")
        if existing["status"] != "active":
            conn.execute("UPDATE cast_images SET status = 'active', role = ? WHERE image_id = ?",
                         (role, existing["image_id"]))
        return existing["image_id"], False
    _write_once(image_file(info["sha256"], info["ext"]), data)
    image_id = _new_id("ci")
    conn.execute(
        "INSERT INTO cast_images (image_id, character_id, version, role, status, sha256, ext, mime, width, height, "
        "bytes, is_primary, placeholder, source, job_id, original_filename, attestation, created_by, created_at) "
        "VALUES (?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (image_id, character_id, version, role, info["sha256"], info["ext"], info["mime"], info["width"],
         info["height"], info["bytes"], int(primary), int(placeholder), source, job_id,
         (filename or "")[:200] or None, json.dumps(attestation, sort_keys=True) if attestation else None,
         actor, _now()))
    return image_id, True


def add_upload(character_id: str, version: int, data: bytes, *, filename: str | None, attestation: dict,
               actor: str | None, primary: bool | None = None, episode_id: str | None = None) -> dict:
    """Store a validated reference upload for a character version (deduplicated by sha256)."""
    info = inspect_image(data)
    with connect() as conn:
        with _tx(conn):
            _character_row(conn, character_id)
            _require_unlocked(conn, character_id, version)
            uploads = conn.execute("SELECT COUNT(*), SUM(is_primary) FROM cast_images WHERE character_id = ? AND "
                                   "version = ? AND role = ? AND status = 'active'",
                                   (character_id, version, UPLOAD_ROLE)).fetchone()
            count, primaries = uploads[0], uploads[1] or 0
            existing = conn.execute("SELECT image_id FROM cast_images WHERE character_id = ? AND version = ? AND "
                                    "sha256 = ? AND status = 'active'",
                                    (character_id, version, info["sha256"])).fetchone()
            if not existing and count >= MAX_UPLOADS_PER_VERSION:
                raise CastConflict(f"This version already has {count} reference images (the limit is "
                                   f"{MAX_UPLOADS_PER_VERSION}); delete one first")
            make_primary = bool(primary) or (primaries == 0 and not existing)
            image_id, created = _store_image(conn, character_id, version, data, info, role=UPLOAD_ROLE,
                                             source="upload", actor=actor, filename=filename,
                                             attestation=attestation, primary=False)
            if make_primary:
                conn.execute("UPDATE cast_images SET is_primary = (image_id = ?) WHERE character_id = ? AND "
                             "version = ? AND role = ?", (image_id, character_id, version, UPLOAD_ROLE))
            audit(conn, actor, "image_upload" if created else "image_upload_duplicate", episode_id=episode_id,
                  character_id=character_id, image_id=image_id,
                  details=_upload_details(version, info, filename, attestation))
    ensure_thumb(info["sha256"], info["ext"])
    return {**get_image(image_id), "duplicate": not created}


def _upload_details(version: int, info: dict, filename: str | None, attestation: dict) -> dict:
    return {"version": version, "sha256": info["sha256"], "bytes": info["bytes"], "width": info["width"],
            "height": info["height"], "format": info["format"], "filename": (filename or "")[:200],
            "attestation": attestation}


def add_generated_image(character_id: str, version: int, data: bytes, *, role: str, job_id: str,
                        placeholder: bool, actor: str | None = None, episode_id: str | None = None) -> dict:
    """Store a generated sheet image (refused once the version is locked, unless an admin reopened its
    sheet pictures). Master options keep accumulating; a sheet view replaces the earlier active image
    of the same view (an archived one stays as it is)."""
    if role not in (OPTION_ROLE, *TURNAROUND_ROLES, HEAD_ROLE, MASTER_ROLE) and not is_view_role(role):
        raise CastError(f"Unknown sheet image role {role!r}")
    # paid output is already spent: the same floor as the ref QC (>= 256 px), not the upload minimum
    info = inspect_image(data, max_bytes=max(max_upload_bytes(), 40 * 1024 * 1024), min_px=256)
    with connect() as conn:
        with _tx(conn):
            is_character = _character_row(conn, character_id)["kind"] == CHARACTER_KIND
            if (is_character and is_view_role(role)) or (not is_character and role in (*TURNAROUND_ROLES, HEAD_ROLE)):
                raise CastError(f"Sheet image role {role!r} does not belong to this kind of sheet")
            if _require_unlocked(conn, character_id, version, sheet=True)["locked"]:
                planned = conn.execute("SELECT created_at FROM cast_sheet_jobs WHERE job_id = ?", (job_id,)).fetchone()
                if planned and planned["created_at"] < _reopen(conn, character_id, version)["sheet_reopen_at"]:
                    raise CastConflict(f"Sheet job {job_id} was planned before the sheet pictures were reopened; "
                                       "its picture is not added to the new sheet")
            if role != OPTION_ROLE:
                conn.execute("UPDATE cast_images SET status = 'discarded' WHERE character_id = ? AND version = ? "
                             "AND role = ? AND status = 'active'", (character_id, version, role))
            image_id, _created = _store_image(conn, character_id, version, data, info, role=role, source="generated",
                                              actor=actor, job_id=job_id, placeholder=placeholder)
            _refresh_stage(conn, character_id, version, episode_id)
            audit(conn, actor, "sheet_image_add", episode_id=episode_id, character_id=character_id,
                  image_id=image_id, details={"version": version, "role": role, "job_id": job_id,
                                              "sha256": info["sha256"], "placeholder": placeholder})
    ensure_thumb(info["sha256"], info["ext"])
    return get_image(image_id)


def get_image(image_id: str) -> dict:
    with connect() as conn:
        row = conn.execute("SELECT * FROM cast_images WHERE image_id = ?", (image_id,)).fetchone()
    if not row:
        raise CastNotFound(f"Image {image_id} not found")
    return _image_view(dict(row))


def image_library(image_id: str) -> tuple[str, str] | None:
    """The cast library ((kind, id)) of the image's character; None when there is no such image."""
    with connect() as conn:
        row = conn.execute("SELECT c.library_kind, c.library_id FROM cast_images i JOIN cast_characters c "
                           "ON c.character_id = i.character_id WHERE i.image_id = ?", (image_id,)).fetchone()
    return (row[0], row[1]) if row else None


def image_path(image: dict) -> Path:
    return image_file(image["sha256"], image["ext"])


def set_primary(character_id: str, version: int, image_id: str, actor: str | None = None,
                episode_id: str | None = None) -> dict:
    with connect() as conn, _tx(conn):
        _require_unlocked(conn, character_id, version)
        row = conn.execute("SELECT role FROM cast_images WHERE image_id = ? AND character_id = ? AND version = ? "
                           "AND status = 'active'", (image_id, character_id, version)).fetchone()
        if not row or row["role"] != UPLOAD_ROLE:
            raise CastNotFound("That upload is not part of this version")
        conn.execute("UPDATE cast_images SET is_primary = (image_id = ?) WHERE character_id = ? AND version = ? "
                     "AND role = ?", (image_id, character_id, version, UPLOAD_ROLE))
        audit(conn, actor, "image_primary", episode_id=episode_id, character_id=character_id, image_id=image_id,
              details={"version": version})
    return get_image(image_id)


def delete_image(image_id: str, actor: str | None = None, *, character_id: str | None = None,
                 episode_id: str | None = None) -> dict:
    """Delete an upload or an unlocked sheet image (its file too, unless another row uses it). Images
    of a locked version are protected; while an admin has its sheet pictures reopened, its new sheet
    pictures and options can be deleted, never its uploads or the archived pictures."""
    with connect() as conn:
        row = conn.execute("SELECT * FROM cast_images WHERE image_id = ?", (image_id,)).fetchone()
        if not row or (character_id and row["character_id"] != character_id):
            raise CastNotFound(f"Image {image_id} not found")
        with _tx(conn):
            if row["status"] == ARCHIVED:
                raise CastConflict("Archived sheet pictures are kept; they cannot be deleted")
            _require_unlocked(conn, row["character_id"], row["version"], sheet=row["role"] != UPLOAD_ROLE)
            conn.execute("DELETE FROM cast_images WHERE image_id = ?", (image_id,))
            if row["role"] == UPLOAD_ROLE and row["is_primary"]:
                nxt = conn.execute("SELECT image_id FROM cast_images WHERE character_id = ? AND version = ? AND "
                                   "role = ? AND status = 'active' ORDER BY created_at LIMIT 1",
                                   (row["character_id"], row["version"], UPLOAD_ROLE)).fetchone()
                if nxt:
                    conn.execute("UPDATE cast_images SET is_primary = 1 WHERE image_id = ?", (nxt[0],))
            _refresh_stage(conn, row["character_id"], row["version"], episode_id)
            audit(conn, actor, "image_delete", episode_id=episode_id, character_id=row["character_id"],
                  image_id=image_id, details={"version": row["version"], "role": row["role"],
                                              "sha256": row["sha256"]})
        removed = _remove_unreferenced_file(conn, row["sha256"], row["ext"])
    return {"deleted": image_id, "file_removed": removed}


def file_in_use(conn, sha256: str) -> bool:
    """A cast picture, a prop/place photo, a Universe reference photo, a mood board image, a
    picture a live mood board job made or a first-frame option still uses the stored file (they
    share the image store)."""
    return conn.execute("SELECT 1 FROM cast_images WHERE sha256 = ? UNION ALL "
                        "SELECT 1 FROM prop_images WHERE sha256 = ? UNION ALL "
                        "SELECT 1 FROM universe_photos WHERE sha256 = ? UNION ALL "
                        "SELECT 1 FROM universe_board_images WHERE sha256 = ? UNION ALL "
                        "SELECT 1 FROM universe_board_jobs WHERE sha256 = ? UNION ALL "
                        "SELECT 1 FROM concept_frame_options WHERE sha256 = ? LIMIT 1",
                        (sha256, sha256, sha256, sha256, sha256, sha256)).fetchone() is not None


def _remove_unreferenced_file(conn, sha256: str, ext: str) -> bool:
    """Remove the file, its thumbnail and every composite built from it once no row uses the image."""
    if file_in_use(conn, sha256):
        return False
    image_file(sha256, ext).unlink(missing_ok=True)
    thumb_file(sha256).unlink(missing_ok=True)
    comp_dir = cast_root() / "composites"
    if comp_dir.is_dir():
        for meta in comp_dir.glob("*.json"):
            try:
                sources = json.loads(meta.read_text(encoding="utf-8")).get("sources", [])
            except (OSError, ValueError):
                continue
            if sha256 in sources:
                meta.with_suffix(".png").unlink(missing_ok=True)
                meta.unlink(missing_ok=True)
    return True


# ------------------------------------------------------------------------------------- sheets

def _refresh_stage(conn, character_id: str, version: int, episode_id: str | None = None) -> str:
    """The version's sheet stage from its active images (none -> options_ready -> master_picked ->
    turnaround_ready: the master and every further picture, _further_roles). Locked versions keep their
    stage, unless their sheet pictures are reopened."""
    row = _version_row(conn, character_id, version)
    if row["locked"] and not _reopen(conn, character_id, version)["sheet_reopen"]:
        return row["sheet_stage"]
    roles = {r[0] for r in conn.execute("SELECT role FROM cast_images WHERE character_id = ? AND version = ? AND "
                                        "status = 'active'", (character_id, version))}
    further = _further_roles(_character_row(conn, character_id), episode_id, strict=False)
    if MASTER_ROLE in roles and all(r in roles for r in further):
        stage = "turnaround_ready"
    elif MASTER_ROLE in roles:
        stage = "master_picked"
    elif OPTION_ROLE in roles:
        stage = "options_ready"
    else:
        stage = "none"
    conn.execute("UPDATE cast_versions SET sheet_stage = ?, updated_at = ? WHERE character_id = ? AND version = ?",
                 (stage, _now(), character_id, version))
    return stage


def pick_master(character_id: str, version: int, image_id: str, actor: str | None = None,
                episode_id: str | None = None) -> dict:
    """Make one master option the version's master (front full-body). The turnaround is built from it."""
    with connect() as conn, _tx(conn):
        _require_unlocked(conn, character_id, version, sheet=True)
        row = conn.execute("SELECT * FROM cast_images WHERE image_id = ? AND character_id = ? AND version = ? "
                           "AND status = 'active'", (image_id, character_id, version)).fetchone()
        if not row or row["role"] not in (OPTION_ROLE, MASTER_ROLE):
            raise CastNotFound("That image is not one of this version's master options")
        conn.execute("UPDATE cast_images SET role = ? WHERE character_id = ? AND version = ? AND role = ? AND "
                     "status = 'active'", (OPTION_ROLE, character_id, version, MASTER_ROLE))
        conn.execute("UPDATE cast_images SET role = ? WHERE image_id = ?", (MASTER_ROLE, image_id))
        # a new master makes the old turnaround (or further views) stale
        conn.execute(f"UPDATE cast_images SET status = 'discarded' WHERE character_id = ? AND version = ? AND "
                     f"{_FURTHER_SQL} AND status = 'active'",
                     (character_id, version, *TURNAROUND_ROLES, HEAD_ROLE))
        stage = _refresh_stage(conn, character_id, version, episode_id)
        audit(conn, actor, "sheet_pick_master", episode_id=episode_id, character_id=character_id,
              image_id=image_id, details={"version": version, "sha256": row["sha256"]})
    return {"version": version, "master_image_id": image_id, "sheet_stage": stage}


def reject_sheet(character_id: str, version: int, stage: str, actor: str | None = None,
                 episode_id: str | None = None) -> dict:
    """Throw away the master options ("options"), the turnaround or a place's or outfit's further views
    ("turnaround") or the whole sheet ("all") before lock, or while an admin has the sheet pictures
    reopened (the archived pictures are never touched), so it can be generated again."""
    if stage == "options":
        roles = (OPTION_ROLE,)
    elif stage == "turnaround":
        roles = (*TURNAROUND_ROLES, HEAD_ROLE)
    elif stage == "all":
        roles = (OPTION_ROLE, MASTER_ROLE, *TURNAROUND_ROLES, HEAD_ROLE)
    else:
        raise CastError("stage must be options, turnaround or all")
    views = " OR role LIKE 'view\\_%' ESCAPE '\\'" if stage != "options" else ""
    with connect() as conn, _tx(conn):
        _require_unlocked(conn, character_id, version, sheet=True)
        marks = ",".join("?" for _ in roles)
        cur = conn.execute(f"UPDATE cast_images SET status = 'discarded' WHERE character_id = ? AND version = ? AND "
                           f"status = 'active' AND (role IN ({marks}){views})", (character_id, version, *roles))
        new_stage = _refresh_stage(conn, character_id, version, episode_id)
        audit(conn, actor, "sheet_reject", episode_id=episode_id, character_id=character_id,
              details={"version": version, "stage": stage, "images": cur.rowcount})
    return {"version": version, "discarded": cur.rowcount, "sheet_stage": new_stage}


def _lock_snapshot(character: dict, version: sqlite3.Row | dict, images: list) -> dict:
    """What a lock covers: the character id, the version's text (the locked description carries the
    name and description as locked) and the sheet image hashes. Renaming the character later does
    not touch a locked version. A place or an outfit adds its kind and its further views (by role);
    a character's snapshot has neither, so its lock hash is what it always was."""
    by_role = {i["role"]: i["sha256"] for i in images}
    snapshot = {
        "character_id": character["character_id"],
        "slug": character["slug"],
        "version": version["version"],
        "label": version["label"],
        "outfit": version["outfit"],
        "derived_from_version": version["derived_from_version"],
        "locked_description": version["locked_description"],
        "images": [{"role": r, "sha256": by_role[r]} for r in IDENTITY_ORDER if r in by_role],
    }
    kind = character.get("kind") or CHARACTER_KIND
    if kind != CHARACTER_KIND:
        snapshot["kind"] = kind
        snapshot["images"] += [{"role": r, "sha256": by_role[r]} for r in sorted(by_role) if is_view_role(r)]
    return snapshot


def lock_hash(snapshot: dict) -> str:
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _active_sheet(conn, character_id: str, version: int) -> list[sqlite3.Row]:
    return conn.execute(f"SELECT * FROM cast_images WHERE character_id = ? AND version = ? AND status = 'active' "
                        f"AND {_SHEET_SQL}", (character_id, version, *SHEET_ROLES)).fetchall()


def _locked_images(conn, character_id: str, version: int) -> list[sqlite3.Row]:
    """The sheet pictures the version's lock hash covers: its active sheet, or while an admin has its
    sheet pictures reopened, the pictures the reopen archived."""
    reopen = _reopen(conn, character_id, version)
    if not reopen["sheet_reopen"]:
        return _active_sheet(conn, character_id, version)
    ids = reopen["sheet_reopen_images"]
    if not ids:
        return []
    marks = ", ".join("?" for _ in ids)
    return conn.execute(f"SELECT * FROM cast_images WHERE character_id = ? AND version = ? AND status = ? "
                        f"AND image_id IN ({marks})", (character_id, version, ARCHIVED, *ids)).fetchall()


def locked_sheet(version: dict) -> list[dict]:
    """The sheet pictures of a locked version (a get_character version) in identity order: its active
    sheet, or while its sheet pictures are reopened, the archived ones its lock still covers. [] for an
    unlocked version."""
    if not version.get("locked"):
        return []
    images = version.get("images") or []
    if version.get("sheet_reopen"):
        kept = set(version.get("sheet_reopen_images") or [])
        pool = [i for i in images if i.get("image_id") in kept and i.get("status") == ARCHIVED]
    else:
        pool = [i for i in images if i.get("status") == "active"]
    return sorted((i for i in pool if is_sheet_role(i.get("role"))), key=lambda i: _role_rank(i["role"]))


def _running_sheet_jobs(conn, character_id: str, version: int) -> list[str]:
    """Sheet jobs of the version in flight: queued, running, or paid and waiting for the reconciler."""
    return [r[0] for r in conn.execute("SELECT job_id FROM cast_sheet_jobs WHERE character_id = ? AND version = ? "
                                       "AND status IN ('queued', 'running', 'pending_reconcile') ORDER BY job_id",
                                       (character_id, version))]


def _sheet_list(images: list) -> list[dict]:
    """Image id, role and sha256 of sheet pictures in identity order (what the audit log keeps)."""
    return [{"image_id": i["image_id"], "role": i["role"], "sha256": i["sha256"]}
            for i in sorted(images, key=lambda i: _role_rank(i["role"]))]


def approve_version(character_id: str, version: int, actor: str | None = None, *,
                    allow_placeholder: bool = False, episode_id: str | None = None) -> dict:
    """Lock the version: the master and the full turnaround (front, 3/4, side, back, head sheet) must be
    there. Records the locked description and a content hash; from now on nothing in the version
    changes, and its sheet images are the identity refs of every still with this character."""
    with connect() as conn, _tx(conn):
        character = _character_row(conn, character_id)
        row = _require_unlocked(conn, character_id, version)
        images = _active_sheet(conn, character_id, version)
        have = {i["role"] for i in images}
        missing = [r for r in (MASTER_ROLE, *_further_roles(character, episode_id)) if r not in have]
        if missing:
            what = "character sheet" if character["kind"] == CHARACTER_KIND else f"{character['kind']} sheet"
            raise CastConflict(f"The {what} is not complete yet: " + ", ".join(_role_label(r) for r in missing))
        if not allow_placeholder and any(i["placeholder"] for i in images):
            raise CastConflict("This sheet has dry-run placeholder images; generate the real sheet before locking")
        locked_description = asset_words(character, character["description"], row["outfit"])
        now = _now()
        conn.execute("UPDATE cast_versions SET locked_description = ? WHERE character_id = ? AND version = ?",
                     (locked_description, character_id, version))
        row = _version_row(conn, character_id, version)
        snapshot = _lock_snapshot(character, row, images)
        digest = lock_hash(snapshot)
        conn.execute("UPDATE cast_versions SET locked = 1, locked_at = ?, locked_by = ?, lock_hash = ?, "
                     "updated_at = ? WHERE character_id = ? AND version = ?",
                     (now, actor, digest, now, character_id, version))
        audit(conn, actor, "version_lock", episode_id=episode_id, character_id=character_id,
              details={"version": version, "lock_hash": digest, "images": snapshot["images"]})
    return get_version(character_id, version)


def revise_locked_version(character_id: str, version: int, *, description: str, outfit: str | None = None,
                          reason: str, actor: str | None = None, episode_id: str | None = None) -> dict:
    """Rewrite the words a locked version holds: its locked description becomes the character's name with
    ``description`` and the outfit (``outfit``, else the version's own), and the lock hash is made again
    over the same sheet pictures. An admin's decision (the API checks who asks), recorded with the
    reason and both texts in the audit log. A lock that no longer verifies is refused, so a revision
    never re-blesses a changed sheet. A run's planned shots keep the old words until its plans are
    resynced (hfvg.plan_resync)."""
    description = _clean(description, "Description", DESCRIPTION_MAX, required=True)
    reason = _clean(reason, "Reason", REASON_MAX, required=True)
    if outfit is not None:
        outfit = _clean(outfit, "Outfit", OUTFIT_MAX)
    problems = verify_lock(character_id, version)
    if problems:
        raise CastConflict("This lock cannot be revised: " + "; ".join(problems))
    with connect() as conn, _tx(conn):
        character = _character_row(conn, character_id)
        row = _version_row(conn, character_id, version)
        if not row["locked"]:
            raise CastConflict(f"Version {version} is not locked; change it directly")
        images = _locked_images(conn, character_id, version)
        if lock_hash(_lock_snapshot(character, row, images)) != row["lock_hash"]:
            raise CastConflict(f"{character['name']} v{version}: the locked sheet no longer matches its lock hash")
        new_outfit = row["outfit"] if outfit is None else outfit
        clause = asset_words(character, description, new_outfit)
        if clause == row["locked_description"] and new_outfit == row["outfit"]:
            raise CastError(f"Version {version} is already locked with these words")
        conn.execute("UPDATE cast_versions SET outfit = ?, locked_description = ? WHERE character_id = ? AND version = ?",
                     (new_outfit, clause, character_id, version))
        digest = lock_hash(_lock_snapshot(character, _version_row(conn, character_id, version), images))
        conn.execute("UPDATE cast_versions SET lock_hash = ?, updated_at = ? WHERE character_id = ? AND version = ?",
                     (digest, _now(), character_id, version))
        audit(conn, actor, LOCK_REVISE_ACTION, episode_id=episode_id, character_id=character_id,
              details={"version": version, "reason": reason,
                       "before": {"locked_description": row["locked_description"], "outfit": row["outfit"],
                                  "lock_hash": row["lock_hash"]},
                       "after": {"locked_description": clause, "outfit": new_outfit, "lock_hash": digest}})
    return get_version(character_id, version)


def _lock_revisions(conn, character_id: str) -> list[dict]:
    rows = conn.execute("SELECT timestamp, actor, details FROM cast_audit_log WHERE character_id = ? AND action = ? "
                        "ORDER BY id", (character_id, LOCK_REVISE_ACTION)).fetchall()
    return [{"at": r["timestamp"], "by": r["actor"], **json.loads(r["details"])} for r in rows]


def _role_label(role: str) -> str:
    if is_view_role(role):
        return role[len(VIEW_ROLE_PREFIX):].replace("_", " ") + " view"
    return {"master": "master (front full body)", "turnaround_front": "front view",
            "turnaround_three_quarter": "3/4 view", "turnaround_side": "side view",
            "turnaround_back": "back view", "head_sheet": "head sheet"}.get(role, role)


def verify_lock(character_id: str, version: int) -> list[str]:
    """Problems with a locked version: hash mismatch (rows changed) or files changed/missing on disk.
    While its sheet pictures are reopened, the archived pictures the lock still covers are checked."""
    with connect() as conn:
        character = _character_row(conn, character_id)
        row = _version_row(conn, character_id, version)
        if not row["locked"]:
            return []
        images = _locked_images(conn, character_id, version)
    problems = []
    if lock_hash(_lock_snapshot(character, row, images)) != row["lock_hash"]:
        problems.append(f"{character['name']} v{version}: the locked sheet no longer matches its lock hash")
    for img in images:
        path = image_file(img["sha256"], img["ext"])
        if not path.is_file():
            problems.append(f"{character['name']} v{version}: locked {img['role']} image is missing on disk")
        elif hashlib.sha256(path.read_bytes()).hexdigest() != img["sha256"]:
            problems.append(f"{character['name']} v{version}: locked {img['role']} image changed on disk")
    return problems


def reopen_sheets(character_id: str, version: int, *, reason: str, actor: str | None = None,
                  episode_id: str | None = None) -> dict:
    """Open the sheet pictures of a locked look to be replaced: an admin's decision (the API checks who
    asks), with a reason. Its active sheet pictures are archived (kept, never deleted): they stay its
    identity refs and what its lock hash covers until relock_sheets. The look stays locked with the same
    words, outfit, uploads and lock hash; only the sheet steps (options, pick, turnaround, reject) open
    up, through the same estimate, approval and balance gate as any sheet. Options left over from the
    first sheet are discarded. Refused when the version is not locked, its lock no longer verifies, it
    is already reopened or sheet pictures of it are being made."""
    reason = _clean(reason, "Reason", REASON_MAX, required=True)
    problems = verify_lock(character_id, version)
    with connect() as conn, _tx(conn):
        character = _character_row(conn, character_id)
        row = _version_row(conn, character_id, version)
        if not row["locked"]:
            raise CastConflict(f"Version {version} is not locked; change the sheet directly")
        if _reopen(conn, character_id, version)["sheet_reopen"]:
            raise CastConflict(f"The sheet pictures of version {version} are already open to be replaced")
        if problems:
            raise CastConflict("This lock cannot be reopened: " + "; ".join(problems))
        if _running_sheet_jobs(conn, character_id, version):
            raise CastConflict(f"Sheet pictures of version {version} are being made right now; wait for them")
        images = _active_sheet(conn, character_id, version)
        if lock_hash(_lock_snapshot(character, row, images)) != row["lock_hash"]:
            raise CastConflict(f"{character['name']} v{version}: the locked sheet no longer matches its lock hash")
        archived = _sheet_list(images)
        ids = [i["image_id"] for i in archived]
        if ids:
            conn.execute(f"UPDATE cast_images SET status = ? WHERE image_id IN ({', '.join('?' for _ in ids)})",
                         (ARCHIVED, *ids))
        options = conn.execute("UPDATE cast_images SET status = 'discarded' WHERE character_id = ? AND version = ? "
                               "AND role = ? AND status = 'active'", (character_id, version, OPTION_ROLE)).rowcount
        now = _now()
        conn.execute("INSERT INTO cast_sheet_reopens (character_id, version, sheet_reopen, reopened_at, reopened_by, "
                     "archived_images, updated_at) VALUES (?, ?, 1, ?, ?, ?, ?) ON CONFLICT(character_id, version) "
                     "DO UPDATE SET sheet_reopen = 1, reopened_at = excluded.reopened_at, "
                     "reopened_by = excluded.reopened_by, archived_images = excluded.archived_images, "
                     "updated_at = excluded.updated_at", (character_id, version, now, actor, json.dumps(ids), now))
        conn.execute("UPDATE cast_versions SET sheet_stage = 'none', updated_at = ? WHERE character_id = ? AND "
                     "version = ?", (now, character_id, version))
        audit(conn, actor, SHEET_REOPEN_ACTION, episode_id=episode_id, character_id=character_id,
              details={"version": version, "reason": reason, "lock_hash": row["lock_hash"], "archived": archived,
                       "options_discarded": options})
    return get_version(character_id, version)


def _close_reopen(conn, character_id: str, version: int) -> None:
    conn.execute("UPDATE cast_sheet_reopens SET sheet_reopen = 0, reopened_at = NULL, reopened_by = NULL, "
                 "archived_images = NULL, updated_at = ? WHERE character_id = ? AND version = ?",
                 (_now(), character_id, version))


def relock_sheets(character_id: str, version: int, *, reason: str, actor: str | None = None,
                  allow_placeholder: bool = False, episode_id: str | None = None) -> dict:
    """Lock the new sheet pictures of a reopened look: an admin's decision (the API checks who asks),
    with a reason. The new sheet must be complete (master, turnaround, head sheet), with no sheet
    picture still being made and no dry-run placeholder unless ``allow_placeholder``, and the archived
    pictures must still verify against the lock. The lock hash is made again over the new sheet with
    the same locked words (the locked description is not rewritten); the archived pictures stay
    archived."""
    reason = _clean(reason, "Reason", REASON_MAX, required=True)
    problems = verify_lock(character_id, version)
    with connect() as conn, _tx(conn):
        character = _character_row(conn, character_id)
        row = _version_row(conn, character_id, version)
        if not row["locked"] or not _reopen(conn, character_id, version)["sheet_reopen"]:
            raise CastConflict(f"The sheet pictures of version {version} are not open to be replaced")
        if problems:
            raise CastConflict("The archived sheet no longer matches its lock: " + "; ".join(problems))
        if _running_sheet_jobs(conn, character_id, version):
            raise CastConflict("Sheet pictures of this version are still being made; wait for them")
        images = _active_sheet(conn, character_id, version)
        have = {i["role"] for i in images}
        missing = [r for r in (MASTER_ROLE, *_further_roles(character, episode_id)) if r not in have]
        if missing:
            raise CastConflict("The new sheet is not complete yet: " + ", ".join(_role_label(r) for r in missing))
        if not allow_placeholder and any(i["placeholder"] for i in images):
            raise CastConflict("The new sheet has dry-run placeholder images; generate the real sheet before locking")
        archived = _locked_images(conn, character_id, version)
        before = row["lock_hash"]
        if lock_hash(_lock_snapshot(character, row, archived)) != before:
            raise CastConflict(f"{character['name']} v{version}: the archived sheet no longer matches its lock hash")
        digest = lock_hash(_lock_snapshot(character, row, images))
        conn.execute("UPDATE cast_versions SET lock_hash = ?, sheet_stage = 'turnaround_ready', updated_at = ? "
                     "WHERE character_id = ? AND version = ?", (digest, _now(), character_id, version))
        _close_reopen(conn, character_id, version)
        audit(conn, actor, SHEET_RELOCK_ACTION, episode_id=episode_id, character_id=character_id,
              details={"version": version, "reason": reason,
                       "before": {"lock_hash": before, "images": _sheet_list(archived)},
                       "after": {"lock_hash": digest, "images": _sheet_list(images)}})
    return get_version(character_id, version)


def cancel_reopen_sheets(character_id: str, version: int, *, reason: str, actor: str | None = None,
                         episode_id: str | None = None) -> dict:
    """Put a reopened look's archived sheet pictures back in force, unchanged (an admin's decision, with
    a reason): only while no new sheet picture or option is active and none is being made. The lock
    is again the one it had before the reopen."""
    reason = _clean(reason, "Reason", REASON_MAX, required=True)
    problems = verify_lock(character_id, version)
    with connect() as conn, _tx(conn):
        character = _character_row(conn, character_id)
        row = _version_row(conn, character_id, version)
        reopen = _reopen(conn, character_id, version)
        if not row["locked"] or not reopen["sheet_reopen"]:
            raise CastConflict(f"The sheet pictures of version {version} are not open to be replaced")
        if problems:
            raise CastConflict("The archived sheet no longer matches its lock: " + "; ".join(problems))
        if _running_sheet_jobs(conn, character_id, version):
            raise CastConflict("Sheet pictures of this version are being made; wait for them")
        fresh = conn.execute(f"SELECT COUNT(*) FROM cast_images WHERE character_id = ? AND version = ? AND "
                             f"status = 'active' AND (role = ? OR {_SHEET_SQL})",
                             (character_id, version, OPTION_ROLE, *SHEET_ROLES)).fetchone()[0]
        if fresh:
            raise CastConflict("New sheet pictures were made since the sheet was reopened; start the sheet over "
                               "first, or lock the new sheet")
        archived = _locked_images(conn, character_id, version)
        if len(archived) != len(reopen["sheet_reopen_images"]) or \
                lock_hash(_lock_snapshot(character, row, archived)) != row["lock_hash"]:
            raise CastConflict(f"{character['name']} v{version}: the archived sheet no longer matches its lock hash")
        ids = [i["image_id"] for i in archived]
        if ids:
            conn.execute(f"UPDATE cast_images SET status = 'active' WHERE image_id IN "
                         f"({', '.join('?' for _ in ids)})", ids)
        conn.execute("UPDATE cast_versions SET sheet_stage = 'turnaround_ready', updated_at = ? WHERE "
                     "character_id = ? AND version = ?", (_now(), character_id, version))
        _close_reopen(conn, character_id, version)
        audit(conn, actor, SHEET_REOPEN_CANCEL_ACTION, episode_id=episode_id, character_id=character_id,
              details={"version": version, "reason": reason, "lock_hash": row["lock_hash"],
                       "restored": _sheet_list(archived)})
    return get_version(character_id, version)


# ------------------------------------------------------------------------------------- sheet jobs

def record_sheet_job(job: dict) -> None:
    now = _now()
    with connect() as conn, _tx(conn):
        conn.execute(
            "INSERT OR IGNORE INTO cast_sheet_jobs (job_id, character_id, version, stage, view, attempt, episode_id, "
            "workflow_id, status, estimated_usd_micros, requested_by, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?)",
            (job["job_id"], job["character_id"], job["version"], job["stage"], job["view"], job["attempt"],
             job["episode_id"], job.get("workflow_id"), job.get("estimated_usd_micros"), job.get("requested_by"),
             now, now))


def update_sheet_job(job_id: str, *, status: str, image_id: str | None = None, error: str | None = None) -> None:
    with connect() as conn, _tx(conn):
        conn.execute("UPDATE cast_sheet_jobs SET status = ?, image_id = COALESCE(?, image_id), error = ?, "
                     "updated_at = ? WHERE job_id = ?", (status, image_id, (error or None) and error[:500],
                                                         _now(), job_id))


def sheet_jobs(character_id: str, version: int) -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM cast_sheet_jobs WHERE character_id = ? AND version = ? "
                            "ORDER BY created_at, job_id", (character_id, version)).fetchall()
    return [dict(r) for r in rows]


def next_attempt(character_id: str, version: int, view: str) -> int:
    """The next attempt number of one sheet view (job ids are never reused, even after a reject)."""
    with connect() as conn:
        row = conn.execute("SELECT COALESCE(MAX(attempt), 0) FROM cast_sheet_jobs WHERE character_id = ? AND "
                           "version = ? AND view = ?", (character_id, version, view)).fetchone()
    return int(row[0]) + 1


def active_sheet_jobs(character_id: str, version: int) -> list[dict]:
    return [j for j in sheet_jobs(character_id, version) if j["status"] in ("queued", "running")]


def paid_job_count(character_id: str, version: int) -> int:
    with connect() as conn:
        row = conn.execute("SELECT COUNT(*) FROM cast_sheet_jobs WHERE character_id = ? AND version = ? AND "
                           "status != 'refused'", (character_id, version)).fetchone()
    return int(row[0])


# ------------------------------------------------------------------------------------- identity refs

def identity_images(character: dict, version: dict, *, live: bool) -> tuple[list[dict], list[str]]:
    """(images, notes): the identity refs of one character version, most useful first.

    Locked: its sheet images (master, head sheet, 3/4, side, back, front), the archived ones while an
    admin has them reopened (locked_sheet). Not locked: the active reference uploads (primary first).
    Live plans never use dry-run placeholder images."""
    notes: list[str] = []
    images = [i for i in version.get("images") or [] if i.get("status") == "active"]
    if version.get("locked"):
        chosen = locked_sheet(version)
    else:
        chosen = sorted((i for i in images if i["role"] == UPLOAD_ROLE),
                        key=lambda i: (not i.get("is_primary"), i.get("created_at") or "", i["image_id"]))
        if not chosen and any(is_sheet_role(i["role"]) for i in images):
            what = "character sheet" if character.get("kind", CHARACTER_KIND) == CHARACTER_KIND else "sheet"
            notes.append(f"{character['name']}: the {what} is not approved yet, so it is not used")
    if live and any(i.get("placeholder") for i in chosen):
        notes.append(f"{character['name']}: dry-run placeholder images are not used in a live run")
        chosen = [i for i in chosen if not i.get("placeholder")]
    present = []
    for img in chosen:
        if image_file(img["sha256"], img["ext"]).is_file():
            present.append(img)
        else:
            notes.append(f"{character['name']}: reference image {img['image_id']} is missing on disk")
    return present, notes
