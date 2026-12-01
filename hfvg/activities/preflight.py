"""Preflight validation activity - check all inputs before spending credits."""

import json
import os
from pathlib import Path
from typing import Any

from temporalio import activity

from hfvg.errors import FatalError
from hfvg.paths import episode_dir


class PreflightError(FatalError):
    """Preflight validation failed - missing or invalid inputs."""

    def __init__(self, message: str, problems: list[str], *args, **kwargs):
        super().__init__(message, *args, **kwargs)
        self.problems = problems


@activity.defn
async def preflight_validate_episode_activity(
    episode_id: str,
    shots_subset: list[str] | None = None,
    is_live: bool = False,
) -> dict[str, Any]:
    """
    Validate all episode inputs before spending credits.
    
    Checks:
    1. Beatmap exists and is parseable
    2. shots.json exists, shot IDs match beatmap
    3. refs.json exists and is valid
    4. prompt_kit.json exists and is valid JSON; live mode: the prompt lint kit loads
    5. All required refs (used in shots) either exist or are in to_generate
    6. Model configs are valid (supported model, valid params)
    7. Live mode: API key is configured
    
    Raises PreflightError with all problems if validation fails.
    """
    from hfvg.episode_parser import parse_beatmap
    
    base_path = episode_dir(episode_id)
    problems = []
    
    # 1. Check beatmap exists and is parseable (same path workflow uses)
    beatmap_path = base_path / "BEATMAP.md"
    if not beatmap_path.exists():
        problems.append(f"Missing required file: BEATMAP.md")
        beatmap_shots = set()
    else:
        try:
            beatmap = parse_beatmap(str(beatmap_path))
            beatmap_shots = {shot["shot_id"] for shot in beatmap}
        except Exception as e:
            problems.append(f"Invalid beatmap.txt: {e}")
            beatmap_shots = set()
    
    # 2. Check shots.json exists and IDs match beatmap
    shots_json_path = base_path / "shots.json"
    if not shots_json_path.exists():
        problems.append(f"Missing required file: shots.json")
        shots_data = {}
    else:
        try:
            shots_raw = json.loads(shots_json_path.read_text(encoding="utf-8"))
            # shots.json has a "shots" array with "id" field
            if isinstance(shots_raw, dict) and "shots" in shots_raw:
                shots_data = {s["id"]: s for s in shots_raw["shots"] if "id" in s}
            elif isinstance(shots_raw, dict):
                shots_data = shots_raw
            else:
                problems.append("Invalid shots.json: must be object or object with 'shots' array")
                shots_data = {}
            
            shots_ids = set(shots_data.keys())
            
            if beatmap_shots and shots_ids != beatmap_shots:
                only_beatmap = sorted(beatmap_shots - shots_ids)
                only_shots = sorted(shots_ids - beatmap_shots)
                if only_beatmap:
                    problems.append(f"Shot IDs in beatmap but not shots.json: {only_beatmap}")
                if only_shots:
                    problems.append(f"Shot IDs in shots.json but not beatmap: {only_shots}")
        except Exception as e:
            problems.append(f"Invalid shots.json: {e}")
            shots_data = {}
    
    # 3. Check refs.json exists and is valid
    refs_json_path = base_path / "refs.json"
    if not refs_json_path.exists():
        problems.append(f"Missing required file: refs.json")
        available_refs = set()
        to_generate_refs = set()
        per_shot_refs = {}
    else:
        try:
            refs_raw = json.loads(refs_json_path.read_text(encoding="utf-8"))
            
            # Handle both schemas: "available"/"to_generate" OR "per_shot"
            if "per_shot" in refs_raw:
                # per_shot schema: extract all ref keys from all shots
                per_shot_refs = refs_raw["per_shot"]
                available_refs = set()
                to_generate_refs = set()
                
                # Check for version bumps: refs.json "versions" section
                versions_map = refs_raw.get("versions", {})
                # A list-form to_generate entry (generated after G1, e.g. a ref edit) may be missing on
                # disk at preflight, but only at its own output_path and only with a prompt.
                planned_outputs: dict[str, str] = {}
                tg_raw = refs_raw.get("to_generate")
                if isinstance(tg_raw, list):
                    for ref in tg_raw:
                        if not isinstance(ref, dict) or not ref.get("key"):
                            problems.append(f"Invalid to_generate entry: {ref!r}")
                            continue
                        if not ref.get("prompt"):
                            problems.append(f"Ref '{ref['key']}' in to_generate missing prompt")
                        elif ref.get("output_path"):
                            planned_outputs[ref["key"]] = str(ref["output_path"])
                            to_generate_refs.add(ref["key"])
                
                for shot_refs in per_shot_refs.values():
                    for ref in shot_refs:
                        if isinstance(ref, dict) and "key" in ref:
                            ref_key = ref["key"]
                            available_refs.add(ref_key)
                            # Check if ref file exists
                            ref_path = ref.get("path")
                            planned = planned_outputs.get(ref_key) == str(ref_path)
                            if ref_path and not Path(ref_path).exists() and not planned:
                                problems.append(
                                    f"Ref '{ref_key}' listed in per_shot but file missing: {ref_path}"
                                )
                            
                            # Check version sidecar: if version bumped, count as to_generate
                            if versions_map.get(ref_key) and ref_path:
                                target_version = versions_map[ref_key]
                                version_sidecar = Path(ref_path).parent / ".versions" / f"{ref_key}.json"
                                if version_sidecar.exists():
                                    try:
                                        sidecar_data = json.loads(version_sidecar.read_text(encoding="utf-8"))
                                        current_version = sidecar_data.get("version", 1)
                                        if current_version != target_version:
                                            to_generate_refs.add(ref_key)
                                    except Exception:
                                        # Can't read sidecar, assume needs generation
                                        to_generate_refs.add(ref_key)
                                else:
                                    # No sidecar yet, needs generation
                                    to_generate_refs.add(ref_key)
            else:
                # available/to_generate schema
                per_shot_refs = {}
                available_refs = {ref["key"] for ref in refs_raw.get("available", [])}
                to_generate_refs = {ref["key"] for ref in refs_raw.get("to_generate", [])}
                
                # Check that available refs have existing files
                for ref in refs_raw.get("available", []):
                    ref_path = Path(ref["output_path"])
                    if not ref_path.exists():
                        problems.append(
                            f"Ref '{ref['key']}' listed as available but file missing: {ref['output_path']}"
                        )
                
                # Check that to_generate refs have prompts
                for ref in refs_raw.get("to_generate", []):
                    if not ref.get("prompt"):
                        problems.append(f"Ref '{ref['key']}' in to_generate missing prompt")
        except Exception as e:
            problems.append(f"Invalid refs.json: {e}")
            available_refs = set()
            to_generate_refs = set()
            per_shot_refs = {}
    
    # 4. Check prompt_kit.json exists and is valid JSON
    prompt_kit_path = base_path / "prompt_kit.json"
    if not prompt_kit_path.exists():
        problems.append(f"Missing required file: prompt_kit.json")
    else:
        try:
            json.loads(prompt_kit_path.read_text(encoding="utf-8"))
        except Exception as e:
            problems.append(f"Invalid prompt_kit.json: {e}")
        else:
            # 4b. Live: the lint kit every paid submit loads (the kit's "lint" rules, the built-in
            # default profile, or PROMPT_LINT_KIT_PATH) must load here, not at the first still
            if is_live:
                from hfvg.prompt_lint import lint_kit_problems
                problems.extend(lint_kit_problems(episode_id))

    # 4c. show.json (optional; HFVG_SHOW_PROFILE_PATH names one for every episode): validated when present
    from hfvg.show_profile import declared_source, resolve_show_profile, show_profile_problems
    problems.extend(show_profile_problems(episode_id))
    
    # 5. Check that all refs used in shots are available or to_generate
    # Extract ref keys from shot prompts (look for r_* patterns)
    all_available = available_refs | to_generate_refs
    used_refs = set()
    
    for shot_id, shot_data in shots_data.items():
        if shots_subset and shot_id not in shots_subset:
            continue
        
        prompt = shot_data.get("prompt", "")
        # Simple extraction: find r_\w+ patterns
        import re
        refs_in_prompt = re.findall(r'\br_\w+\b', prompt)
        used_refs.update(refs_in_prompt)
    
    missing_refs = used_refs - all_available
    if missing_refs:
        problems.append(
            f"Refs used in shots but not available or to_generate: {sorted(missing_refs)}"
        )
    
    # 6. Validate model configs
    supported_models = {"kling", "higgsfield", "seedance"}  # Add more as supported
    valid_aspect_ratios = {"1:1", "16:9", "9:16", "4:3", "3:4"}
    
    for shot_id, shot_data in shots_data.items():
        if shots_subset and shot_id not in shots_subset:
            continue
        
        # shots.json schema has model, duration at top level (not under params)
        model = shot_data.get("model")
        
        if not model:
            problems.append(f"Shot {shot_id}: missing model")
        elif model not in supported_models:
            problems.append(f"Shot {shot_id}: unsupported model '{model}'")
        
        duration = shot_data.get("duration")
        if duration is not None and (not isinstance(duration, (int, float)) or duration <= 0):
            problems.append(f"Shot {shot_id}: invalid duration {duration}")
        
        # Check if shot needs more refs than the STILL model allows
        # (refs are for stills, not clips - clips only get start/end frames)
        ref_keys = shot_data.get("ref_keys", [])
        if ref_keys:
            from hfvg.config import max_refs_for, still_model_path
            # Stills always use the still model, regardless of clip model
            still_model = still_model_path()
            ref_cap = max_refs_for(still_model)
            if len(ref_keys) > ref_cap:
                problems.append(
                    f"Shot {shot_id}: needs {len(ref_keys)} refs but still model allows {ref_cap} "
                    f"(still model: {still_model})"
                )
    
    # 7. Live mode: check API key
    if is_live:
        api_key = os.getenv("HIGGSFIELD_API_KEY")
        if not api_key:
            problems.append("Live mode requires HIGGSFIELD_API_KEY environment variable")
    
    # 8. Validate budget configuration (preflight runs BEFORE budget init)
    # Ensure schema exists and config is valid, but don't query lines that don't exist yet
    from hfvg.budget import BudgetLedger, effective_line_caps_usd_micros
    from hfvg.pricing import micros_to_usd_str
    
    db_path = os.getenv("DATABASE_PATH", "./data/studio.db")
    ledger = BudgetLedger(db_path)
    
    # Ensure budget schema exists (creates tables if needed)
    await ledger.init_db()
    
    # Validate that the line caps this episode will get (its own, else policy for the episode, else
    # the defaults: BudgetLedger.effective_line_caps_usd_micros) fit within its episode cap and stop
    settings = await ledger.episode_settings(episode_id)
    limits = await ledger.episode_limits(episode_id)
    caps = effective_line_caps_usd_micros(ledger.policy, episode_id)
    caps.update(limits.line_caps_usd_micros if limits else {})
    default_total = sum(caps.values())
    
    if default_total > settings.episode_cap_usd_micros:
        problems.append(
            f"Invalid budget config: line caps total "
            f"{micros_to_usd_str(default_total)} USD exceeds episode cap "
            f"{micros_to_usd_str(settings.episode_cap_usd_micros)} USD"
        )
    
    if default_total > settings.episode_stop_usd_micros:
        problems.append(
            f"Invalid budget config: line caps total "
            f"{micros_to_usd_str(default_total)} USD exceeds episode stop "
            f"{micros_to_usd_str(settings.episode_stop_usd_micros)} USD"
        )
    
    # 8b. Playbook moderation lint config (B5): unknown hard-rule names fail loudly in every mode
    from hfvg.moderation_lint import ModerationLintError, hard_rules
    from hfvg.show_profile import ShowProfileError
    try:
        show = resolve_show_profile(episode_id)
    except ShowProfileError:
        show = None  # reported by 4c
    if show is not None:
        try:
            hard_rules(show)
        except ModerationLintError as e:
            problems.append(str(e))

    # 9. Live mode: a manual Higgsfield balance must be recorded and recent (GC.01, B8). There is
    # no balance endpoint, so a stale entry would let GC.01 headroom pass on an old number.
    if is_live:
        from hfvg.budget import balance_freshness
        try:
            fresh = balance_freshness(await ledger.get_balance_status())
        except ValueError as e:  # invalid HFVG_BALANCE_MAX_AGE_HOURS
            fresh = {"ok": False, "reason": str(e)}
        if not fresh["ok"]:
            problems.append(fresh["reason"])

    # GAP-76: optional object_contact tag (bool) + per-shot inference from the motion text
    from hfvg.motion_qc import object_contact as _oc, validate_object_contact_tag as _oc_check
    object_contact_shots: dict[str, str] = {}
    for _sid, _shot in (shots_data.items() if isinstance(shots_data, dict) else []):
        if not isinstance(_shot, dict):
            continue
        _bad = _oc_check({"id": _sid, **_shot})
        if _bad:
            problems.append(_bad)
            continue
        _tagged, _src = _oc(_shot)
        if _tagged:
            object_contact_shots[_sid] = _src

    # Raise if any problems found
    if problems:
        raise PreflightError(
            f"Episode {episode_id} preflight validation failed with {len(problems)} problem(s):\n"
            + "\n".join(f"  - {p}" for p in problems),
            problems=problems,
        )
    
    activity.logger.info(f"Episode {episode_id} passed preflight validation")
    
    result = {
        "status": "passed",
        "episode_id": episode_id,
        "validated_shots": len([s for s in shots_data if not shots_subset or s in shots_subset]),
        "available_refs": len(available_refs),
        "to_generate_refs": len(to_generate_refs),
        "object_contact": object_contact_shots,
    }
    if declared_source(episode_id):
        # reported for a show.json only: an episode without one keeps the result it always had
        show = resolve_show_profile(episode_id)
        result["show_profile"] = {"source": show.source, "digest": show.digest}
    return result
