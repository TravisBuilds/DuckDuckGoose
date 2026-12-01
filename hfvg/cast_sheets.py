"""Character sheet jobs: what each paid image of a character sheet asks the still model for (pure
planning, no spend; the paid call is hfvg.activities.cast_sheet through the guarded still path).

Flow for one character version (an outfit):

1. ``options``: 2-4 front full-body master options from the description (text), or 1-4 from the
   version's primary reference upload (the upload is the identity reference), or, for a new outfit
   derived from a locked version, from that version's locked master (never from scene stills).
2. The creator picks one option: it becomes the master (hfvg.cast_store.pick_master).
3. ``turnaround``: front, 3/4, side and back full-body views plus a head sheet, each from the master.
4. The creator approves: the version is locked (hfvg.cast_store.approve_version) and its sheet
   images become the identity refs of every still with the character (hfvg.cast_plan).

Each picture is framed for the character's body type (the built-in SHEET_BODIES ``humanoid``,
``four_legged`` and ``other``, or a body preset of the episode's show: show profile ``body_presets``) or
the sheet pose the character has of its own. A sheet drawn from the description opens with the show's
sheet lead (``sheet.lead``).

A place or an outfit of the cast library (hfvg.cast_store reference assets) has the same steps: its
options are its main view (the first view of the show's ``sheet.place`` / ``sheet.outfit``, neutral
defaults in hfvg.show_profile), the picked option is its master, and its further views (``view_<id>``)
take the turnaround's place. Their prompts carry no character framing: a place sheet shows no people,
an outfit sheet shows the outfit on its own.

Before the lock any stage may be rejected and generated again; each try is a new attempt (new job
ids), so a paid job id is never reused. Only the server's still model (MODEL_PATH_STILL, the model
the REST provider routes) is used, and only when the model caps registry says it is routed.
"""

from __future__ import annotations

import hashlib
import io
import json
from typing import Any

from hfvg import cast_store
from hfvg.cast_prompt import NO_TEXT_CLAUSE
from hfvg.content_policy import hard_stop_terms, precheck_banned_words
from hfvg.show_profile import NEUTRAL_SHEET_LEAD, ShowProfileError, resolve_show_profile

STAGES = ("options", "turnaround")
TEXT_OPTIONS = (2, 4)
REF_OPTIONS = (1, 4)
DEFAULT_TEXT_OPTIONS = 3
DEFAULT_REF_OPTIONS = 2
TURNAROUND_VIEWS = ("turnaround_front", "turnaround_three_quarter", "turnaround_side", "turnaround_back",
                    "head_sheet")
SHEET_RESOLUTION = "2k"
SHEET_QUALITY = "medium"
BODY_ASPECTS = ("2:3", "3:4", "9:16", "1:1")
HEAD_ASPECTS = ("3:2", "4:3", "16:9", "1:1")
# Statuses of a model the server really routes stills through (hfvg.preflight refuses the rest).
ROUTED_STATUSES = ("active_default_still", "active_ref_generation", "active_routed", "active")
STYLE_MAX = 200
PLACEHOLDER_BODY = (768, 1152)
PLACEHOLDER_HEAD = (1152, 768)

BACKDROP = ("Plain light grey seamless background, even soft studio lighting, no props, no other "
            "characters.")
BODY_FRAME = ("Full body from head to feet, standing upright in a neutral relaxed pose, arms slightly "
              "away from the body, the whole figure centered in frame.")
VIEW_TEXT = {
    "turnaround_front": "Seen straight from the front, facing the camera.",
    "turnaround_three_quarter": "Seen from a three-quarter front angle, body turned about 45 degrees.",
    "turnaround_side": "Seen in full profile from the side.",
    "turnaround_back": "Seen from directly behind.",
}
HEAD_SHEET_TEXT = ("A head sheet: four head-and-shoulders views of the same character side by side, evenly "
                   "spaced: front, three-quarter, profile and back, neutral expression.")
# How a sheet frames each body type (hfvg.cast_store.BODY_TYPES): its full-body sentence, the aspect
# ratios of a full-body picture (most wanted first) and its head sheet sentence. Humanoid is the
# frame sheets always had; a character's own sheet pose replaces the full-body sentence.
SHEET_BODIES = {
    "humanoid": {"frame": BODY_FRAME, "aspects": BODY_ASPECTS, "head": HEAD_SHEET_TEXT,
                 "placeholder": PLACEHOLDER_BODY},
    "four_legged": {
        "frame": ("Full body, standing on all four legs in a neutral relaxed stance, the whole body and all "
                  "four legs in view, the whole figure centered in frame."),
        "aspects": ("3:2", "4:3", "16:9", "1:1"),
        "head": ("A head sheet: four views of the same character's head and neck side by side, evenly "
                 "spaced: front, three-quarter, profile and back, neutral expression."),
        "placeholder": (1152, 768),
    },
    "other": {
        "frame": ("Full body in a neutral resting pose natural to this character, the whole character in "
                  "view and centered in frame."),
        "aspects": ("1:1", "4:3", "3:4", "3:2", "2:3"),
        "head": ("A head sheet: four close views of the same character's head or face side by side, evenly "
                 "spaced: front, three-quarter, profile and back, neutral expression."),
        "placeholder": (960, 960),
    },
}


class SheetPlanError(cast_store.CastError):
    """A sheet request that cannot be planned (wrong stage, no master, model cannot do it...)."""


def sheet_model_path() -> str:
    from hfvg.config import still_model_path
    return still_model_path()


def check_sheet_model(model_path: str, refs_needed: int) -> Any:
    """The model's caps when the server routes it for stills and it takes ``refs_needed`` refs."""
    from hfvg import model_caps
    from hfvg.config import max_refs_for
    try:
        caps = model_caps.get_registry().resolve(model_path)
    except model_caps.UnknownModelError as e:
        raise SheetPlanError(f"The still model {model_path} is not in the model caps registry: {e}") from None
    if caps.status not in ROUTED_STATUSES:
        raise SheetPlanError(f"The still model {model_path} cannot be used for character sheets "
                             f"(status {caps.status}: not routed by the server's provider)")
    if refs_needed and max_refs_for(model_path) < refs_needed:
        raise SheetPlanError(f"The still model {model_path} takes {max_refs_for(model_path)} reference images; "
                             f"this step needs {refs_needed}")
    return caps


def pick_aspect(caps: Any, preferred: tuple[str, ...]) -> str:
    from hfvg.defaults import check_value
    for value in preferred:
        if check_value(caps, "aspect_ratio", value) is None:
            return value
    raise SheetPlanError(f"The still model accepts none of the aspect ratios {list(preferred)}")


def check_params(caps: Any, aspect_ratio: str) -> None:
    from hfvg.defaults import check_value
    for field, value in (("resolution", SHEET_RESOLUTION), ("quality", SHEET_QUALITY),
                         ("aspect_ratio", aspect_ratio)):
        why = check_value(caps, field, value)
        if why:
            raise SheetPlanError(f"Sheet {field} {value!r} is refused by the still model: {why}")


def episode_style(episode_id: str) -> str:
    """The episode prompt kit's ``style`` line (one line, at most STYLE_MAX characters; '' if none)."""
    from hfvg.paths import episode_dir
    path = episode_dir(episode_id) / "prompt_kit.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    style = data.get("style") if isinstance(data, dict) else None
    if not isinstance(style, str):
        return ""
    style = " ".join(style.split())
    return style[:STYLE_MAX].rsplit(" ", 1)[0] if len(style) > STYLE_MAX else style


def _style_sentence(style: str) -> str:
    return f"Visual style: {style.rstrip('.')}." if style else ""


def _join(*parts: str) -> str:
    return " ".join(p.strip() for p in parts if p and p.strip())


def sheet_body(character: dict, profile: Any = None) -> dict:
    """How the character's sheet pictures are framed: ``{"type", "frame", "aspects", "head",
    "placeholder"}`` of its body type: the show's body preset of that id when ``profile`` (a
    hfvg.show_profile.ShowProfile) has one, else the built-in one (humanoid when it has none or an
    unknown one); the frame is its own sheet pose when it has one."""
    kind = character.get("body_type")
    preset = profile.body_preset(kind) if profile is not None else None
    if preset is not None:
        body = {"type": kind, "frame": preset.frame, "aspects": preset.aspects, "head": preset.head,
                "placeholder": preset.placeholder}
    else:
        if kind not in SHEET_BODIES:
            kind = cast_store.DEFAULT_BODY_TYPE
        body = {"type": kind, **SHEET_BODIES[kind]}
    pose = " ".join(str(character.get("sheet_pose") or "").split()).rstrip(". ")
    if pose:
        body["frame"] = f"Full body, the whole figure centered in frame. Pose: {pose}."
    return body


def master_prompt(clause: str, mode: str, style: str, outfit: str = "", frame: str = BODY_FRAME,
                  lead: str = NEUTRAL_SHEET_LEAD) -> str:
    """A master option's prompt. ``lead`` (the show's ``sheet.lead``) opens a sheet drawn from the
    description; a sheet drawn from a reference image opens with what the image is."""
    if mode == "upload":
        lead = ("Character design reference. The reference image shows this character: keep their identity "
                "exactly (same face, proportions, colors and design details).")
    elif mode != "text":
        lead = ("Character design reference. The reference image is this character's approved master: keep "
                "the same face, body proportions, colors and identity"
                + (f", and change only the outfit to: {outfit.rstrip('.')}." if outfit else "."))
    return _join(lead, clause, frame, BACKDROP, _style_sentence(style), NO_TEXT_CLAUSE)


def view_prompt(view: str, clause: str, style: str, frame: str = BODY_FRAME, head: str = HEAD_SHEET_TEXT) -> str:
    lead = ("Character turnaround reference. The reference image is this character's approved master: keep "
            "the identity exactly (same face, proportions, colors and outfit).")
    if view == "head_sheet":
        return _join(lead, clause, head, BACKDROP, _style_sentence(style), NO_TEXT_CLAUSE)
    return _join(lead, clause, VIEW_TEXT[view], frame, BACKDROP, _style_sentence(style), NO_TEXT_CLAUSE)


def prompt_problems(prompt: str) -> list[str]:
    """Content-policy words in a sheet prompt (the character text is checked when it is written too)."""
    out = [f"hard-stop term {t!r}" for t in hard_stop_terms(prompt)]
    out += [f"banned word {w!r}" for w in precheck_banned_words(prompt)]
    return out


def _active(version: dict, role: str) -> list[dict]:
    return [i for i in version.get("images") or [] if i.get("role") == role and i.get("status") == "active"]


REFERENCE_NAMES = {"place": ("Location", "place"), "outfit": ("Wardrobe", "outfit")}
REFERENCE_BACKDROP = {
    "place": "No people and no characters in view.",
    "outfit": "Plain light grey seamless background, even soft studio lighting, no people, nothing else in view.",
}
REFERENCE_KEEP = {
    "place": "same layout, architecture, materials, colors and fixed details",
    "outfit": "same cut, materials, colors, fastenings and details",
}


def reference_master_prompt(kind: str, clause: str, mode: str, style: str, view_text: str, lead: str,
                            details: str = "") -> str:
    """A main view option of a place or an outfit: drawn from its description (``lead``, the show's sheet
    lead), from its reference photo, or from the locked main view of the version it is derived from."""
    title, noun = REFERENCE_NAMES[kind]
    if mode == "upload":
        lead = (f"{title} design reference. The reference image shows this {noun}: keep it exactly "
                f"({REFERENCE_KEEP[kind]}).")
    elif mode != "text":
        lead = (f"{title} design reference. The reference image is this {noun}'s approved main view: keep the "
                f"{REFERENCE_KEEP[kind]}" + (f", and change only: {details.rstrip('.')}." if details else "."))
    return _join(lead, clause, view_text, REFERENCE_BACKDROP[kind], _style_sentence(style), NO_TEXT_CLAUSE)


def reference_view_prompt(kind: str, clause: str, style: str, view_text: str) -> str:
    """A further view of a place or an outfit, from its picked main view."""
    title, noun = REFERENCE_NAMES[kind]
    lead = (f"{title} sheet reference. The reference image is this {noun}'s approved main view: keep it exactly "
            f"the same ({REFERENCE_KEEP[kind]}).")
    return _join(lead, clause, view_text, REFERENCE_BACKDROP[kind], _style_sentence(style), NO_TEXT_CLAUSE)


def reference_views(kind: str, profile: Any) -> list[dict]:
    """The sheet views of a place or an outfit for the show profile: [{"id", "role", "label", "text",
    "aspects", "main"}], the main view first (its pictures are options, then the master)."""
    sheet = profile.reference_sheet(kind)
    return [{"id": v.id, "role": cast_store.MASTER_ROLE if i == 0 else cast_store.view_role(v.id), "label": v.label,
             "text": v.text, "aspects": v.aspects, "main": i == 0} for i, v in enumerate(sheet.views)]


def options_mode(version: dict, source: str) -> tuple[str, list[dict]]:
    """("outfit" | "upload" | "text", [reference image rows]) of an options request."""
    if version.get("derived_from_version"):
        return "outfit", []
    uploads = sorted(_active(version, cast_store.UPLOAD_ROLE), key=lambda i: not i.get("is_primary"))
    if source == "upload":
        if not uploads:
            raise SheetPlanError("Upload a reference image first, or generate the sheet from the description")
        return "upload", uploads[:1]
    if source == "text":
        return "text", []
    if source != "auto":
        raise SheetPlanError("source must be auto, upload or text")
    return ("upload", uploads[:1]) if uploads else ("text", [])


def _derived_master(character: dict, version: dict) -> dict:
    src = next((v for v in character["versions"] if v["version"] == version["derived_from_version"]), None)
    if not src or not src.get("locked"):
        raise SheetPlanError("The version this outfit is derived from is not locked")
    masters = [i for i in cast_store.locked_sheet(src) if i["role"] == cast_store.MASTER_ROLE]
    if not masters:
        raise SheetPlanError("The locked version this outfit is derived from has no master image")
    return masters[0]


def job_id_for(character_id: str, version: int, view: str, attempt: int) -> str:
    return f"castsheet-{character_id}-v{version}-{view}-a{attempt}"


def plan_jobs(character: dict, version_no: int, stage: str, *, episode_id: str, count: int | None = None,
              source: str = "auto", views: list[str] | None = None, live: bool,
              profile: Any = None) -> dict[str, Any]:
    """The jobs of one sheet request: ``{"stage", "mode", "model_path", "jobs": [...]}``. Each job:
    job_id, character_id, version, stage, view (the image role it makes), attempt, prompt, refs
    (local files), ref_shas, aspect_ratio, resolution, quality, model_path, episode_id, body_type, and
    for a show's body preset the dry-run picture size (``placeholder``); a place's or outfit's job has
    ``asset_kind`` and ``placeholder`` (its sheet's picture size) instead of body_type. ``profile``: the
    show profile whose sheet lead, body presets and sheet views apply (None: the episode's,
    hfvg.show_profile)."""
    if stage not in STAGES:
        raise SheetPlanError(f"stage must be one of {list(STAGES)}")
    version = next((v for v in character["versions"] if v["version"] == version_no), None)
    if version is None:
        raise cast_store.CastNotFound(f"Version {version_no} of {character['name']} not found")
    if version.get("locked") and not version.get("sheet_reopen"):
        raise cast_store.CastConflict(f"Version {version_no} is locked; create a new version for a new outfit")
    if profile is None:
        try:
            profile = resolve_show_profile(episode_id)
        except ShowProfileError as e:
            raise SheetPlanError(f"The episode's show profile does not load: {e}") from None
    model_path = sheet_model_path()
    clause = version["clause"]
    style = episode_style(episode_id)
    kind = character.get("kind") or cast_store.CHARACTER_KIND
    if kind != cast_store.CHARACTER_KIND:
        mode, ref_rows, specs, aspects, extra = _reference_specs(character, version, stage, kind, clause, style,
                                                                 count=count, source=source, views=views,
                                                                 profile=profile)
        return _plan(character, version_no, stage, mode, ref_rows, specs, aspects, extra, model_path=model_path,
                     episode_id=episode_id, live=live)
    body = sheet_body(character, profile)
    preset = profile.body_preset(body["type"])
    if stage == "options":
        mode, ref_rows = options_mode(version, source)
        if mode == "outfit":
            ref_rows = [_derived_master(character, version)]
        lo, hi = TEXT_OPTIONS if mode == "text" else REF_OPTIONS
        n = count if count is not None else (DEFAULT_TEXT_OPTIONS if mode == "text" else DEFAULT_REF_OPTIONS)
        if isinstance(n, bool) or not isinstance(n, int) or not lo <= n <= hi:
            raise SheetPlanError(f"Ask for {lo} to {hi} master options")
        prompt = master_prompt(clause, mode, style, version.get("outfit") or "", frame=body["frame"],
                               lead=profile.sheet_lead)
        specs = [(cast_store.OPTION_ROLE, prompt)] * n
        aspects = [body["aspects"]] * n
    else:
        masters = _active(version, cast_store.MASTER_ROLE)
        if not masters:
            raise SheetPlanError("Pick a master option first; the turnaround is built from it")
        mode, ref_rows = "master", masters[:1]
        wanted = list(views or TURNAROUND_VIEWS)
        unknown = [v for v in wanted if v not in TURNAROUND_VIEWS]
        if unknown or not wanted or len(set(wanted)) != len(wanted):
            raise SheetPlanError(f"views must be distinct values of {list(TURNAROUND_VIEWS)}")
        specs = [(v, view_prompt(v, clause, style, frame=body["frame"], head=body["head"])) for v in wanted]
        aspects = [HEAD_ASPECTS if v == "head_sheet" else body["aspects"] for v in wanted]
    extra = {"body_type": body["type"], **({"placeholder": list(preset.placeholder)} if preset is not None else {})}
    return _plan(character, version_no, stage, mode, ref_rows, specs, aspects, extra, model_path=model_path,
                 episode_id=episode_id, live=live)


def _reference_specs(character: dict, version: dict, stage: str, kind: str, clause: str, style: str, *,
                     count: int | None, source: str, views: list[str] | None, profile: Any):
    """(mode, ref rows, [(role, prompt)], [aspects], job extras) of a place or outfit sheet request."""
    sheet = reference_views(kind, profile)
    main, further = sheet[0], sheet[1:]
    lead = profile.reference_sheet(kind).lead
    if stage == "options":
        mode, ref_rows = options_mode(version, source)
        if mode == "outfit":
            ref_rows = [_derived_master(character, version)]
        lo, hi = TEXT_OPTIONS if mode == "text" else REF_OPTIONS
        n = count if count is not None else (DEFAULT_TEXT_OPTIONS if mode == "text" else DEFAULT_REF_OPTIONS)
        if isinstance(n, bool) or not isinstance(n, int) or not lo <= n <= hi:
            raise SheetPlanError(f"Ask for {lo} to {hi} options of the {main['label'].lower()}")
        prompt = reference_master_prompt(kind, clause, mode, style, main["text"], lead, version.get("outfit") or "")
        specs = [(cast_store.OPTION_ROLE, prompt)] * n
        aspects = [main["aspects"]] * n
    else:
        masters = _active(version, cast_store.MASTER_ROLE)
        if not masters:
            raise SheetPlanError(f"Pick the {main['label'].lower()} first; the other views are built from it")
        mode, ref_rows = "master", masters[:1]
        roles = [v["role"] for v in further]
        wanted = list(views or roles)
        if any(v not in roles for v in wanted) or not wanted or len(set(wanted)) != len(wanted):
            raise SheetPlanError(f"views must be distinct values of {roles}")
        by_role = {v["role"]: v for v in further}
        specs = [(r, reference_view_prompt(kind, clause, style, by_role[r]["text"])) for r in wanted]
        aspects = [by_role[r]["aspects"] for r in wanted]
    extra = {"asset_kind": kind, "placeholder": list(profile.reference_sheet(kind).placeholder)}
    return mode, ref_rows, specs, aspects, extra


def _plan(character: dict, version_no: int, stage: str, mode: str, ref_rows: list[dict], specs: list,
          aspects: list, extra: dict, *, model_path: str, episode_id: str, live: bool) -> dict[str, Any]:
    if live and any(r.get("placeholder") for r in ref_rows):
        raise SheetPlanError("The reference for this step is a dry-run placeholder; generate it live first")
    caps = check_sheet_model(model_path, len(ref_rows))
    refs = [str(cast_store.image_file(r["sha256"], r["ext"])) for r in ref_rows]
    jobs = []
    attempts: dict[str, int] = {}
    for (view, prompt), prefs in zip(specs, aspects):
        problems = prompt_problems(prompt)
        if problems:
            what = "character" if "asset_kind" not in extra else extra["asset_kind"]
            raise SheetPlanError(f"The {what} text uses words the studio cannot generate: " + ", ".join(problems))
        aspect_ratio = pick_aspect(caps, prefs)
        check_params(caps, aspect_ratio)
        if view not in attempts:
            attempts[view] = cast_store.next_attempt(character["character_id"], version_no, view)
        else:
            attempts[view] += 1
        attempt = attempts[view]
        jobs.append({
            "job_id": job_id_for(character["character_id"], version_no, view, attempt),
            "character_id": character["character_id"], "version": version_no, "stage": stage, "view": view,
            "attempt": attempt, "prompt": prompt, "refs": refs, "ref_shas": [r["sha256"] for r in ref_rows],
            "aspect_ratio": aspect_ratio, "resolution": SHEET_RESOLUTION, "quality": SHEET_QUALITY,
            "model_path": model_path, "episode_id": episode_id, **extra,
        })
    return {"stage": stage, "mode": mode, "model_path": model_path, "jobs": jobs}


def placeholder_image(job: dict) -> bytes:
    """A deterministic dry-run stand-in for a sheet image (a plain figure shape of the job's body
    type, no text; a job planned before body types is humanoid). A job for a show's body preset
    carries the preset's picture size (``placeholder``)."""
    from PIL import Image, ImageDraw
    digest = hashlib.sha256(job["job_id"].encode()).digest()
    if job.get("asset_kind") in cast_store.REFERENCE_KINDS:
        return _reference_placeholder(job, digest)
    kind = job.get("body_type") if job.get("body_type") in SHEET_BODIES else cast_store.DEFAULT_BODY_TYPE
    size = SHEET_BODIES[kind]["placeholder"]
    if isinstance(job.get("placeholder"), list) and len(job["placeholder"]) == 2:
        size = tuple(job["placeholder"])
    if job["view"] == "head_sheet":
        size = PLACEHOLDER_HEAD
    bg = (200 + digest[0] % 40, 200 + digest[1] % 40, 200 + digest[2] % 40)
    fg = (60 + digest[3] % 120, 60 + digest[4] % 120, 60 + digest[5] % 120)
    img = Image.new("RGB", size, bg)
    draw = ImageDraw.Draw(img)
    w, h = size
    if job["view"] == "head_sheet":
        for i in range(4):
            cx = w * (2 * i + 1) // 8
            draw.ellipse((cx - w // 14, h // 3, cx + w // 14, h // 3 + w // 7), fill=fg)
    elif kind == "four_legged":
        draw.ellipse((w * 3 // 16, h * 3 // 10, w * 11 // 16, h * 6 // 10), fill=fg)
        draw.ellipse((w * 5 // 8, h * 3 // 20, w * 13 // 16, h * 2 // 5), fill=fg)
        for x in (w // 4, w * 11 // 32, w * 17 // 32, w * 5 // 8):
            draw.rectangle((x, h * 11 // 20, x + w // 32, h * 9 // 10), fill=fg)
    elif kind == "other":
        draw.ellipse((w // 4, h // 4, w * 3 // 4, h * 3 // 4), fill=fg)
    else:
        draw.ellipse((w * 3 // 8, h // 10, w * 5 // 8, h // 10 + w // 4), fill=fg)
        draw.rectangle((w * 5 // 16, h // 10 + w // 4, w * 11 // 16, h * 7 // 10), fill=fg)
        draw.rectangle((w * 3 // 8, h * 7 // 10, w * 15 // 32, h * 19 // 20), fill=fg)
        draw.rectangle((w * 17 // 32, h * 7 // 10, w * 5 // 8, h * 19 // 20), fill=fg)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def _reference_placeholder(job: dict, digest: bytes) -> bytes:
    """A dry-run stand-in for a place picture (a horizon and blocks) or an outfit picture (a plain
    garment shape), no text."""
    from PIL import Image, ImageDraw
    size = tuple(job["placeholder"]) if isinstance(job.get("placeholder"), list) and len(job["placeholder"]) == 2 \
        else (1152, 768)
    bg = (200 + digest[0] % 40, 200 + digest[1] % 40, 200 + digest[2] % 40)
    fg = (60 + digest[3] % 120, 60 + digest[4] % 120, 60 + digest[5] % 120)
    img = Image.new("RGB", size, bg)
    draw = ImageDraw.Draw(img)
    w, h = size
    if job["asset_kind"] == "place":
        draw.rectangle((0, h * 3 // 5, w, h), fill=fg)
        for i in range(3):
            x = w * (1 + 3 * i) // 10
            draw.rectangle((x, h * (2 + i % 2) // 7, x + w // 6, h * 3 // 5), fill=(fg[2], fg[0], fg[1]))
    else:
        draw.polygon([(w * 3 // 8, h // 8), (w * 5 // 8, h // 8), (w * 13 // 16, h * 7 // 8),
                      (w * 3 // 16, h * 7 // 8)], fill=fg)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()
