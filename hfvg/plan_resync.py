"""GAP-28: re-sync the corrected Studio package into a running episode at G2 (no spend).

The episode parses BEATMAP.md + shots.json ONCE at start; every later still re-roll, clip, clip QC
and clip retry used that parse. A package corrected at G2 (ep05v2 2026-10-27: the host's vest wording
and qc_fail_if) therefore never reached the prompts the harness actually sends. This module diffs the
re-parsed package against the plans in force: text fields (prompt, end_prompt, clip_prompt,
qc_fail_if) may change; structural fields (shot set, shot_meta, ref_keys, trim, model/duration/
end frame/aspect/resolution) may not, because the G1 plan, estimates and refs were approved on them.

plan_replan is the G1 counterpart (before approval): besides the text fields, the shots' cast, props
and place may change, with the refs and shot_meta keys they plan to; the rest stays as it was parsed.

With ``cast_revisions`` a G2 resync also takes a revised cast lock (hfvg.cast_store
revise_locked_version): a shot_meta whose only change is the words (clause) of locked cast entries,
the same characters, versions and names, so the refs and the plan approved at G1 stay as they were.

With ``sheet_ref_revisions`` it also takes new sheet pictures of a locked look (an admin's
reopen-sheets and relock-sheets, hfvg.cast_store): ref keys whose only change is the cast-library
keys (``cast:img:`` / ``cast:comp:``) after the same refs.json refs, with their files on disk. The
characters, versions, model, duration and trim stay as approved at G1.
"""
from __future__ import annotations

from hfvg.cast_prompt import CAST_KEY_PREFIX, is_cast_key

TEXT_FIELDS = ("prompt", "end_prompt", "clip_prompt", "qc_fail_if")
CLIP_FIELDS = ("clip_prompt", "qc_fail_if")  # what a parked still child's clip phase picks up
FIXED_FIELDS = ("shot_meta", "ref_keys", "trim")
FIXED_PARAMS = ("model", "duration", "end_frame", "aspect_ratio", "resolution")
SHEET_REF_FIELDS = ("ref_keys", "refs", "missing_refs")
SHEET_REF_PREFIXES = (f"{CAST_KEY_PREFIX}img:", f"{CAST_KEY_PREFIX}comp:")
# G1 re-plan: what picking a shot's cast, props and place changes (hfvg.cast_plan.plan_cast)
PICK_META_KEYS = ("cast", "props", "text_policy")
REPLAN_FIELDS = TEXT_FIELDS + ("shot_meta", "ref_keys", "refs", "missing_refs")
REPLAN_FIXED_FIELDS = ("trim", "tags", "pre_approved_still")


def plan_resync(current_shots: list[dict], new_shots: list[dict], *, cast_revisions: bool = False,
                sheet_ref_revisions: bool = False) -> dict:
    """{"changes": {shot_id: {field: new value}}, "problems": [...]} (problems = refuse the resync).
    With cast_revisions, a shot_meta change that only rewords locked cast entries is a change too,
    listed in "cast_revisions": {shot_id: [{character, version, name, before, after}]}. With
    sheet_ref_revisions, a ref keys change that only swaps cast-library refs (sheet_ref_change) is a
    change of ref_keys, refs and missing_refs, listed in "sheet_ref_revisions": {shot_id: {removed,
    added}}."""
    cur = {s["shot_id"]: s for s in current_shots or []}
    new = {s["shot_id"]: s for s in new_shots or []}
    problems: list[str] = []
    added, removed = sorted(set(new) - set(cur)), sorted(set(cur) - set(new))
    if added or removed:
        problems.append(f"shot set changed (added: {', '.join(added) or '-'}; removed: "
                        f"{', '.join(removed) or '-'}); that needs a new G1 plan")
    changes: dict[str, dict] = {}
    revised: dict[str, list[dict]] = {}
    swapped: dict[str, dict] = {}
    for sid in sorted(set(cur) & set(new)):
        c, n = cur[sid], new[sid]
        reworded = (cast_clause_revisions(c.get("shot_meta"), n.get("shot_meta"))
                    if cast_revisions and c.get("shot_meta") != n.get("shot_meta") else None)
        refs_moved = (sheet_ref_change(c, n)
                      if sheet_ref_revisions and c.get("ref_keys") != n.get("ref_keys") else None)
        if refs_moved and refs_moved["missing"]:
            problems.append(f"{sid}: the new cast refs are not on disk yet ({', '.join(refs_moved['missing'])}); "
                            "resync again")
        for f in FIXED_FIELDS:
            if f == "shot_meta" and reworded:
                continue
            if f == "ref_keys" and refs_moved:
                continue
            if c.get(f) != n.get(f):
                problems.append(f"{sid}: {f} changed (structural; needs a new G1 plan)")
        cp, np_ = c.get("params") or {}, n.get("params") or {}
        for p in FIXED_PARAMS:
            if cp.get(p) != np_.get(p):
                problems.append(f"{sid}: params.{p} changed {cp.get(p)!r} -> {np_.get(p)!r} (needs a new G1 plan)")
        ch = {f: n.get(f) for f in TEXT_FIELDS if c.get(f) != n.get(f)}
        if reworded:
            ch["shot_meta"] = n.get("shot_meta")
            revised[sid] = reworded
        if refs_moved:
            ch.update({f: list(n.get(f) or []) for f in SHEET_REF_FIELDS})
            swapped[sid] = {"removed": refs_moved["removed"], "added": refs_moved["added"]}
        if "prompt" in ch and not str(ch["prompt"] or "").strip():
            problems.append(f"{sid}: new prompt is empty")
        if ch:
            changes[sid] = ch
    out = {"changes": changes, "problems": problems}
    if cast_revisions:
        out["cast_revisions"] = revised
    if sheet_ref_revisions:
        out["sheet_ref_revisions"] = swapped
    return out


def sheet_ref_change(current: dict, new: dict) -> dict | None:
    """{"removed", "added", "missing"} cast-library ref keys of a shot from current to new, when the
    cast-library keys (``cast:img:`` / ``cast:comp:``) are the only refs that changed: the same
    refs.json keys, resolving to the same refs and the same missing ones. None when anything else
    differs (a refs.json ref, another kind of key) or nothing does. ``missing``: new cast keys whose
    file is not on disk."""
    cur_keys, new_keys = list(current.get("ref_keys") or []), list(new.get("ref_keys") or [])
    cur_own, new_own = [k for k in cur_keys if not is_cast_key(k)], [k for k in new_keys if not is_cast_key(k)]
    cur_cast, new_cast = [k for k in cur_keys if is_cast_key(k)], [k for k in new_keys if is_cast_key(k)]
    if cur_own != new_own or cur_cast == new_cast:
        return None
    if not all(k.startswith(SHEET_REF_PREFIXES) for k in cur_cast + new_cast):
        return None
    cur_missing = [k for k in current.get("missing_refs") or [] if not is_cast_key(k)]
    if cur_missing != [k for k in new.get("missing_refs") or [] if not is_cast_key(k)]:
        return None
    own_refs = len(cur_own) - len(cur_missing)  # refs.json refs come first (hfvg.shot_data.resolve_refs)
    if list(current.get("refs") or [])[:own_refs] != list(new.get("refs") or [])[:own_refs]:
        return None
    return {"removed": [k for k in cur_cast if k not in new_cast], "added": [k for k in new_cast if k not in cur_cast],
            "missing": [k for k in new.get("missing_refs") or [] if is_cast_key(k)]}


def cast_clause_revisions(current_meta: dict | None, new_meta: dict | None) -> list[dict] | None:
    """The locked cast entries whose words changed from current_meta to new_meta, when that is the
    only change (the same entries in the same order, each with the same character, version, name and
    lock); None when anything else differs or nothing does."""
    if not isinstance(current_meta, dict) or not isinstance(new_meta, dict):
        return None
    cur_cast, new_cast = current_meta.get("cast"), new_meta.get("cast")
    if not isinstance(cur_cast, list) or not isinstance(new_cast, list) or len(cur_cast) != len(new_cast):
        return None
    if {k: v for k, v in current_meta.items() if k != "cast"} != {k: v for k, v in new_meta.items() if k != "cast"}:
        return None
    out = []
    for c, n in zip(cur_cast, new_cast):
        if not isinstance(c, dict) or not isinstance(n, dict):
            if c != n:
                return None
            continue
        if {k: v for k, v in c.items() if k != "clause"} != {k: v for k, v in n.items() if k != "clause"}:
            return None
        if c.get("clause") != n.get("clause"):
            if not c.get("locked"):
                return None
            out.append({"character": c.get("character"), "version": c.get("version"), "name": c.get("name"),
                        "before": c.get("clause"), "after": n.get("clause")})
    return out or None


def clip_fields(change: dict) -> dict:
    return {k: change[k] for k in CLIP_FIELDS if k in change}


def _shot_set_problem(cur: dict, new: dict) -> list[str]:
    added, removed = sorted(set(new) - set(cur)), sorted(set(cur) - set(new))
    if not (added or removed):
        return []
    return [f"shot set changed (added: {', '.join(added) or '-'}; removed: {', '.join(removed) or '-'}); "
            "a different shot list needs a new run"]


def plan_replan(current_shots: list[dict], new_shots: list[dict]) -> dict:
    """G1, before approval: {"changes": {shot_id: {field: new value}}, "problems": [...]} for the
    re-parsed package against the plan waiting for approval (problems = refuse the re-plan).

    May change: the text fields, and the shot's cast, props and place: shot_meta's cast, props and
    text_policy keys, the cast-library ref keys (cast:...) and the refs they resolve to. May not:
    the shot set, trim, tags, params, a pre-approved still, the rest of shot_meta or the package's
    own (refs.json) ref keys."""
    cur = {s["shot_id"]: s for s in current_shots or []}
    new = {s["shot_id"]: s for s in new_shots or []}
    problems = _shot_set_problem(cur, new)
    changes: dict[str, dict] = {}
    for sid in sorted(set(cur) & set(new)):
        c, n = cur[sid], new[sid]
        for f in REPLAN_FIXED_FIELDS:
            if c.get(f) != n.get(f):
                problems.append(f"{sid}: {f} changed (only the prompts and the shot's cast, props and place "
                                "can change before approval)")
        cp, np_ = c.get("params") or {}, n.get("params") or {}
        moved = sorted(k for k in set(cp) | set(np_) if cp.get(k) != np_.get(k))
        if moved:
            problems.append(f"{sid}: params {', '.join(moved)} changed (needs a new run)")
        cm = {k: v for k, v in (c.get("shot_meta") or {}).items() if k not in PICK_META_KEYS}
        nm = {k: v for k, v in (n.get("shot_meta") or {}).items() if k not in PICK_META_KEYS}
        if cm != nm:
            keys = sorted(k for k in set(cm) | set(nm) if cm.get(k) != nm.get(k))
            problems.append(f"{sid}: shot_meta {', '.join(keys)} changed (needs a new run)")
        own = [k for k in c.get("ref_keys") or [] if not is_cast_key(k)]
        if own != [k for k in n.get("ref_keys") or [] if not is_cast_key(k)]:
            problems.append(f"{sid}: the shot's refs.json refs changed (needs a new run)")
        ch = {f: n.get(f) for f in REPLAN_FIELDS if c.get(f) != n.get(f)}
        if "prompt" in ch and not str(ch["prompt"] or "").strip():
            problems.append(f"{sid}: new prompt is empty")
        if ch:
            changes[sid] = ch
    return {"changes": changes, "problems": problems}
