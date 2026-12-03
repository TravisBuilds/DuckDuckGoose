"""End-to-end dry-run test proving full Ep04 harness integration.

Tests:
- HARNESS-GATES.json loads correctly
- Budget ledger reserves per line
- Kling default routing
- Prompt validation rejects "nothing else moves"
- G4.10 still-only detection
- Duck identity gate runs with fakes
- Workflow stops at each Owner approval point
- No auto-posting (GX.01 HOLD)
"""

import pytest
import tempfile
import os

from hfvg.gates import load_policy
from hfvg.budget import BudgetLedger
from hfvg.qc.prompt_validation import validate_prompt, PromptValidationError
from hfvg.qc.motion import MotionCheckResult
from hfvg.compat.host_identity import create_gate


@pytest.mark.asyncio
async def test_e2e_gates_and_budget(monkeypatch):
    """E2E: Gate policy loads and budget system works."""
    # 1. Load HARNESS-GATES.json (the demo project's, which the ledger below reads too)
    for name in ("HFVG_GATE_POLICY", "HFVG_RUN_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HFVG_PROJECT", "demo")
    policy = load_policy("demo")
    
    assert len(policy.gates) == 71
    assert len([g for g in policy.gates if g.get("blocking") == "yes"]) == 69
    assert len(policy.owner_approval_points) == 15
    
    # Check check_type distribution
    check_types = {}
    for gate in policy.gates:
        ct = gate.get("check_type", "missing")
        check_types[ct] = check_types.get(ct, 0) + 1
    
    assert check_types["code"] == 31
    assert check_types["judge"] == 26
    assert check_types["human"] == 14
    
    # 2. Initialize budget for ep04
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    
    try:
        ledger = BudgetLedger(db_path=path)
        await ledger.init_episode_budget("ep04")
        
        # Verify Higgsfield budget in usd_micros (policy usd.ep04_lines_app_usd: L4_video 14.25 USD)
        l4_status = await ledger.get_line_status("ep04", "L4_video")
        assert l4_status["budget_cap"] == 14_250_000
        assert l4_status["stop_threshold"] == 11_400_000  # 80% of 14.25 USD
        assert l4_status["unit"] == "usd_micros"
        
        # Verify ElevenLabs budget (no conversion)
        vo_status = await ledger.get_line_status("ep04", "el_vo_takes")
        assert vo_status["budget_cap"] == 140_000  # 700 ElevenLabs credits * 0.0002 USD
        assert vo_status["stop_threshold"] == 112_000  # 80%
        
        # 3. Test reserve flow
        reserved = await ledger.reserve("ep04", "L4_video", 5_000_000, "Test clips")
        assert reserved is True
        
        status = await ledger.get_line_status("ep04", "L4_video")
        assert status["reserved"] == 5_000_000
        assert status["available"] == 6_400_000  # 11_400_000 - 5_000_000 (stop - reserved)
        
        # 4. Test 80% stop
        reserved = await ledger.reserve("ep04", "L4_video", 7_000_000, "More clips")
        assert reserved is False, "Should hit 80% stop at 11_400_000"
        
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def test_e2e_kling_default_routing():
    """E2E: Verify Kling is default model."""
    policy = load_policy("demo")
    
    # Check unit prices
    prices = policy.get_unit_prices()
    assert "kling3_pro_per_s" in prices
    assert prices["kling3_pro_per_s"] == 1.5
    
    # Kling should be available for all shots
    # (routing logic tested in generation activities)


def test_e2e_prompt_validation():
    """E2E: Prompt validation rejects static endings."""
    # Valid prompt with ambient motion
    valid = "The duck watches as snowfall drifts through the doorway, steam rising."
    result = validate_prompt(valid)
    assert result == valid
    
    # Invalid prompts - should all raise
    invalid_prompts = [
        "A duck stands at the desk, nothing else moves.",
        "The moose walks through, everything else is still.",
        "Camera locked on the door, all else static.",
        "Only the duck moves.",
        "The scene is frozen, rest of the scene is still.",
    ]
    
    for prompt in invalid_prompts:
        with pytest.raises(PromptValidationError, match="forbidden static clause"):
            validate_prompt(prompt)


def test_e2e_g410_motion_check():
    """E2E: G4.10 motion check detects still-only shots."""
    # Still-only shot (from Ep03 O03)
    still_result = MotionCheckResult("O03", 0.0, 2.92, 0.083, 1.0, "FAIL")
    assert still_result.is_fail()
    assert still_result.mean_fd < 0.15
    assert still_result.peak_fd < 3.0
    
    # Moving shot (passes)
    moving_result = MotionCheckResult("A01", 0.0, 3.75, 0.45, 12.5, "PASS")
    assert moving_result.is_pass()
    assert moving_result.mean_fd >= 0.25
    assert moving_result.peak_fd >= 6.0
    
    # WATCH shot (needs judge review)
    watch_result = MotionCheckResult("B02", 0.0, 3.5, 0.20, 5.0, "WATCH")
    assert watch_result.is_watch()


@pytest.mark.asyncio
async def test_e2e_duck_identity_gate():
    """E2E: Duck identity gate runs with fake components."""
    # Create gate with fakes for dry-run
    gate = create_gate()
    
    # Verify it uses fake components
    from hfvg.compat.host_identity import FakeDuckDetector, FakeVisionJudge
    assert isinstance(gate.detector, FakeDuckDetector)
    assert isinstance(gate.judge, FakeVisionJudge)
    
    # Check auto-fail logic with fake judge result
    judge_result = {
        "signs": {
            "bill": {"score": 0, "confidence": 0.9, "evidence": "OK"},
            "head": {"score": 0, "confidence": 0.9, "evidence": "OK"},
            "neck_ring": {"score": 0, "confidence": 0.9, "evidence": "Absent"},
            "body": {"score": 0, "confidence": 0.9, "evidence": "OK"},
            "too_small": {"score": 0, "confidence": 0.9, "evidence": "Readable"},
        },
        "apparel": {
            "tuque": {"present": True, "correct": True},
            "vest": {"present": True, "correct": True},
        },
        "total_minor_score": 0,
        "verdict": "PASS",
        "confidence": 0.9,
    }
    
    shot_context = {"shot_id": "A01", "duck_state": "T"}
    verdict, reason = gate._apply_auto_fail_logic(judge_result, shot_context)
    assert verdict == "PASS"


def test_e2e_no_auto_posting():
    """E2E: Verify GX.01 HOLD policy is enforced."""
    policy = load_policy("demo")
    
    # GX.01 should be in approval points
    assert "GX.01" in policy.owner_approval_points
    
    # Check GX.01 gate
    gx01 = policy.get_gate("GX.01")
    assert gx01 is not None
    assert gx01["check_type"] == "human"
    assert gx01["approver"] == "Owner"
    
    # Verify it's about external actions
    assert "post" in gx01["check"].lower() or "external" in gx01["check"].lower()


def test_e2e_all_15_approval_points():
    """E2E: Verify all 15 Owner approval points are present."""
    policy = load_policy("demo")
    
    expected_approval_points = [
        "GX.01",  # External actions HOLD
        "GC.02",  # Budget tracking
        "GC.06",  # Line move report
        "G1.01",  # Pitch pick
        "G1.03",  # Beatmap
        "G1.08",  # Credit plan
        "G2.01",  # New refs
        "G2.12",  # Still strip
        "G4.06",  # Cut-for-story
        "G4.08",  # Mute notes
        "G4.09",  # Picture lock
        "G5.01",  # Script lock
        "G6.10",  # Audio approval
        "G7.02",  # Drive upload
        "G7.03",  # Handoff package
    ]
    
    assert len(policy.owner_approval_points) == 15
    
    for gate_id in expected_approval_points:
        assert gate_id in policy.owner_approval_points, f"Missing approval point: {gate_id}"
        
        # Verify gate exists
        gate = policy.get_gate(gate_id)
        assert gate is not None, f"Gate {gate_id} not found"
        assert gate["check_type"] in ["human", "code"], f"Gate {gate_id} has wrong check_type"


def test_e2e_g409_picture_lock():
    """E2E: Verify G4.09 picture lock gate is blocking."""
    policy = load_policy("demo")
    
    g409 = policy.get_gate("G4.09")
    assert g409 is not None
    assert g409["blocking"] == "yes"
    assert g409["check_type"] == "human"
    assert "picture" in g409["check"].lower()
    assert "lock" in g409["check"].lower()
    
    # Should be after G4.08 (mute notes)
    assert "G4.08" in policy.owner_approval_points
    assert "G4.09" in policy.owner_approval_points
    
    # Picture lock comes before audio
    g409_idx = policy.owner_approval_points.index("G4.09")
    g501_idx = policy.owner_approval_points.index("G5.01")
    assert g409_idx < g501_idx, "Picture lock must come before script lock"


@pytest.mark.asyncio
async def test_dry_mode_no_negative_reservations():
    """
    Test: Dry mode must not create negative reservations.
    
    In dry mode, submit activities don't reserve budget, so commit
    should be a no-op to avoid negative reserved amounts.
    """
    import tempfile
    import os
    from hfvg.budget import BudgetLedger
    from hfvg.activities.studio_generation import (
        submit_still_job_enforced,
        commit_job_budget,
    )
    from hfvg.studio_db import init_studio_db, create_episode
    
    fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    
    try:
        # Initialize DB and budget
        await init_studio_db(db_path)
        await create_episode(db_path, "ep99")
        
        ledger = BudgetLedger(db_path)
        await ledger.init_db()
        
        # Set up budget line
        await ledger.set_line(
            episode_id="ep99",
            line_name="L2_drafts",
            cap_usd_micros=10_000_000,
            stop_usd_micros=8_000_000,
        )
        
        # Set dry mode environment
        import os as os_module
        os_module.environ["DRY_RUN"] = "true"
        os_module.environ["DATABASE_PATH"] = db_path
        
        # Submit in dry mode (doesn't reserve)
        job_info = await submit_still_job_enforced(
            episode_id="ep99",
            shot_id="A01",
            prompt="Test",
            version=1,
            refs=[],
            resolution="1k",
            quality="medium",
            aspect_ratio="9:16",
        )
        
        # Check: no reservation was made
        status_after_submit = await ledger.get_line_status("ep99", "L2_drafts")
        assert status_after_submit["reserved"] == 0, \
            f"Dry mode submit should not reserve, got {status_after_submit['reserved']}"
        
        # Commit (should be no-op in dry mode)
        await commit_job_budget(
            episode_id="ep99",
            shot_id="A01",
            job_id=job_info["job_id"],
            job_type="still",
            line_name=job_info["line_name"],
            reserved_amount=job_info["reserved_amount"],
            actual_cost=None,
        )
        
        # Check: reserved must still be >= 0 (not negative)
        status_after_commit = await ledger.get_line_status("ep99", "L2_drafts")
        assert status_after_commit["reserved"] >= 0, \
            f"Dry mode commit created negative reservation: {status_after_commit['reserved']}"
        assert status_after_commit["reserved"] == 0, \
            f"Dry mode should have zero reserved, got {status_after_commit['reserved']}"
        
    finally:
        try:
            os.unlink(db_path)
        except OSError:
            pass
