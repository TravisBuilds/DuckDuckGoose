#!/bin/bash
#
# Red-green safety proof: Mutate protections and verify tests go RED, then GREEN when restored.
#
# Uses a temporary git worktree to isolate mutations - NEVER edits the main working tree.
# Treats syntax errors, SQL errors, and network failures as INVALID mutations.
# Prints a summary table at the end.
#
# Sharding (CI runs 6 shards in parallel, see .github/workflows/test.yml):
#   REDGREEN_SHARD=N REDGREEN_TOTAL_SHARDS=M bash scripts/redgreen.sh
#   Every declared probe/mutation gets a 0-based ordinal in declaration order; shard N runs the
#   ones with (ordinal % M) == N - 1 (round-robin, so shards stay balanced as mutations are added).
#   Each run writes one "<id>\t<status>\t<reason>" line per probe/mutation it ran to
#   REDGREEN_RESULTS_FILE (default /tmp/redgreen-results-shard-N-of-M.tsv). The CI summary job
#   feeds all shard files to scripts/redgreen_coverage.py, which fails unless the union covers
#   every declared id exactly once with PASS (or a SKIP listed in scripts/redgreen_skip.conf).
#

set -eu  # Fail on undefined variables AND command errors

WORKSPACE_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$WORKSPACE_ROOT"

SHARD_NUM="${REDGREEN_SHARD:-1}"
TOTAL_SHARDS="${REDGREEN_TOTAL_SHARDS:-1}"
if ! [[ "$SHARD_NUM" =~ ^[0-9]+$ && "$TOTAL_SHARDS" =~ ^[0-9]+$ ]] \
   || [ "$TOTAL_SHARDS" -lt 1 ] || [ "$SHARD_NUM" -lt 1 ] || [ "$SHARD_NUM" -gt "$TOTAL_SHARDS" ]; then
    echo "Invalid REDGREEN_SHARD=$SHARD_NUM / REDGREEN_TOTAL_SHARDS=$TOTAL_SHARDS (need 1 <= N <= M)" >&2
    exit 2
fi
echo "Running shard $SHARD_NUM of $TOTAL_SHARDS"
RESULTS_FILE="${REDGREEN_RESULTS_FILE:-/tmp/redgreen-results-shard-${SHARD_NUM}-of-${TOTAL_SHARDS}.tsv}"
case "$RESULTS_FILE" in /*) ;; *) RESULTS_FILE="$WORKSPACE_ROOT/$RESULTS_FILE" ;; esac
DECL_ORDINAL=-1

# True when the next declared probe/mutation belongs to this shard (advances the ordinal).
next_in_shard() {
    DECL_ORDINAL=$((DECL_ORDINAL + 1))
    [ $((DECL_ORDINAL % TOTAL_SHARDS)) -eq $((SHARD_NUM - 1)) ]
}

# Load skip configuration
SKIP_CONFIG="$WORKSPACE_ROOT/scripts/redgreen_skip.conf"
declare -A SKIP_REASONS
if [ -f "$SKIP_CONFIG" ]; then
    while IFS= read -r line || [ -n "$line" ]; do
        # Skip comments and empty lines
        [[ "$line" =~ ^[[:space:]]*# ]] && continue
        [[ -z "${line// }" ]] && continue
        
        # Parse "M-<num> reason" format
        if [[ "$line" =~ ^M-([0-9]+)[[:space:]]+(.+)$ ]]; then
            num="${BASH_REMATCH[1]}"
            reason="${BASH_REMATCH[2]}"
            SKIP_REASONS[$num]="$reason"
        fi
    done < "$SKIP_CONFIG"
fi

# Check if a mutation should be skipped
should_skip() {
    local num=$1
    [ -n "${SKIP_REASONS[$num]:-}" ]
}

get_skip_reason() {
    local num=$1
    echo "${SKIP_REASONS[$num]:-}"
}

# Create isolated worktree for mutations
MUTATION_WORKTREE="/tmp/redgreen-worktree-$$"
CURRENT_BRANCH="$(git rev-parse --abbrev-ref HEAD)"
CURRENT_COMMIT="$(git rev-parse HEAD)"
# pytest output of the latest run_test (run_test runs in a subshell: $$ stays this shell's pid)
LAST_RUN_OUTPUT="/tmp/redgreen_last_run_$$.txt"

cleanup_worktree() {
    rm -f "$LAST_RUN_OUTPUT"
    if [ -d "$MUTATION_WORKTREE" ]; then
        echo "Cleaning up worktree at $MUTATION_WORKTREE"
        git worktree remove --force "$MUTATION_WORKTREE" 2>/dev/null || true
        rm -rf "$MUTATION_WORKTREE"
    fi
}

# Ensure cleanup on exit
trap cleanup_worktree EXIT

# Create worktree using commit SHA (avoids conflict when branch is already checked out)
echo "Creating isolated worktree at $MUTATION_WORKTREE"
git worktree add "$MUTATION_WORKTREE" "$CURRENT_COMMIT" || {
    echo "Failed to create worktree"
    exit 1
}

# All mutations will run in the worktree
cd "$MUTATION_WORKTREE"

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

# Results tracking
declare -a MUTATION_NAMES
declare -a MUTATION_IDS
declare -a MUTATION_RESULTS  # "PASS" or "FAIL"
declare -a MUTATION_REASONS

PASS_COUNT=0
FAIL_COUNT=0
SKIP_COUNT=0
INVALID_COUNT=0

log_header() {
    echo -e "${BLUE}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
    echo -e "${BLUE}$1${NC}"
    echo -e "${BLUE}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
}

log_test() {
    echo ""
    echo -e "${YELLOW}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
    echo -e "${YELLOW}TEST $1: $2${NC}"
    echo -e "${YELLOW}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
}

log_red() {
    echo -e "${RED}[RED] $1${NC}"
}

log_green() {
    echo -e "${GREEN}[GREEN] $1${NC}"
}

# Run a test and classify result from JUnit XML
# Returns: PASS, FAIL_ASSERT, FAIL_OTHER, or INVALID
run_test() {
    local test_name=$1
    local junit_xml="/tmp/redgreen_junit_$$_$(date +%s).xml"
    local tmp_output="/tmp/redgreen_output_$$_$(date +%s).txt"
    rm -f "$LAST_RUN_OUTPUT"
    
    # Run pytest with JUnit XML output
    # 180s timeout with signal method (kills cleanly, writes junit)
    # faulthandler_timeout (160s) dumps stacks 20s before kill for diagnostics
    python3 -m pytest "$test_name" -p no:cacheprovider -q --junitxml="$junit_xml" --timeout=180 --timeout-method=signal -o faulthandler_timeout=160 -o addopts="--disable-socket --allow-unix-socket --allow-hosts=127.0.0.1,::1,localhost -p no:warnings" > "$tmp_output" 2>&1
    local exit_code=$?
    cp "$tmp_output" "$LAST_RUN_OUTPUT" 2>/dev/null || true
    
    # Check for timeout: junit "Failed: Timeout" or missing junit with timeout banner
    local is_timeout=false
    if grep -q "Failed: Timeout" "$junit_xml" 2>/dev/null || \
       ([ ! -f "$junit_xml" ] && grep -q "FAILED.*Timeout\|timeout.*exceeded\|timed out" "$tmp_output"); then
        is_timeout=true
    fi
    
    # Preserve output for CI artifacts only on:
    # - Baseline failures (determined by caller context)
    # - Non-AssertionError mutant failures (checked below)
    # - Timeouts (any phase)
    
    # Check for collection errors or syntax errors (INVALID mutation)
    if [ ! -f "$junit_xml" ] && [ "$is_timeout" = false ]; then
        if grep -q "SyntaxError\|IndentationError\|ImportError.*SyntaxError" "$tmp_output"; then
            rm -f "$junit_xml" "$tmp_output"
            echo "INVALID"
            return 0
        fi
    fi
    
    # Handle timeout case explicitly
    if [ "$is_timeout" = true ]; then
        if [ -n "${REDGREEN_ARTIFACTS_DIR:-}" ]; then
            mkdir -p "$REDGREEN_ARTIFACTS_DIR"
            local safe_name=$(echo "$test_name" | sed 's|/|_|g' | sed 's|::|__|g')
            cp "$tmp_output" "$REDGREEN_ARTIFACTS_DIR/pytest_${safe_name}_$(date +%s).txt" 2>/dev/null || true
        fi
        rm -f "$junit_xml" "$tmp_output"
        echo "TIMEOUT"
        return 0
    fi
    
    # Parse JUnit XML to classify failure
    # A mutation is caught only if:
    # 1. At least one <failure> with type="AssertionError"
    # 2. No <error> outcomes (collection/import/runtime errors)
    
    # Check if all tests passed
    if grep -q 'failures="0"' "$junit_xml" && grep -q 'errors="0"' "$junit_xml"; then
        rm -f "$junit_xml" "$tmp_output"
        echo "PASS"
        return 0
    fi
    
    # Check for <error> nodes (collection errors, import errors, etc.)
    if grep -q '<error' "$junit_xml"; then
        rm -f "$junit_xml" "$tmp_output"
        echo "FAIL_OTHER"
        return 0
    fi
    
    # Check for <failure> nodes with AssertionError
    # In pytest's JUnit XML, the failure message contains the exception type:
    # - AssertionError: message="AssertionError: ..." or message="assert ..."
    # - Other exceptions: message="ValueError: ..." etc.
    if grep -q '<failure' "$junit_xml"; then
        # Check if it's an AssertionError (not other exception types)
        # Look for failures that contain AssertionError or bare assert statements
        # But exclude failures with other exception types like ValueError, AttributeError, etc.
        if grep -o '<failure message="[^"]*"' "$junit_xml" | grep -qE 'message="(AssertionError:|assert [^a-z])'; then
            rm -f "$junit_xml" "$tmp_output"
            echo "FAIL_ASSERT"
            return 0
        fi
        
        # Failed with non-AssertionError exception
        rm -f "$junit_xml" "$tmp_output"
        echo "FAIL_OTHER"
        return 0
    fi
    
    # Failed but no failure/error nodes (shouldn't happen)
    rm -f "$junit_xml" "$tmp_output"
    echo "FAIL_OTHER"
    return 0
}

# Why a run did not end as expected: the tail of its pytest output goes to the log, the whole output
# to REDGREEN_ARTIFACTS_DIR (CI uploads it when the job fails). Call right after that run_test.
report_last_run() {
    local phase=$1
    local test_name=$2
    [ -s "$LAST_RUN_OUTPUT" ] || return 0
    echo "----- pytest output of the $phase run (last 80 lines) -----"
    tail -n 80 "$LAST_RUN_OUTPUT" || true
    echo "----- end of pytest output -----"
    if [ -n "${REDGREEN_ARTIFACTS_DIR:-}" ]; then
        mkdir -p "$REDGREEN_ARTIFACTS_DIR"
        local safe_name=$(echo "$test_name" | sed 's|/|_|g' | sed 's|::|__|g')
        cp "$LAST_RUN_OUTPUT" "$REDGREEN_ARTIFACTS_DIR/${phase}_run_${safe_name}_$(date +%s).txt" 2>/dev/null || true
    fi
}

# Test one probe (classifier verification)
test_probe() {
    local num=$1
    local name=$2
    local expected_class=$3  # "FAIL_ASSERT" or "FAIL_OTHER"
    local file=$4
    local test=$5
    shift 5
    local mutation_cmd=("$@")
    
    next_in_shard || return 0
    log_test "$num" "$name"
    
    # Step 1: Run baseline (should pass)
    log_green "Running baseline test (expecting PASS)..."
    baseline_result=$(run_test "$test")
    
    if [ "$baseline_result" != "PASS" ]; then
        echo -e "${RED}✗ FAIL: Baseline test does not pass ($baseline_result)${NC}"
        report_last_run baseline "$test"
        MUTATION_NAMES+=("$num. $name")
        MUTATION_IDS+=("$num")
        MUTATION_RESULTS+=("FAIL")
        MUTATION_REASONS+=("Baseline fails")
        FAIL_COUNT=$((FAIL_COUNT + 1))
        return
    fi
    
    echo -e "${GREEN}✓ Baseline passes${NC}"
    
    # Step 2: Apply mutation
    log_red "Applying mutation to $file..."
    "${mutation_cmd[@]}" "$file" 2>/dev/null || true  # a failing mutator is caught as "No file change"
    
    if ! git diff --quiet "$file"; then
        echo -e "${BLUE}Mutation applied (file changed)${NC}"
    else
        echo -e "${RED}✗ FAIL: Mutation did not change the file${NC}"
        MUTATION_NAMES+=("$num. $name")
        MUTATION_IDS+=("$num")
        MUTATION_RESULTS+=("FAIL")
        MUTATION_REASONS+=("No file change")
        FAIL_COUNT=$((FAIL_COUNT + 1))
        return
    fi
    
    # Step 3: Run mutated test and check classification
    log_red "Running mutated test (expecting $expected_class)..."
    mutated_result=$(run_test "$test")
    
    git checkout -- "$file" 2>/dev/null
    find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
    
    if [ "$mutated_result" = "INVALID" ]; then
        echo -e "${RED}✗ FAIL: Mutation caused syntax error${NC}"
        report_last_run probe "$test"
        MUTATION_NAMES+=("$num. $name")
        MUTATION_IDS+=("$num")
        MUTATION_RESULTS+=("FAIL")
        MUTATION_REASONS+=("Syntax error")
        FAIL_COUNT=$((FAIL_COUNT + 1))
        return
    fi
    
    if [ "$mutated_result" = "PASS" ]; then
        echo -e "${RED}✗ FAIL: Mutated test still passes${NC}"
        MUTATION_NAMES+=("$num. $name")
        MUTATION_IDS+=("$num")
        MUTATION_RESULTS+=("FAIL")
        MUTATION_REASONS+=("Not detected")
        FAIL_COUNT=$((FAIL_COUNT + 1))
        return
    fi
    
    # Check if classification matches expected
    if [ "$mutated_result" != "$expected_class" ]; then
        echo -e "${RED}✗ FAIL: Expected $expected_class but got $mutated_result${NC}"
        report_last_run probe "$test"
        MUTATION_NAMES+=("$num. $name")
        MUTATION_IDS+=("$num")
        MUTATION_RESULTS+=("FAIL")
        MUTATION_REASONS+=("Wrong classification: $mutated_result")
        FAIL_COUNT=$((FAIL_COUNT + 1))
        return
    fi
    
    echo -e "${GREEN}✓ Classified correctly as $expected_class${NC}"
    echo -e "${GREEN}━━━ ✓ PROBE VERIFICATION PASSED ━━━${NC}"
    
    MUTATION_NAMES+=("$num. $name")
        MUTATION_IDS+=("$num")
    MUTATION_RESULTS+=("PASS")
    MUTATION_REASONS+=("Correct classification")
    PASS_COUNT=$((PASS_COUNT + 1))
}

# Test one mutation
test_mutation() {
    local num=$1
    local name=$2
    local file=$3
    local test=$4
    shift 4
    local mutation_cmd=("$@")
    
    next_in_shard || return 0
    log_test "$num" "$name"
    
    # Check if this mutation should be skipped
    if should_skip "$num"; then
        local skip_reason=$(get_skip_reason "$num")
        echo -e "${YELLOW}⊘ SKIP: $skip_reason${NC}"
        MUTATION_NAMES+=("$num. $name")
        MUTATION_IDS+=("$num")
        MUTATION_RESULTS+=("SKIP")
        MUTATION_REASONS+=("$skip_reason")
        SKIP_COUNT=$((SKIP_COUNT + 1))
        return
    fi
    
    # Step 1: Run baseline (should pass)
    log_green "Running baseline test (expecting PASS)..."
    baseline_result=$(run_test "$test")
    baseline_exit=$?
    
    if [ "$baseline_result" = "INVALID" ]; then
        echo -e "${RED}✗ INVALID: Baseline test has errors (syntax/import/SQL)${NC}"
        report_last_run baseline "$test"
        MUTATION_NAMES+=("$num. $name")
        MUTATION_IDS+=("$num")
        MUTATION_RESULTS+=("INVALID")
        MUTATION_REASONS+=("Baseline has errors")
        INVALID_COUNT=$((INVALID_COUNT + 1))
        return
    fi
    
    if [ "$baseline_result" = "TIMEOUT" ]; then
        echo -e "${RED}✗ TIMEOUT: Baseline test timed out${NC}"
        report_last_run baseline "$test"
        MUTATION_NAMES+=("$num. $name")
        MUTATION_IDS+=("$num")
        MUTATION_RESULTS+=("FAIL")
        MUTATION_REASONS+=("Baseline timeout")
        FAIL_COUNT=$((FAIL_COUNT + 1))
        return
    fi
    
    if [ "$baseline_result" != "PASS" ]; then
        echo -e "${RED}✗ FAIL: Baseline test does not pass ($baseline_result)${NC}"
        report_last_run baseline "$test"
        # Save artifact for baseline failure
        if [ -n "${REDGREEN_ARTIFACTS_DIR:-}" ]; then
            mkdir -p "$REDGREEN_ARTIFACTS_DIR"
            local safe_name=$(echo "$test" | sed 's|/|_|g' | sed 's|::|__|g')
            python3 -m pytest "$test" -p no:cacheprovider -q --timeout=180 --timeout-method=signal -o faulthandler_timeout=160 -o addopts="--disable-socket --allow-unix-socket --allow-hosts=127.0.0.1,::1,localhost -p no:warnings" > "$REDGREEN_ARTIFACTS_DIR/baseline_fail_${safe_name}_$(date +%s).txt" 2>&1 || true
        fi
        MUTATION_NAMES+=("$num. $name")
        MUTATION_IDS+=("$num")
        MUTATION_RESULTS+=("FAIL")
        MUTATION_REASONS+=("Baseline fails")
        FAIL_COUNT=$((FAIL_COUNT + 1))
        return
    fi
    
    echo -e "${GREEN}✓ Baseline passes${NC}"
    
    # Step 2: Apply mutation
    log_red "Applying mutation to $file..."
    "${mutation_cmd[@]}" "$file" 2>/dev/null || true  # a failing mutator is caught as "No file change"
    
    # Verify mutation actually changed the file
    if ! git diff --quiet "$file"; then
        echo -e "${BLUE}Mutation applied (file changed)${NC}"
    else
        echo -e "${RED}✗ INVALID: Mutation did not change the file${NC}"
        MUTATION_NAMES+=("$num. $name")
        MUTATION_IDS+=("$num")
        MUTATION_RESULTS+=("INVALID")
        MUTATION_REASONS+=("No file change")
        INVALID_COUNT=$((INVALID_COUNT + 1))
        return
    fi
    
    # Step 3: Run mutated test (should fail with AssertionError)
    log_red "Running mutated test (expecting FAIL with AssertionError)..."
    mutated_result=$(run_test "$test")
    mutated_exit=$?
    
    if [ "$mutated_result" = "INVALID" ]; then
        echo -e "${RED}✗ INVALID: Mutation caused syntax error${NC}"
        report_last_run mutant "$test"
        git checkout -- "$file" 2>/dev/null
        MUTATION_NAMES+=("$num. $name")
        MUTATION_IDS+=("$num")
        MUTATION_RESULTS+=("INVALID")
        MUTATION_REASONS+=("Syntax error")
        INVALID_COUNT=$((INVALID_COUNT + 1))
        return
    fi
    
    if [ "$mutated_result" = "TIMEOUT" ]; then
        echo -e "${RED}✗ TIMEOUT: Mutated test timed out${NC}"
        report_last_run mutant "$test"
        git checkout -- "$file" 2>/dev/null
        MUTATION_NAMES+=("$num. $name")
        MUTATION_IDS+=("$num")
        MUTATION_RESULTS+=("FAIL")
        MUTATION_REASONS+=("Mutant timeout")
        FAIL_COUNT=$((FAIL_COUNT + 1))
        return
    fi
    
    if [ "$mutated_result" = "FAIL_OTHER" ]; then
        echo -e "${RED}✗ FAIL: Test failed with non-AssertionError (${mutated_result})${NC}"
        report_last_run mutant "$test"
        # Save artifact for non-AssertionError mutant failure
        if [ -n "${REDGREEN_ARTIFACTS_DIR:-}" ]; then
            mkdir -p "$REDGREEN_ARTIFACTS_DIR"
            local safe_name=$(echo "$test" | sed 's|/|_|g' | sed 's|::|__|g')
            python3 -m pytest "$test" -p no:cacheprovider -q --timeout=180 --timeout-method=signal -o faulthandler_timeout=160 -o addopts="--disable-socket --allow-unix-socket --allow-hosts=127.0.0.1,::1,localhost -p no:warnings" > "$REDGREEN_ARTIFACTS_DIR/mutant_fail_other_${safe_name}_$(date +%s).txt" 2>&1 || true
        fi
        git checkout -- "$file" 2>/dev/null
        MUTATION_NAMES+=("$num. $name")
        MUTATION_IDS+=("$num")
        MUTATION_RESULTS+=("FAIL")
        MUTATION_REASONS+=("Non-AssertionError")
        FAIL_COUNT=$((FAIL_COUNT + 1))
        return
    fi
    
    if [ "$mutated_result" != "FAIL_ASSERT" ]; then
        echo -e "${RED}✗ FAIL: Mutated test still passes (mutation had no effect)${NC}"
        git checkout -- "$file" 2>/dev/null
        MUTATION_NAMES+=("$num. $name")
        MUTATION_IDS+=("$num")
        MUTATION_RESULTS+=("FAIL")
        MUTATION_REASONS+=("Mutation ineffective")
        FAIL_COUNT=$((FAIL_COUNT + 1))
        return
    fi
    
    echo -e "${RED}✓ Mutated test fails with AssertionError (red confirmed)${NC}"
    
    # Step 4: Restore file
    log_green "Restoring file..."
    git checkout -- "$file" 2>/dev/null
    
    # Clear Python caches to ensure restored code is loaded
    find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
    
    # Verify restoration: fail if mutation leaked into working tree
    if ! git diff --quiet "$file"; then
        echo -e "${RED}✗ FAIL: Mutation leaked - file not fully restored${NC}"
        MUTATION_NAMES+=("$num. $name")
        MUTATION_IDS+=("$num")
        MUTATION_RESULTS+=("FAIL")
        MUTATION_REASONS+=("Restore incomplete")
        FAIL_COUNT=$((FAIL_COUNT + 1))
        return
    fi
    
    # Step 5: Run restored test (should pass)
    log_green "Running restored test (expecting PASS)..."
    restored_result=$(run_test "$test")
    restored_exit=$?
    
    if [ "$restored_result" = "INVALID" ]; then
        echo -e "${RED}✗ FAIL: Restored test has errors${NC}"
        report_last_run restored "$test"
        MUTATION_NAMES+=("$num. $name")
        MUTATION_IDS+=("$num")
        MUTATION_RESULTS+=("FAIL")
        MUTATION_REASONS+=("Restore failed")
        FAIL_COUNT=$((FAIL_COUNT + 1))
        return
    fi
    
    if [ "$restored_result" != "PASS" ]; then
        echo -e "${RED}✗ FAIL: Restored test does not pass ($restored_result)${NC}"
        report_last_run restored "$test"
        MUTATION_NAMES+=("$num. $name")
        MUTATION_IDS+=("$num")
        MUTATION_RESULTS+=("FAIL")
        MUTATION_REASONS+=("Restore didn't fix")
        FAIL_COUNT=$((FAIL_COUNT + 1))
        return
    fi
    
    echo -e "${GREEN}✓ Restored test passes (green confirmed)${NC}"
    echo -e "${GREEN}━━━ ✓ RED-GREEN PROOF PASSED ━━━${NC}"
    
    MUTATION_NAMES+=("$num. $name")
        MUTATION_IDS+=("$num")
    MUTATION_RESULTS+=("PASS")
    MUTATION_REASONS+=("Red → Green confirmed")
    PASS_COUNT=$((PASS_COUNT + 1))
}

# Print summary table
print_summary() {
    echo ""
    log_header "RED-GREEN SAFETY TEST SUMMARY"
    echo ""
    
    printf "%-50s %-10s %-30s\n" "Test" "Result" "Reason"
    printf "%-50s %-10s %-30s\n" "$(printf '%.0s─' {1..50})" "$(printf '%.0s─' {1..10})" "$(printf '%.0s─' {1..30})"
    
    for i in "${!MUTATION_NAMES[@]}"; do
        local name="${MUTATION_NAMES[$i]}"
        local result="${MUTATION_RESULTS[$i]}"
        local reason="${MUTATION_REASONS[$i]}"
        
        if [ "$result" = "PASS" ]; then
            printf "${GREEN}%-50s ✓ PASS     %-30s${NC}\n" "$name" "$reason"
        elif [ "$result" = "SKIP" ]; then
            printf "${YELLOW}%-50s ⊘ SKIP     %-30s${NC}\n" "$name" "$reason"
        elif [ "$result" = "INVALID" ]; then
            printf "${YELLOW}%-50s ⚠ INVALID  %-30s${NC}\n" "$name" "$reason"
        else
            printf "${RED}%-50s ✗ FAIL     %-30s${NC}\n" "$name" "$reason"
        fi
    done
    
    echo ""
    echo -e "${BLUE}Total tests: ${#MUTATION_NAMES[@]}${NC}"
    echo -e "${GREEN}Passed: $PASS_COUNT${NC}"
    echo -e "${YELLOW}Skipped: $SKIP_COUNT${NC}"
    echo -e "${YELLOW}Invalid: $INVALID_COUNT${NC}"
    echo -e "${RED}Failed: $FAIL_COUNT${NC}"
    echo ""
    
    # An INVALID id (baseline/mutant could not even run: missing deps, syntax/import error) proved
    # nothing, so it fails the shard too - a broken shard must not report green on its own.
    if [ $FAIL_COUNT -eq 0 ] && [ $INVALID_COUNT -eq 0 ]; then
        echo -e "${GREEN}✓✓✓ ALL RED-GREEN PROOFS PASSED ✓✓✓${NC}"
        return 0
    else
        echo -e "${RED}✗✗✗ SOME RED-GREEN PROOFS FAILED ✗✗✗${NC}"
        return 1
    fi
}

# Main tests
log_header "DuckDuckGoose Studio Red-Green Safety Proofs"
echo "Testing all critical safety mechanisms with mutation testing"
echo ""

# ─────────────────────────────────────────────────────────────────────────────
# PROBE MUTATIONS: Verify classifier detects wrong-reason failures
# ─────────────────────────────────────────────────────────────────────────────

log_header "PROBE TESTS: Verify JUnit XML classifier"
echo "These probes verify the classifier correctly rejects wrong-reason failures"
echo ""

# Positive control: real assertion should be caught (FAIL_ASSERT)
test_probe "PC" "Positive control: Real assertion caught" \
    "FAIL_ASSERT" \
    "tests/test_redgreen_probes.py" \
    "tests/test_redgreen_probes.py::test_probe_positive_control" \
    sed -i 's/assert value == 42/assert value == 999/'

# Probe P1: AttributeError (should FAIL_OTHER - wrong reason)
test_probe "P1" "Probe P1: AttributeError must report FAILED" \
    "FAIL_OTHER" \
    "tests/test_redgreen_probes.py" \
    "tests/test_redgreen_probes.py::test_probe_p1_attribute_error" \
    python3 scripts/mutate_probe_p1.py

# Probe P2: respx unmocked request (should FAIL_OTHER - wrong reason)
test_probe "P2" "Probe P2: respx unmocked must report FAILED" \
    "FAIL_OTHER" \
    "tests/test_redgreen_probes.py" \
    "tests/test_redgreen_probes.py::test_probe_p2_respx_unmocked" \
    python3 scripts/mutate_probe_p2.py

# Probe P3: RuntimeError during AssertionError handling (should FAIL_OTHER - wrong reason)
test_probe "P3" "Probe P3: RuntimeError in except must report FAILED" \
    "FAIL_OTHER" \
    "tests/test_redgreen_probes.py" \
    "tests/test_redgreen_probes.py::test_probe_p3_runtime_during_assert" \
    python3 scripts/mutate_probe_p3.py

test_probe "T1" "Probe T1: hung mutant must report TIMEOUT" \
    "TIMEOUT" \
    "tests/test_redgreen_probes.py" \
    "tests/test_redgreen_probes.py::test_probe_t1_timeout" \
    sed -i 's/delay = 0  # PROBE_T1_DELAY/delay = 30  # PROBE_T1_DELAY/'

echo ""
log_header "PRODUCTION SAFETY TESTS"
echo ""

# Ensure we're in the repo root
if [ ! -f "pyproject.toml" ]; then
    echo "Error: Must run from repository root"
    exit 1
fi

# 1. Live mode required
test_mutation 1 "Live mode required for generation" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_studio_safety.py::test_live_mode_required_for_generation" \
    sed -i "s/if not live_mode:/if False and not live_mode:/"

# 2. G1.08 required
test_mutation 2 "G1.08 credit plan approval required" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_studio_safety.py::test_g108_required_for_generation" \
    sed -i "s/if not g108_approved:/if False and not g108_approved:/"

# 3. Budget stop (atomic SQL check)
test_mutation 3 "Budget stop at 80% threshold (atomic)" \
    "hfvg/budget.py" \
    "tests/test_studio_safety.py::test_concurrent_reserves_respect_stop_threshold" \
    sed -i "s/AND (spent_usd_micros + reserved_usd_micros + ?) <= stop_usd_micros/AND (spent_usd_micros + reserved_usd_micros + ?) <= cap_usd_micros  -- MUTATED/"

# 4. Activity-level enforcement
test_mutation 4 "Activity-level enforcement (not just API)" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_redgreen_safety.py::test_activity_level_enforcement" \
    sed -i 's/if not live_mode:/if False:  # MUTATED/'

# 5. Idempotency
test_mutation 5 "Idempotent retry (no double-charge)" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_redgreen_safety.py::test_idempotent_retry_no_double_charge" \
    sed -i 's/key_input = f"{model_path}|{prompt}|{resolution}|{quality}|{aspect_ratio or \x27\x27}|{refs_str}|{anchor_str}|attempt:{attempt}"/key_input = str(uuid.uuid4())  # MUTATED - random idempotency key/'

# 6. Auth fail-closed
test_mutation 6 "Auth fail-closed (no default secret)" \
    "api/main.py" \
    "tests/test_redgreen_safety.py::test_auth_fail_closed" \
    sed -i -e 's/^    if (method, path) in PUBLIC_ROUTES:$/    if True:  # MUTATED: bypass the app-wide guard so the handler check is what is tested/' \
           -e '/^async def verify_auth_unified/,/^    """$/s/^    """$/    return  # MUTATED: skip all checks\n    """/'

# 7. Ledger math
test_mutation 7 "Ledger math (reserve, commit, release)" \
    "hfvg/budget.py" \
    "tests/test_studio_safety.py::test_ledger_math_reserve_commit_release" \
    sed -i '0,/spent_usd_micros = spent_usd_micros + ?/s//spent_usd_micros = spent_usd_micros + ? + 999/'  # Only first occurrence

# 8. Hard cap
test_mutation 8 "Hard cap enforcement" \
    "hfvg/budget.py" \
    "tests/test_budget.py::test_hard_cap_enforcement" \
    sed -i "s/if spent + reserved + amount > cap:/if False and spent + reserved + amount > cap:/"

# 9. Canary starts ShotWorkflow
test_mutation 9 "Canary starts real ShotWorkflow" \
    "hfvg/workflows/shot.py" \
    "tests/test_redgreen_safety.py::test_canary_starts_shot_workflow" \
    sed -i 's/@workflow.defn/#@workflow.defn  # MUTATED/'

# 10. Approval update reaches workflow (retargeted to @workflow.update)
test_mutation 10 "Approval update reaches workflow" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_redgreen_safety.py::test_approval_signal_reaches_episode_workflow" \
    sed -i -e '/@workflow.update/{N;/async def approve_g1_shot_plan/s/@workflow.update/# @workflow.update  # MUTATED/}' \
           -e 's/^\(\s*\)@approve_g1_shot_plan\.validator/\1# @approve_g1_shot_plan.validator  # MUTATED (validator needs the update; else import-time AttributeError)/' 

# ─────────────────────────────────────────────────────────────────────────────
# NEW MUTATIONS (Task #2): Additional safety protections
# ─────────────────────────────────────────────────────────────────────────────

# 11. API auth rejects invalid secret
test_mutation 11 "API rejects invalid/missing secrets" \
    "api/main.py" \
    "tests/test_redgreen_safety.py::test_api_auth_rejects_invalid_secret" \
    sed -i 's/^        if not secrets.compare_digest($/        if secrets.compare_digest(  # MUTATED: inverted logic/'

# 12. Episode 1,250 cap enforced
test_mutation 12 "Episode 60.00 USD cap" \
    "hfvg/budget.py" \
    "tests/test_redgreen_safety.py::test_episode_cap_enforced" \
    sed -i 's/if episode_total + amount > settings.episode_cap_usd_micros:/if False and episode_total + amount > settings.episode_cap_usd_micros:/'

# 13. DRY_RUN forces dry, never live
test_mutation 13 "DRY_RUN forces dry (never live)" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_redgreen_safety.py::test_dry_run_forces_dry_never_live" \
    sed -i 's/dry_run_env = os.getenv.*lower.*/dry_run_env = False  # MUTATED - force live/'

# 14. Canary route checks G1.08
test_mutation 14 "Canary route refuses without G1.08" \
    "api/main.py" \
    "tests/test_api_routes.py::test_canary_route_checks_g108" \
    sed -i 's/if not g108_approved:/if False and not g108_approved:  # MUTATED/'

# 15. Canary route checks live mode in non-dry
test_mutation 15 "Canary route requires live_mode in non-dry" \
    "api/main.py" \
    "tests/test_api_routes.py::test_canary_route_checks_live_mode" \
    sed -i 's/if not dry_run and not live_mode:/if False and not dry_run and not live_mode:  # MUTATED/'

# 16. Canary route actually starts workflow
test_mutation 16 "Canary route starts ShotWorkflow" \
    "api/main.py" \
    "tests/test_api_routes.py::test_canary_route_starts_workflow" \
    python3 scripts/mutate_workflow_start.py

# 17. Canary reserves L6 before workflow
test_mutation 17 "Canary reserves L6_reserve before workflow" \
    "api/main.py" \
    "tests/test_api_routes.py::test_canary_reserves_l6_before_workflow" \
    sed -i '/reserved = await ledger.reserve(/,/^        )$/c\        reserved = True  # MUTATED: skip the L6 reserve'

# 18. Still activity reserves budget
test_mutation 18 "Still activity reserves before provider call" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_redgreen_safety.py::test_still_activity_reserves_budget" \
    python3 scripts/mutate_reserve.py

# 19. Clip idempotency key
test_mutation 19 "Clip sends Idempotency-Key header" \
    "hfvg/providers/kling_video.py" \
    "tests/test_redgreen_safety.py::test_clip_idempotency_key_sent" \
    sed -i 's/headers = {"Idempotency-Key": idempotency_key}/headers = {}  # MUTATED - no idempotency key/'

# 20. Still approve sends signal
test_mutation 20 "Still approve route sends signal" \
    "api/main.py" \
    "tests/test_api_routes.py::test_still_approve_route_sends_signal" \
    sed -i 's/await handle.signal("stills_approved")/# MUTATED: skip signal; await handle.signal("stills_approved")/'

# 21-22: Clip approve tests removed (route removed - workflow doesn't wait for signal)

# ─────────────────────────────────────────────────────────────────────────────
# NEW MUTATIONS (Fixes #1-#8): PR #7 safety protections
# ─────────────────────────────────────────────────────────────────────────────

# 23. Audio stages (Round 4, G-AUD-1b): audio/mix/delivery runs only once the picture is
# assembled, current and not blocked by assembly QC (the old picture-lock gate G4.09 was removed in the
# 3-gate system; its test stays skipped and untouched). Intent: picture lock required before audio.
test_mutation 23 "M-23: Audio waits for a locked (non-blocking) picture" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_audio_delivery_workflow.py::TestDeliveryInEpisode::test_audio_waits_for_picture_lock" \
    sed -i 's/^        if self.assembly_sig is None or self._assembly_stale() or self._assembly_blocking():$/        if self.assembly_sig is None or self._assembly_stale():  # MUTATED/'

# 24. Delivery (Round 4, G-AUD-1b): the delivered master never auto-proceeds; G_FINAL_CUT still needs
# a human approval after a passing delivery QC (GX.01 was removed in the 3-gate system; its test stays
# skipped and untouched). Intent: delivery hold prevents auto-posting without approval.
test_mutation 24 "M-24: Delivery holds at G_FINAL_CUT until a human approves" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_audio_delivery_workflow.py::TestDeliveryInEpisode::test_delivery_pass_holds_for_final_cut_approval" \
    sed -i 's/^                        self.approved_g_final_cut and not self._assembly_blocking()$/                        not self._assembly_blocking()  # MUTATED/'

# 25. Stills approved wait (retargeted from human-approved check)
test_mutation 25 "Workflow waits for parent stills_approved signal" \
    "hfvg/workflows/shot.py" \
    "tests/test_shot_live.py::test_shot_workflow_human_approval_proceeds_to_clip" \
    sed -i 's/await workflow.wait_condition(self._released)/# await workflow.wait_condition(self._released)  # MUTATED/'

# 26. Idempotent release (clamp to current reserved)
test_mutation 26 "Idempotent release clamps to reserved" \
    "hfvg/budget.py" \
    "tests/test_exception_release.py::test_idempotent_release_safe" \
    python3 scripts/mutate_release_check.py

# 27. Overage commits actual cost
test_mutation 27 "Overage commits actual_cost not reserved" \
    "hfvg/budget.py" \
    "tests/test_exception_release.py::test_commit_handles_overage" \
    python3 scripts/mutate_overage.py

# 28. 5xx poll retry before release
test_mutation 28 "5xx poll retries before releasing budget" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_exception_release.py::test_poll_502_releases_reservation" \
    sed -i 's/max_retries_5xx = 3/max_retries_5xx = 0  # MUTATED - no retry/'

# 29. Canary L6 reconcile on failure
test_mutation 29 "Canary reconciles L6 on workflow failure" \
    "api/main.py" \
    "tests/test_api_routes.py::test_canary_l6_reconcile_on_failure" \
    sed -i 's/await _reconcile_canary_l6/pass  # MUTATED; await _reconcile_canary_l6/'

# 30. QC fail-closed without episode_id
test_mutation 30 "QC fails closed when episode_id is missing" \
    "hfvg/activities/qc.py" \
    "tests/test_shot_live.py::test_qc_fail_closed_without_episode_id" \
    sed -i 's/if not episode_id:/if False and not episode_id:  # MUTATED - allow missing episode_id/'

# 31. QC escalates in live mode
test_mutation 31 "QC escalates to human review in live mode" \
    "hfvg/activities/qc.py" \
    "tests/test_shot_live.py::test_qc_escalates_in_live_mode" \
    sed -i 's/"escalate": True,/"escalate": False,  # MUTATED - auto-pass instead of escalate/'

# ─────────────────────────────────────────────────────────────────────────────
# NEW MUTATIONS (Final Fix Round): R2, R3, R4, R5
# ─────────────────────────────────────────────────────────────────────────────

# 32. M-R2a: Random workflow-ID suffix for canary (409 can never fire)
test_mutation 32 "Canary uses stable workflow ID (409 detection)" \
    "api/main.py" \
    "tests/test_api_routes.py::test_canary_concurrent_409" \
    sed -i 's/workflow_id = f"{episode_id}-canary-{first_shot_id}"/workflow_id = f"{episode_id}-canary-{first_shot_id}-{uuid.uuid4().hex[:8]}"  # MUTATED/'

# 33. M-R2b: Delete WorkflowAlreadyStartedError -> 409 handling
test_mutation 33 "Canary handles WorkflowAlreadyStartedError with 409" \
    "api/main.py" \
    "tests/test_api_routes.py::test_canary_concurrent_409" \
    sed -i '/^    except WorkflowAlreadyStartedError:/,/^    except Exception as e:/{/^    except Exception as e:/!d}'

# 34. M-R2d: Approve route lets exception propagate (500) on completed canary
test_mutation 34 "Approve route returns 409 on completed workflow" \
    "api/main.py" \
    "tests/test_api_routes.py::test_approve_completed_canary_409" \
    sed -i 's/if status != WorkflowExecutionStatus.RUNNING:/if False and status != WorkflowExecutionStatus.RUNNING:  # MUTATED/'

# 35. M-R2e: Live-mode estimate failure falls back to a default amount
test_mutation 35 "Live canary fails closed without estimate" \
    "api/main.py" \
    "tests/test_api_routes.py::test_canary_live_estimate_fail_closed" \
    sed -i -e '/still_estimate = await still_provider.estimate_usd_micros(/,/await still_provider.close()/{s/raise HTTPException(/still_estimate = 100_000; _mutated = dict(  # MUTATED fallback estimate/}' -e '/clip_estimate = await clip_provider.estimate_usd_micros(/,/await clip_provider.close()/{s/raise HTTPException(/clip_estimate = 100_000; _mutated = dict(  # MUTATED fallback estimate/}'

# 36. M-R3a: Drop character descriptions from composed prompt
test_mutation 36 "Prompt includes character descriptions" \
    "hfvg/continuity_parser.py" \
    "tests/test_continuity_parser.py::test_prompt_kit_resolves_characters" \
    sed -i 's/char_descriptions.append(char_info\["description"\])/pass  # MUTATED - description dropped/'

# 37. M-R3b: Allow live still with unresolved character code
test_mutation 37 "Live mode refuses unresolved character codes" \
    "hfvg/continuity_parser.py" \
    "tests/test_continuity_parser.py::test_prompt_kit_live_refuses_unresolved" \
    sed -i 's/if prompt_kit and unresolved_codes:/if False and prompt_kit and unresolved_codes:  # MUTATED/'

# 38. M-R3d: Omit aspect_ratio from still request
test_mutation 38 "Still request includes aspect_ratio" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_provider_contracts.py::test_still_activity_passes_aspect_ratio" \
    sed -i 's/aspect_ratio=aspect_ratio,/# aspect_ratio=aspect_ratio,  # MUTATED/'

# 39. Legacy plan import conversion (app credits -> usd_micros) constant
test_mutation 39 "Legacy plan import converts at 47_500 usd_micros per app credit" \
    "hfvg/budget.py" \
    "tests/test_ledger_races.py::test_stop_threshold_validation" \
    sed -i 's/^LEGACY_APP_CREDIT_USD_MICROS = 47_500/LEGACY_APP_CREDIT_USD_MICROS = 75_000  # MUTATED/'

# 40. M-R4b: Episode cap default no longer 60.00 USD
test_mutation 40 "Episode cap default is 60.00 USD" \
    "hfvg/budget.py" \
    "tests/test_budget.py::test_default_settings_are_literal_dollars" \
    sed -i 's/^DEFAULT_EPISODE_CAP_USD = "60.00"/DEFAULT_EPISODE_CAP_USD = "1250.00"  # MUTATED/'

# 41. M-R4c: Change >= to > in stop check
test_mutation 41 "Reserve to exactly stop threshold triggers at_stop" \
    "hfvg/budget.py" \
    "tests/test_budget.py::test_80_percent_stop" \
    sed -i 's/at_stop = total_committed >= stop$/at_stop = total_committed > stop  # MUTATED/'

# 42. M-R5a: review_clip returns passed=True in live mode
test_mutation 42 "review_clip escalates in live mode" \
    "hfvg/activities/qc.py" \
    "tests/test_shot_live.py::test_review_clip_escalates_in_live_mode" \
    sed -i '/async def review_clip/,${/Live mode confirmed/,${s/"passed": False,/"passed": True,  # MUTATED/}}'

# 43. M-R5b: DRY_RUN=false + DB live off returns passed=True
test_mutation 43 "DRY_RUN=false + DB live off escalates" \
    "hfvg/activities/qc.py" \
    "tests/test_shot_live.py::test_review_clip_dry_run_false_live_off_escalates" \
    sed -i 's/"escalate": True,$/"passed": True, "escalate": False,  # MUTATED/'

# ─────────────────────────────────────────────────────────────────────────────
# R1 MUTATIONS: Poll timeout behavior (keeps reservation, marks pending_reconcile)
# ─────────────────────────────────────────────────────────────────────────────

# M-R1a: in the timeout/cancel/exhaustion path, call the ledger release (restore old behaviour)
test_mutation 44 "Poll exhaustion keeps reservation (no release)" \
    "hfvg/workflows/shot.py" \
    "tests/test_poll_timeout.py::test_poll_timeout_keeps_reservation" \
    sed -i '/Exhausted polling window/,/raise RuntimeError/{ /await workflow.execute_activity/,/retry_policy=retry_policy,/{ s/mark_job_pending_reconcile/release_job_budget/; s/args=\[self.episode_id, self.shot_id, job_id, job_type\]/args=[self.episode_id, self.shot_id, job_id, job_type, line_name, reserved_amount, "Poll exhausted"]/; } }'

# M-R1b: make the generic exception handler release the reservation
test_mutation 45 "Poll exception does not release reservation" \
    "hfvg/workflows/shot.py" \
    "tests/test_poll_timeout.py::test_poll_activity_errors_do_not_release_runtime" \
    sed -i '/async def _poll_job_to_completion/,/@workflow.run/{/Poll activity error on attempt/a\                await workflow.execute_activity(release_job_budget, args=[self.episode_id, self.shot_id, job_id, job_type, line_name, reserved_amount, "Exception"], start_to_close_timeout=timedelta(seconds=30), retry_policy=retry_policy)  # MUTATED - release on exception
}'

# M-R1c: on poll exhaustion, resubmit the job once
test_mutation 46 "Poll exhaustion never resubmits" \
    "hfvg/workflows/shot.py" \
    "tests/test_poll_timeout.py::test_poll_single_provider_submit" \
    sed -i '/Exhausted polling window/i\        # MUTATED: resubmit once\n        await workflow.execute_activity(submit_still_job_enforced, args=[self.episode_id, self.shot_id, "retry", 1, [], "1k", "medium", "9:16"], start_to_close_timeout=timedelta(minutes=2), retry_policy=retry_policy)\n'

# ─────────────────────────────────────────────────────────────────────────────
# P1 MUTATIONS: dollar ledger (integer usd_micros)
# ─────────────────────────────────────────────────────────────────────────────

# 47. M-P1a: `>=` to `>` in the episode stop check (summary flag at exactly 48.00 USD)
test_mutation 47 "M-P1a Episode at_stop uses >= (exactly 48.00 USD is at stop)" \
    "hfvg/budget.py" \
    "tests/test_budget.py::test_episode_cap_default_60_usd_and_stop_48" \
    sed -i 's/"episode_at_stop": episode_total >= settings.episode_stop_usd_micros,/"episode_at_stop": episode_total > settings.episode_stop_usd_micros,  # MUTATED/'

# 48. M-P1b: stop uses the cap instead of 80%
test_mutation 48 "M-P1b Stop threshold is 80% of cap, not the cap" \
    "hfvg/budget.py" \
    "tests/test_budget.py::test_init_episode_budget" \
    sed -i 's|^    return cap_usd_micros \* stop_percent // 100$|    return cap_usd_micros  # MUTATED: stop == cap|'

# 49. M-P1c: release can go negative
test_mutation 49 "M-P1c Release is clamped to the hold (never negative)" \
    "hfvg/budget.py" \
    "tests/test_budget.py::test_release_over_hold_is_clamped_never_negative" \
    python3 scripts/mutate_release_check.py

# 50. M-P1d: GC.01 headroom check removed
test_mutation 50 "M-P1d GC.01 headroom refuses low balance" \
    "hfvg/budget.py" \
    "tests/test_budget.py::test_gc01_headroom_refuses_when_balance_too_low" \
    sed -i 's/if balance_after_hold < settings.gc01_headroom_usd_micros:/if False and balance_after_hold < settings.gc01_headroom_usd_micros:  # MUTATED/'

# 51. M-P1e: commit uses reserved instead of actual on overage
test_mutation 51 "M-P1e Commit spends actual cost on overage" \
    "hfvg/budget.py" \
    "tests/test_budget.py::test_commit_overage_spends_actual_not_reserved" \
    python3 scripts/mutate_overage.py

# 52. M-P1f: float arithmetic reintroduced (cap * 0.8)
test_mutation 52 "M-P1f Stop uses integer arithmetic (no float drift)" \
    "hfvg/budget.py" \
    "tests/test_budget.py::test_stop_is_integer_80_percent_no_float_drift" \
    sed -i 's|^    return cap_usd_micros \* stop_percent // 100$|    return cap_usd_micros * 0.8  # MUTATED: float|'

# 53. M-P1g: revision reserve usable without the revision tag
test_mutation 53 "M-P1g Revision reserve requires the revision tag" \
    "hfvg/budget.py" \
    "tests/test_budget.py::test_revision_reserve_requires_revision_tag" \
    sed -i 's/if line_name == REVISION_LINE and not revision:/if False and line_name == REVISION_LINE and not revision:  # MUTATED/'

# 54. M-P1h: micro-dollar conversion off by 10x
test_mutation 54 "M-P1h USD to usd_micros conversion is 1_000_000" \
    "hfvg/pricing.py" \
    "tests/test_budget.py::test_usd_micro_conversion_literals" \
    sed -i 's/^MICROS_PER_USD = 1_000_000/MICROS_PER_USD = 10_000_000  # MUTATED/'

# ─────────────────────────────────────────────────────────────────────────────
# P2/P3 MUTATIONS: Seedance, routing, declined_preset_id, prompt lint
# ─────────────────────────────────────────────────────────────────────────────

# 55. M-P2a Seedance generate_audio is always false
test_mutation 55 "M-P2a Seedance generate_audio is always false" \
    "hfvg/providers/seedance_video.py" \
    "tests/test_seedance_routing.py::test_seedance_request_body_exact_and_audio_false" \
    sed -i 's/"generate_audio": False,  # always false/"generate_audio": True,  # MUTATED/'

# 56. M-P2b Seedance refuses duration 3 (min 4 s)
test_mutation 56 "M-P2b Seedance refuses duration 3 (min 4 s)" \
    "hfvg/providers/seedance_video.py" \
    "tests/test_seedance_routing.py::test_seedance_refuses_short_and_long_durations_before_any_request" \
    sed -i 's/if duration < MIN_DURATION_S:/if duration < 3:  # MUTATED/'

# 57. M-P2c Planner never routes wet shots to Seedance
test_mutation 57 "M-P2c Planner never routes wet shots to Seedance" \
    "hfvg/routing.py" \
    "tests/test_seedance_routing.py::test_planner_never_routes_wet_shot_to_seedance" \
    sed -i 's/^        if blocked and not override:/        if blocked and not override and False:  # MUTATED/'

# 58. M-P2d declined_preset_id is sent on Kling requests
test_mutation 58 "M-P2d declined_preset_id is sent on Kling requests" \
    "hfvg/providers/kling_video.py" \
    "tests/test_seedance_routing.py::test_declined_preset_sent_on_kling_request" \
    sed -i 's/^        apply_declined_preset(payload)$/        pass  # MUTATED/'

# 59. M-P2e declined_preset_id is sent on still requests
test_mutation 59 "M-P2e declined_preset_id is sent on still requests" \
    "hfvg/providers/higgsfield_still.py" \
    "tests/test_seedance_routing.py::test_declined_preset_sent_on_still_request" \
    sed -i 's/^        apply_declined_preset(payload)$/        pass  # MUTATED/'

# 60. M-P2f Seedance end_image_url is sent
test_mutation 60 "M-P2f Seedance end_image_url is sent" \
    "hfvg/providers/seedance_video.py" \
    "tests/test_seedance_routing.py::test_seedance_end_image_url_is_sent" \
    sed -i 's/^            payload\["end_image_url"\] = end_image_url$/            pass  # MUTATED/'

# 61. M-P2g Seedance model path is bytedance/seedance-2.5/image-to-video
test_mutation 61 "M-P2g Seedance model path is bytedance/seedance-2.5/image-to-video" \
    "hfvg/providers/seedance_video.py" \
    "tests/test_seedance_routing.py::test_seedance_model_path_is_documented_literal" \
    sed -i 's|^SEEDANCE_MODEL_PATH = .*|SEEDANCE_MODEL_PATH = "bytedance/seedance-2.0/image-to-video"  # MUTATED|'

# 62. M-P2h Seedance resolution is forwarded (not fixed 480p)
test_mutation 62 "M-P2h Seedance resolution is forwarded (not fixed 480p)" \
    "hfvg/providers/seedance_video.py" \
    "tests/test_seedance_routing.py::test_seedance_resolution_is_forwarded" \
    sed -i 's/^            "resolution": resolution,$/            "resolution": "480p",  # MUTATED/'

# 63. M-P2i Seedance 1080p estimate uses the 1080p rate
test_mutation 63 "M-P2i Seedance 1080p estimate uses the 1080p rate" \
    "hfvg/providers/seedance_video.py" \
    "tests/test_seedance_routing.py::test_seedance_estimates_use_per_resolution_rates" \
    sed -i 's/rate_table_estimate(SEEDANCE_RATE_KEY, resolution, duration)/rate_table_estimate(SEEDANCE_RATE_KEY, "480p", duration)  # MUTATED/'

# 64. M-P3a Lint checks the count clause
test_mutation 64 "M-P3a Lint checks the count clause" \
    "hfvg/prompt_lint.py" \
    "tests/test_prompt_lint.py::test_missing_count_clause_refused" \
    sed -i -e 's/^        if not found:/        if False:  # MUTATED/' -e 's/^        elif any(n != count for n in found):/        elif False:  # MUTATED/'

# 65. M-P3b Lint forbids 'nothing else moves'
test_mutation 65 "M-P3b Lint forbids 'nothing else moves'" \
    "hfvg/compat/legacy_show.py" \
    "tests/test_prompt_lint.py::test_nothing_else_moves_is_forbidden" \
    sed -i 's/^FORBIDDEN_PHRASES = ("nothing else moves", "realistic wild")$/FORBIDDEN_PHRASES = ("realistic wild",)  # MUTATED/'

# 66. M-P3c Lint is enforced in live mode  
test_mutation 66 "M-P3c Lint is enforced in live mode" \
    "hfvg/prompt_lint.py" \
    "tests/test_prompt_lint.py::test_live_still_lint_failure_refuses_before_estimate_reserve_and_submit" \
    sed -i '/^    if problems and live:$/,/^    for problem in problems:$/{ /^    if problems and live:$/s/.*/    if problems and False:  # MUTATED/; }'

# 67. M-P3d Lint applies the banned-decor list
test_mutation 67 "M-P3d Lint applies the banned-decor list" \
    "hfvg/prompt_lint.py" \
    "tests/test_prompt_lint.py::test_banned_decor_words_forbidden" \
    sed -i 's/^    for word in rules.banned_words:$/    for word in ():  # MUTATED/'

# 68. M-P3e Lint requires the antler clause when an antler character is present
test_mutation 68 "M-P3e Lint requires the antler clause when an antler character is present" \
    "hfvg/compat/legacy_show.py" \
    "tests/test_prompt_lint.py::test_antler_clause_required_when_antler_character_present" \
    sed -i 's/^    if antler_codes:$/    if False:  # MUTATED/'

# 69. M-R4a shot_meta.count comes from shots.json
test_mutation 69 "M-R4a shot_meta.count comes from shots.json" \
    "hfvg/shot_data.py" \
    "tests/test_round4_shot_data.py::test_shot_meta_filled_from_shots_json" \
    sed -i 's/^                "count": count,$/                "count": count + 1,  # MUTATED/'

# 70. M-R4b prompt from shots.json is used as-is
test_mutation 70 "M-R4b prompt from shots.json is used as-is" \
    "hfvg/shot_data.py" \
    "tests/test_round4_shot_data.py::test_prompt_is_used_as_is" \
    sed -i 's/^            "prompt": prompt,  # AS-IS: never recomposed$/            "prompt": prompt.strip(),  # MUTATED/'

# 71. M-R4c SHOTS_JSON_PATH env override is honoured
test_mutation 71 "M-R4c SHOTS_JSON_PATH env override is honoured" \
    "hfvg/shot_data.py" \
    "tests/test_round4_shot_data.py::test_shots_json_path_env_override" \
    sed -i '/^def shots_json_path/,/^def refs_json_path/ s/return Path(override)/return Path("\/nonexistent-MUTATED")/'

# 72. M-R4d Live refuses when shots.json is missing
test_mutation 72 "M-R4d Live refuses when shots.json is missing" \
    "hfvg/shot_data.py" \
    "tests/test_round4_shot_data.py::test_live_refuses_without_shots_json" \
    sed -i 's/^        if require:$/        if False:  # MUTATED/'

# 73. M-R4e Live refuses beatmap/shots.json id mismatch
test_mutation 73 "M-R4e Live refuses beatmap/shots.json id mismatch" \
    "hfvg/shot_data.py" \
    "tests/test_round4_shot_data.py::test_merge_requires_matching_shot_sets_in_live" \
    sed -i 's/^    if require and beat_ids != set(plans):$/    if False:  # MUTATED/'

# 74. M-R4f DRY_RUN=false forces per-shot data requirement
test_mutation 74 "M-R4f DRY_RUN=false forces per-shot data requirement" \
    "hfvg/activities/workflow_support.py" \
    "tests/test_round4_shot_data.py::test_parse_beatmap_activity_merges_and_live_requires" \
    sed -i 's/^    return bool(require) or os.getenv("DRY_RUN", "true").lower() != "true"$/    return bool(require)  # MUTATED/'

# 75. M-R4g per-shot duration from shots.json (E05 12 s, 3 s stays 3 s)
test_mutation 75 "M-R4g per-shot duration from shots.json (E05 12 s, 3 s stays 3 s)" \
    "hfvg/shot_data.py" \
    "tests/test_round4_shot_data.py::test_params_carry_model_duration_and_end_frame" \
    sed -i 's/^                "duration": duration,$/                "duration": 5.0,  # MUTATED/'

# 76. M-R4h per-shot model from shots.json
test_mutation 76 "M-R4h per-shot model from shots.json" \
    "hfvg/shot_data.py" \
    "tests/test_round4_shot_data.py::test_params_carry_model_duration_and_end_frame" \
    sed -i 's/^                "model": model,$/                "model": "kling",  # MUTATED/'

# 77. M-R4i end_frame flag from shots.json
test_mutation 77 "M-R4i end_frame flag from shots.json" \
    "hfvg/shot_data.py" \
    "tests/test_round4_shot_data.py::test_params_carry_model_duration_and_end_frame" \
    sed -i 's/"end_frame": end_frame,/"end_frame": False,  # MUTATED/'

# 78. M-R4j dry clip reservation uses real model and duration
test_mutation 78 "M-R4j dry clip reservation uses real model and duration" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_round4_shot_data.py::test_dry_clip_reservation_uses_model_and_duration" \
    sed -i 's/clip_call_usd_micros(route.model, tier, duration, route.resolution),$/clip_call_usd_micros("kling", tier, 5, "720p"),  # MUTATED/'

# 79. M-R4k Seedance draft estimate uses the 480p rate
test_mutation 79 "M-R4k Seedance draft estimate uses the 480p rate" \
    "hfvg/routing.py" \
    "tests/test_round4_shot_data.py::test_dry_clip_estimates_use_real_model_and_duration" \
    sed -i 's/^    return SEEDANCE_TIER_RESOLUTION\["draft" if tier == "draft" else "final"\]$/    return SEEDANCE_TIER_RESOLUTION["final"]  # MUTATED/'

# 80. M-R4l Live start+end shot without end image is refused
test_mutation 80 "M-R4l Live start+end shot without end image is refused" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_round4_shot_data.py::test_live_start_end_shot_without_end_image_is_refused_before_spend" \
    sed -i 's/^        if (shot_meta or {}).get("end_frame") and not end_image_url:$/        if False:  # MUTATED/'

# 81. M-R4m Live still held when planned refs are missing
test_mutation 81 "M-R4m Live still held when planned refs are missing" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_round4_shot_data.py::test_live_still_with_missing_refs_is_held_before_spend" \
    sed -i '/# Refs gate: a shot never runs/,+1 s/if missing_refs:/if False:  # MUTATED/'

# 82. M-R4n Live clip held when planned refs are missing
test_mutation 82 "M-R4n Live clip held when planned refs are missing" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_round4_shot_data.py::test_live_clip_with_missing_refs_is_held_before_spend" \
    sed -i '/# A shot never runs without its planned refs/,+1 s/if missing_refs:/if False:  # MUTATED/'

# 83. M-R4o Still activity refuses refs over the limit
test_mutation 83 "M-R4o Still activity refuses refs over the limit" \
    "hfvg/preflight.py" \
    "tests/test_round4_shot_data.py::test_live_still_over_ref_limit_is_refused_not_truncated" \
    sed -i 's/^    if len(assembled) > cap:$/    if False:  # MUTATED/'

# 84. M-R4p Still provider refuses instead of truncating refs
test_mutation 84 "M-R4p Still provider refuses instead of truncating refs" \
    "hfvg/providers/higgsfield_still.py" \
    "tests/test_round4_shot_data.py::test_still_provider_refuses_instead_of_truncating_refs" \
    sed -i 's/^            if len(image_urls) > max_refs:$/            if False:  # MUTATED/'

# 85. M-R4q Workflow passes the shot's refs to the still activity
test_mutation 85 "M-R4q Workflow passes the shot's refs to the still activity" \
    "hfvg/workflows/shot.py" \
    "tests/test_round4_shot_data.py::test_shot_workflow_passes_refs_and_missing_refs_captured_in_stub_activity" \
    sed -i '/submit_still_job_enforced/,/shot_plan\.get("missing_refs"/{ /^[[:space:]]*refs,$/s/.*/                                [],  # MUTATED - no refs/; }'

# 86. M-R4r Workflow passes missing refs to the still activity
test_mutation 86 "M-R4r Workflow passes missing refs to the still activity" \
    "hfvg/workflows/shot.py" \
    "tests/test_round4_shot_data.py::test_shot_workflow_passes_refs_and_missing_refs_captured_in_stub_activity" \
    sed -i '/self\.shot_id,$/,/shot_plan\.get("missing_refs"/{ s/shot_plan\.get("missing_refs", \[\]),  # planned refs not on disk: live refuses$/[],  # MUTATED - no missing_refs/; }'

# 87. M-R4s Workflow uses the shot's real clip duration
test_mutation 87 "M-R4s Workflow uses the shot's real clip duration" \
    "hfvg/workflows/shot.py" \
    "tests/test_round4_shot_data.py::test_shot_workflow_passes_real_model_duration_tags_to_clip" \
    sed -i 's/^                duration = params.get("duration", 5.0)$/                duration = 5.0  # MUTATED/'

# 88. M-R4t Workflow uses the shot's model
test_mutation 88 "M-R4t Workflow uses the shot's model" \
    "hfvg/workflows/shot.py" \
    "tests/test_round4_shot_data.py::test_shot_workflow_passes_real_model_duration_tags_to_clip" \
    sed -i '/# explicit routing/s/params\.get("model", "kling"),/"kling",  # MUTATED/'

# 89. M-R4u Workflow passes shot tags (wet) to the clip activity
test_mutation 89 "M-R4u Workflow passes shot tags (wet) to the clip activity" \
    "hfvg/workflows/shot.py" \
    "tests/test_round4_shot_data.py::test_shot_workflow_passes_real_model_duration_tags_to_clip" \
    sed -i '/# explicit routing/{n; s/shot_plan\.get("tags", \[\]),/[],  # MUTATED/; }'

# 90. M-R4v Workflow passes missing refs to the clip activity
test_mutation 90 "M-R4v Workflow passes missing refs to the clip activity" \
    "hfvg/workflows/shot.py" \
    "tests/test_round4_shot_data.py::test_shot_workflow_passes_real_model_duration_tags_to_clip" \
    sed -i '/submit_clip_job_enforced/,/start_to_close_timeout=timedelta/{ /shot_plan.get("missing_refs", \[\]),/s/.*/                                [],  # MUTATED - no missing_refs/; }'

# 91. M-R4w End-frame generation succeeds in both dry and live modes
test_mutation 91 "M-R4w End-frame generation succeeds in both dry and live modes" \
    "hfvg/workflows/shot.py" \
    "tests/test_round4_shot_data.py::test_shot_workflow_end_frame_dry_gets_placeholder_and_live_waits_for_signal" \
    sed -i '/Generate end-frame still if required/,/if params\.get("end_frame"):/{ /if params\.get("end_frame"):/s/.*/                    if False:  # MUTATED/; }'

# 92. M-R4x End-image URL is stored from the end-frame still result
test_mutation 92 "M-R4x End-image URL is stored from the end-frame still result" \
    "hfvg/workflows/shot.py" \
    "tests/test_round4_shot_data.py::test_shot_workflow_end_frame_dry_gets_placeholder_and_live_waits_for_signal" \
    sed -i '/self\.end_still_asset = end_still_result/{ n; s/self\.end_image_url = end_still_result\["url"\]/self.end_image_url = "MUTATED-url"/; }'

# 93. EXPECTED SKIP: Signal pattern obsolete (architecture changed)
# shot.py lines 83-117: end-frame generation happens synchronously in run() before stills_approved wait.
# Signal handler set_end_image (lines 132-135) exists but is NEVER called - no signal sender remains.
# Old async pattern (signal → set → proceed) replaced by synchronous (generate → wait → proceed).
# Proof: shot.py line 83 'if shot_plan.get("end_frame")' runs before line 123 'await workflow.wait_condition'.
# Test validates synchronous path works; signal path cannot be tested as it doesn't execute.
test_mutation 93 "M-R4y SKIP: Synchronous generation replaced async signal" \
    "hfvg/workflows/shot.py" \
    "tests/test_round4_shot_data.py::test_shot_workflow_end_frame_dry_gets_placeholder_and_live_waits_for_signal" \
    true  # Expected skip - no mutation needed

# 94. M-R4z Workflow passes the end image to the clip activity
test_mutation 94 "M-R4z Workflow passes the end image to the clip activity" \
    "hfvg/workflows/shot.py" \
    "tests/test_round4_shot_data.py::test_shot_workflow_end_frame_dry_gets_placeholder_and_live_waits_for_signal" \
    sed -i '/Use the end_image_url that was generated before Gate 2/{ n; s/end_image_url = self\.end_image_url if params\.get("end_frame") else None/end_image_url = None  # MUTATED/; }'

# 95. M-R4A G2_SCENE_STILLS gate triggers when a shot has missing refs
test_mutation 95 "M-R4A G2_SCENE_STILLS gate triggers when a shot has missing refs" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_round4_shot_data.py::test_g2_detects_missing_refs_and_recheck_merges_data" \
    sed -i '/def _needs_new_refs/,/^    def/{ /return bool(self\._collect_missing_refs(shots))/s/.*/        return False  # MUTATED/; }'

# 96. M-R4B Live shot activity refuses when refs are missing  
test_mutation 96 "M-R4B Live shot activity refuses when refs are missing" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_round4_shot_data.py::test_shot_workflow_passes_refs_to_still_provider_activity" \
    sed -i '/# Refs gate.*shot never runs without its planned refs/{n; s/if missing_refs:/if False:  # MUTATED/; }'

# 97. M-R4C Recheck updates shot plans with new ref data
test_mutation 97 "M-R4C Recheck updates shot plans with new ref data" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_round4_shot_data.py::test_g2_detects_missing_refs_and_recheck_merges_data" \
    sed -i 's/shots = self._merge_rechecked_refs(shots, rechecked)/shots = shots  # MUTATED - no merge/'

# 98. M-R4D Episode workflow loads per-shot data for its episode
test_mutation 98 "M-R4D Episode workflow loads per-shot data for its episode" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_round4_shot_data.py::test_g201_triggers_for_new_refs_and_plans_carry_data" \
    sed -i '/parse_beatmap_activity/,/start_to_close_timeout/{ /args=\[beatmap_path, episode_id, not dry_run\]/s/episode_id/None/; }'

# 99. M-R4E GET episode looks up the id the workflow was started with
test_mutation 99 "M-R4E GET episode looks up the id the workflow was started with" \
    "api/main.py" \
    "tests/test_round4_shot_data.py::test_get_episode_looks_up_the_started_workflow_id" \
    sed -i 's/^    workflow_id = episode_workflow_id(episode_id)$/    workflow_id = f"{episode_id}-"  # MUTATED/'

# 100. M-R4F GET episode accepts the ep04-episode id style
test_mutation 100 "M-R4F GET episode accepts the ep04-episode id style" \
    "api/main.py" \
    "tests/test_round4_shot_data.py::test_get_episode_accepts_episode_suffix_style_id" \
    sed -i 's/^    return episode_id\[: -len("-episode")\] if episode_id.endswith("-episode") else episode_id$/    return episode_id  # MUTATED/'

# 101. M-R4G GET episode unknown workflow is 404
test_mutation 101 "M-R4G GET episode unknown workflow is 404" \
    "api/main.py" \
    "tests/test_round4_shot_data.py::test_get_episode_unknown_workflow_is_404_not_500" \
    sed -i '/^async def get_episode_state(/,/^get_episode_state\.allow_members = True$/ s/^        if not (isinstance(e, RPCError) and e.status == RPCStatusCode.NOT_FOUND):$/        if True:  # MUTATED/'

# 102. M-R4H upload-shots validates shots.json
test_mutation 102 "M-R4H upload-shots validates shots.json" \
    "api/main.py" \
    "tests/test_round4_shot_data.py::test_upload_shots_route_validates_and_stores" \
    sed -i 's/^        plans = parse_shots(json.loads(shots_bytes), episode_profile(episode_id))$/        plans = {"x": 1}  # MUTATED/'

# 103. M-R4I Lint kit loads the lint section of a full prompt_kit.json
test_mutation 103 "M-R4I Lint kit loads the lint section of a full prompt_kit.json" \
    "hfvg/prompt_lint.py" \
    "tests/test_round4_shot_data.py::test_lint_kit_loads_lint_section_of_full_prompt_kit" \
    sed -i 's/^    section = data.get("lint") if (not override or isinstance(data.get("lint"), dict)) else data$/    section = data  # MUTATED/'

# 104. M-R4J Lint requires antler/duck clauses on shot_meta flags
test_mutation 104 "M-R4J Lint requires antler/duck clauses on shot_meta flags" \
    "hfvg/compat/legacy_show.py" \
    "tests/test_round4_shot_data.py::test_lint_flags_require_antler_and_duck_clauses_without_character_codes" \
    sed -i 's/^    when = {"all": \[{"flag": flag}, {"not": {"characters_any": list(codes)}}\]} if codes else {"flag": flag}$/    when = {"not": {"always": True}}  # MUTATED/'

# 105. M-R5a Still provider cap follows its model (not a global 3)
test_mutation 105 "M-R5a Still provider cap follows its model" \
    "hfvg/providers/higgsfield_still.py" \
    "tests/test_model_ref_caps.py::test_qwen_still_provider_refuses_four_refs_but_grok_accepts_them" \
    sed -i 's/^            max_refs = max_refs_for(self.model_path)$/            max_refs = 3  # MUTATED/'

# 106. M-R5b Still activity cap follows MODEL_PATH_STILL
test_mutation 106 "M-R5b Still activity cap follows the still model" \
    "hfvg/preflight.py" \
    "tests/test_model_ref_caps.py::test_live_still_activity_cap_follows_the_still_model" \
    sed -i 's/^    cap = max_refs_for(model)$/    cap = 3  # MUTATED/'

# 107. M-R5c Per-model table lookup is used
test_mutation 107 "M-R5c Per-model table lookup is used" \
    "hfvg/config.py" \
    "tests/test_model_ref_caps.py::test_default_caps_match_documented_limits" \
    sed -i 's/^    caps = registry.resolve(model_path)  # raises UnknownModelError$/    caps = registry.resolve(still_model_path())  # MUTATED/'

# 108. M-R5d MODEL_MAX_REFS_JSON override is honoured
test_mutation 108 "M-R5d MODEL_MAX_REFS_JSON override is honoured" \
    "hfvg/config.py" \
    "tests/test_model_ref_caps.py::test_env_json_overrides_one_model_only" \
    sed -i 's/^    override_json = os.getenv("MODEL_MAX_REFS_JSON")$/    override_json = None  # MUTATED/'

# 109. M-R5e Negative per-model cap is rejected
test_mutation 109 "M-R5e Negative per-model cap is rejected" \
    "hfvg/config.py" \
    "tests/test_model_ref_caps.py::test_env_json_negative_cap_is_rejected" \
    sed -i 's/^            if override_value < 0:$/            if False:  # MUTATED/'

# 110. M-R5f Unknown models are refused (no fallback cap)
test_mutation 110 "M-R5f Unknown models are refused (no fallback cap)" \
    "hfvg/config.py" \
    "tests/test_model_ref_caps.py::test_unknown_model_raises_with_no_fallback" \
    sed -i 's/^    caps = registry.resolve(model_path)  # raises UnknownModelError$/    caps = registry.models.get(model_path) or registry.resolve(still_model_path())  # MUTATED/'

# ─────────────────────────────────────────────────────────────────────────────
# BUG FIX MUTATIONS: Harness canary bugs (PR #10)
# ─────────────────────────────────────────────────────────────────────────────

# 111. BUG 2: poll_job_status resolves harness→provider ID
test_mutation 111 "BUG 2: poll uses provider ID not harness ID" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_harness_canary_bugs.py::test_workflow_polls_with_provider_id_not_harness_id" \
    sed -i 's/job_status = await provider.get_job_status(provider_job_id)/job_status = await provider.get_job_status(job_id)  # MUTATED - use harness ID/'

# ─────────────────────────────────────────────────────────────────────────────
# UPLOAD CACHE MUTATIONS: PR #10 upload caching
# ─────────────────────────────────────────────────────────────────────────────

# 112. Upload cache: drop content_type from upload POST
test_mutation 112 "Upload POST includes content_type" \
    "hfvg/providers/higgsfield_still.py" \
    "tests/test_upload_cache.py::test_upload_cache_reuses_url_across_submits" \
    sed -i 's/json={"content_type": content_type}/json={}  # MUTATED - no content_type/'

# 113. Upload cache: drop upload_headers from PUT
test_mutation 113 "Upload PUT includes upload_headers" \
    "hfvg/providers/higgsfield_still.py" \
    "tests/test_upload_cache.py::test_upload_cache_reuses_url_across_submits" \
    sed -i 's/headers=upload_headers$/headers={}  # MUTATED - no upload_headers/'

# 114. Clip submit persists provider_job mapping
test_mutation 114 "Clip submit persists provider_job mapping" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_harness_canary_bugs.py::test_clip_submit_persists_provider_job_mapping" \
    sed -i '/await credit_ledger.persist_provider_job(job_id, provider_job_id, provider.model_path)/s/.*/            pass  # MUTATED - skip persist_provider_job/'

# 115. Upload cache: cache is consulted before upload
test_mutation 115 "Upload checks cache before uploading" \
    "hfvg/providers/higgsfield_still.py" \
    "tests/test_upload_cache.py::test_upload_cache_reuses_url_across_submits" \
    sed -i 's/cached_url = await cache.get_cached_url(str(upload_path), version)/cached_url = None  # MUTATED - bypass cache/'

# 116. Smoke test gate: paid stages refuse without passing smoke test
test_mutation 116 "Smoke test gate enforced on paid stages" \
    "hfvg/studio_db.py" \
    "tests/test_smoke_gate.py::test_smoke_gate_refuses_without_passing_test" \
    sed -i '/if not passed:/,/^[[:space:]]*$/ { /if not passed:/s/.*/    pass  # MUTATED - disable gate/; t; d }'

# ─────────────────────────────────────────────────────────────────────────────
# NEW MUTATIONS: Single-shot retry and G1 plan (Feature set)
# ─────────────────────────────────────────────────────────────────────────────

# 117. M-retry1: Retry limit enforced
test_mutation 117 "Retry respects max_retries limit" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_retry_shot.py::test_retry_shot_respects_max_retries" \
    sed -i 's/if attempt_count > max_retries:/if False:  # MUTATED - allow unlimited retries/'

# 118. M-retry2: Different idempotency key per attempt
test_mutation 118 "Retry uses different workflow ID (includes attempt)" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_retry_shot.py::test_retry_shot_uses_different_idempotency_key" \
    sed -i 's/retry_num = self.state.shot_attempts\[shot_id\] - 1/retry_num = 0  # MUTATED - always retry0/'

# 121. M-retry-version: Retry increments version for unique job_id
test_mutation 121 "Retry increments version for unique job_id" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_retry_shot.py::test_retry_shot_increments_version_for_unique_job_id" \
    sed -i '/# Pass attempt number and version into shot_plan/,/shot_plan\["version"\] = actual_attempts/{s/shot_plan\["version"\] = actual_attempts/shot_plan["version"] = 1  # MUTATED - always v1/}'

# 119. M-anchor: Anchor still is injected as ref
test_mutation 119 "Anchor still is injected into refs" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_anchor_still.py::test_anchor_still_injected_into_refs" \
    sed -i 's/^        anchor=anchor_path if anchor else None,$/        anchor=None,  # MUTATED/'

# 120. M-anchor-cap: Anchor + refs enforces ref cap
test_mutation 120 "Anchor + refs respects model ref cap" \
    "hfvg/preflight.py" \
    "tests/test_anchor_still.py::test_anchor_still_enforces_ref_cap" \
    sed -i 's/assembled, _ = assemble_still_refs(lead=lead, anchor=route.get("anchor_ref"),/assembled, _ = assemble_still_refs(lead=lead, anchor=None,  # MUTATED/'

# 122: End-frame anchor: strip '_end' suffix to find anchor
test_mutation 122 "End-frame anchor: strip _end suffix" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_harness_pr10_mutations.py::test_end_frame_anchor_strips_suffix" \
    sed -i 's/base_shot_id = shot_id.replace("_end", "") if shot_id.endswith("_end") else shot_id/base_shot_id = shot_id  # MUTATED - do not strip _end suffix/'

# 123: Ref cap on end frames includes the anchor
test_mutation 123 "Ref cap on end frames includes anchor" \
    "hfvg/still_refs.py" \
    "tests/test_harness_pr10_mutations.py::test_end_frame_anchor_enforces_ref_cap" \
    sed -i 's/^    refs = (\[lead\] if lead else \[\]) + (\[anchor\] if anchor else \[\]) + planned$/    refs = ([lead] if lead else []) + planned  # MUTATED/'

# 124: Retry refused after G2 is approved
test_mutation 124 "Retry refused after G2 is approved" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_harness_pr10_mutations.py::test_retry_refused_after_g2_approved" \
    sed -i 's/if "G2_SCENE_STILLS" in self.passed_gates:/if False:  # MUTATED - allow retry after G2/'

# 125: Retry refused while one is already pending
test_mutation 125 "Retry refused while one is already pending" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_harness_pr10_mutations.py::test_retry_refused_while_pending" \
    sed -i 's/if shot_id in self.state.pending_retries:/if False:  # MUTATED - allow duplicate retry/'

# 126: G1 approval refused in live mode when estimates unavailable
test_mutation 126 "G1 approval refused without estimates" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_harness_pr10_mutations.py::test_g1_approval_refused_without_estimates" \
    sed -i 's/if not dry_run and not estimates_available and not override_unavailable_estimates:/if False:  # MUTATED - allow G1 without estimates/'

# 127: Clip loop uses shot_results (latest handle), not stale original
test_mutation 127 "Clip loop uses shot_results (latest handle)" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_harness_pr10_mutations.py::test_clip_loop_uses_latest_retry_handle" \
    sed -i '/# Use shot_results to get latest handle/,/handle = self\.shot_results\.get/{s/handle = self\.shot_results\.get(shot\["shot_id"\])/handle = self.shot_workflow_handles.get(shot["shot_id"])  # MUTATED - use stale handle dict/}'

# 128: shot_plan version = shot_attempts (already incremented)
test_mutation 128 "shot_plan version = shot_attempts" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_harness_pr10_mutations.py::test_attempt_override_gives_retry_suffix" \
    sed -i '/# Total attempt number for job_id\/version/,/shot_plan\["version"\] = total_attempt/{s/shot_plan\["version"\] = total_attempt/shot_plan["version"] = 1  # MUTATED/}'

# 129: 3f - .jpeg glob when resolving G2-approved anchor still  
test_mutation 129 "3f: .jpeg glob when resolving G2-approved anchor still" \
    "api/main.py" \
    "tests/test_harness_pr10_items_remaining.py::test_g2_approved_jpeg_anchor_glob" \
    sed -i 's/glob("still_v\*\.jpeg")/glob("still_v*.XXX-MUTATED-not-jpeg")/'

# 130: 3g - verify_episode_files_activity honours EPISODES_DIR
test_mutation 130 "3g: verify_episode_files_activity honours EPISODES_DIR" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_harness_pr10_items_remaining.py::test_verify_episode_files_honors_episodes_dir" \
    sed -i 's|shots_json_path = episode_dir(episode_id) / "shots.json"|shots_json_path = Path(episode_id) / "shots.json"  # MUTATED|'

# 131: 3h - CLI retry-shot uses execute_update
test_mutation 131 "3h: CLI retry-shot uses execute_update" \
    "hfvg/cli.py" \
    "tests/test_harness_pr10_items_remaining.py::test_cli_retry_shot_execute_update_and_exit_code" \
    sed -i 's/result = await handle\.execute_update("retry_shot", shot_id)/result = await handle.signal("retry_shot", shot_id)  # MUTATED/'

# ─────────────────────────────────────────────────────────────────────────────
# Bug Fixes: Episode workflow robustness
# ─────────────────────────────────────────────────────────────────────────────

# 132: Bug Fix 1 - G2 approval fails when signaling finished child
test_mutation 132 "G2 approval handles finished child gracefully" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_harness_pr10_mutations.py::test_g2_approval_with_finished_child_succeeds" \
    sed -i 's/if e\.type != "ExternalWorkflowExecutionNotFound":/if True:  # MUTATED - no NotFound tolerance, re-raise everything/'

# 134: Bug Fix 1 addendum - Other errors must not be swallowed
test_mutation 134 "G2 signal error checking is specific (NOT_FOUND only)" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_harness_pr10_mutations.py::test_g2_approval_does_not_swallow_other_errors" \
    sed -i 's/if e\.type != "ExternalWorkflowExecutionNotFound":/if False:  # MUTATED - catch all, swallows other errors/'

# 133: Bug Fix 2 - Pending retry causes 30s timeout before clips
test_mutation 133 "Pending retry signaled before wait (no 30s timeout)" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_harness_pr10_mutations.py::test_pending_retry_does_not_block_clips" \
    sed -i '/# Signal all shot workflows/,+12{/await handle\.signal("stills_approved")/s/await handle\.signal("stills_approved")/pass  # MUTATED - skip signal/}'

# ─────────────────────────────────────────────────────────────────────────────
# Safety Design: G2 approval must refuse while retry is pending
# ─────────────────────────────────────────────────────────────────────────────

# 135: Safety - G2 refused while retry pending
test_mutation 135 "G2 approval refused while retry is pending" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_harness_pr10_mutations.py::test_g2_refused_while_retry_pending" \
    sed -i 's/^\( *\)@approve_g2_scene_stills\.validator/\1# @approve_g2_scene_stills.validator  # MUTATED - no validator/'

# 136: Safety - G2 accepted after retry completes
test_mutation 136 "G2 approval accepted after retry completes" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_harness_pr10_mutations.py::test_g2_accepted_after_retry_completes" \
    sed -i 's/self\.state\.pending_retries\.pop(shot_id, None)/pass  # MUTATED - pending_retries never cleared/'

# 137: Safety - No 30s stall after G2 (validator ensures pending_retries empty)
# 137: SKIP - No longer relevant with new design (pending_retries cleared by retry_still_ready)
# The 30s wait was removed, but adding it back has no effect because pending_retries is
# always empty at this point (cleared when retry still lands, not when shot finishes).
# test_mutation 137 "No 30s pending-retry wait after G2" \
#     "hfvg/workflows/episode_v2.py" \
#     "tests/test_harness_pr10_mutations.py::test_pending_retry_does_not_block_clips" \
#     sed -i '/comment-does-not-exist/'

# 138: G2 API route must use execute_update (a signal to an update handler is dropped)
test_mutation 138 "API G2 approval uses execute_update, not signal" \
    "api/main.py" \
    "tests/test_g2_api_route_update.py::test_api_g2_accepted_reaches_workflow_when_no_retry_pending" \
    sed -i 's/await handle\.execute_update(signal_name)$/await handle.signal(signal_name)  # MUTATED - signal dropped by update handler/'

# 139: API approve route must not turn its 409 into a 500
test_mutation 139 "API G2 refusal returns 409 (HTTPException re-raised)" \
    "api/main.py" \
    "tests/test_g2_api_route_update.py::test_api_g2_refused_with_409_while_retry_pending" \
    sed -i 's/raise  # keep 404\/409 - do not turn them into 500/raise HTTPException(status_code=500, detail="MUTATED")  # keep 404\/409/'

# 140: retry_still_ready signal must clear pending_retries
test_mutation 140 "retry_still_ready signal clears pending_retries" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_harness_pr10_mutations.py::test_pending_retry_does_not_block_clips" \
    sed -i '/clearing pending_retries.*$/{ n; s/^/# MUTATED - disabled: /; }'

# 141: REAL ShotWorkflow must send retry_still_ready before waiting for stills_approved (else G2 deadlock)
test_mutation 141 "Real ShotWorkflow sends retry_still_ready after retry stills land" \
    "hfvg/workflows/shot.py" \
    "tests/test_real_shot_retry_still_ready.py::test_real_shot_workflow_retry_unblocks_g2_after_both_stills_land" \
    sed -i 's/^\( *\)await self\._notify_parent_retry_still_ready(shot_plan)$/\1pass  # MUTATED - retry_still_ready never sent/'

# 142: G1 clip estimate must send valid string image_url (not None)
test_mutation 142 "G1 estimate sends string image_url to clip provider" \
    "hfvg/activities/g1_plan.py" \
    "tests/test_g1_estimate_image_url.py::test_g1_estimate_sends_string_image_url_for_kling" \
    sed -i 's/placeholder_url = cfg\.get_placeholder_image_url()/placeholder_url = None  # MUTATED/'

# 143: G1 estimate must pass last_image_url for end-frame shots
test_mutation 143 "G1 estimate sends last_image_url for end-frame shots" \
    "hfvg/activities/g1_plan.py" \
    "tests/test_g1_estimate_image_url.py::test_g1_estimate_sends_last_image_url_for_end_frame_shots" \
    sed -i 's/last_image_url = placeholder_url if end_frame else None/last_image_url = None  # MUTATED - never send last_image_url/'

# 144: G1 estimate must send duration as int
test_mutation 144 "G1 estimate sends duration as int not float" \
    "hfvg/activities/g1_plan.py" \
    "tests/test_g1_estimate_image_url.py::test_g1_estimate_sends_duration_as_int_not_float" \
    sed -i 's/duration=int(duration)/duration=duration/'

# 145: Reference images must be normalized before upload
test_mutation 145 "Reference images are normalized before upload" \
    "hfvg/providers/higgsfield_still.py" \
    "tests/test_pr10_216_fixes.py::test_still_upload_reference_puts_normalized_jpeg_not_original" \
    sed -i 's/normalized_path, original_sha = normalize_reference_image(Path(image_path))/normalized_path, original_sha = Path(image_path), ""/'

# 146: End prompt must be used for _end stills when provided
test_mutation 146 "End still uses end_prompt when provided" \
    "hfvg/workflows/shot.py" \
    "tests/test_pr10_216_fixes.py::test_real_shot_end_still_uses_end_prompt" \
    sed -i 's/end_prompt = self.end_prompt_override or shot_plan.get("end_prompt") or shot_plan\["prompt"\]/end_prompt = self.end_prompt_override or shot_plan["prompt"]  # MUTATED/'

# 147: Normalized images must be cached by original SHA256 + size limits
test_mutation 147 "Normalized images cached by original SHA" \
    "hfvg/image_normalize.py" \
    "tests/test_image_normalize.py::test_normalize_cache_by_sha" \
    sed -i 's/cache_key = f"{source_sha}_{REF_MAX_LONG_SIDE}_{REF_MAX_BYTES}"/cache_key = f"{__import__('\''os'\'').urandom(8).hex()}"  # MUTATED/'

# 148: Provider job ID must be included in failure error messages
test_mutation 148 "Job failures include provider job ID" \
    "hfvg/workflows/shot.py" \
    "tests/test_pr10_216_fixes.py::test_failed_job_reason_has_job_id_and_raw_error" \
    sed -i 's/raise RuntimeError(f"Job {job_id} {status}: {error_details}")/raise RuntimeError(f"Job {status}: {error_details}")/'

# 149: Reference normalization must not be skippable via env (SKIP_IMAGE_NORMALIZE must not exist in product)
test_mutation 149 "Normalization cannot be skipped by SKIP_IMAGE_NORMALIZE" \
    "hfvg/image_normalize.py" \
    "tests/test_pr10_216_fixes.py::test_normalization_cannot_be_skipped_by_env" \
    sed -i 's/^    source_sha = compute_file_sha256(source_path)$/&\n    if os.getenv("SKIP_IMAGE_NORMALIZE", "").lower() == "true":  # MUTATED\n        return (source_path, source_sha)/'

# 150: Live (escalated) review must generate the _end still BEFORE waiting for stills_approved/G2
test_mutation 150 "Escalated review generates _end still before the G2 wait" \
    "hfvg/workflows/shot.py" \
    "tests/test_pr10_216_fixes.py::test_escalated_review_generates_end_still_before_waiting" \
    sed -i 's/if params.get("end_frame") and workflow.patched("end-still-before-human-review"):/if False:  # MUTATED/'

# 151: _end still must lead with the shot's start still
test_mutation 151 "_end still uses the start still as first ref" \
    "hfvg/workflows/shot.py" \
    "tests/test_pr10_216_fixes.py::test_escalated_review_generates_end_still_before_waiting" \
    sed -i 's/self.still_url,  # lead_ref: the approved\/landed start still goes first/None,  # MUTATED lead_ref dropped/'

# 152: generate_end_still backfill for runs parked at review without an _end still
test_mutation 152 "generate_end_still backfills a parked run" \
    "hfvg/workflows/shot.py" \
    "tests/test_pr10_216_fixes.py::test_backfill_signal_generates_end_still_for_parked_legacy_run" \
    sed -i 's/while not self._released() and self._end_still_backfill_due(params):/while False:  # MUTATED/'

# 153: escalated retry must not signal retry_still_ready before its _end still lands
test_mutation 153 "Escalated retry signals ready only after _end lands" \
    "hfvg/workflows/shot.py" \
    "tests/test_pr10_216_fixes.py::test_escalated_retry_signals_ready_only_after_end_still_lands" \
    sed -i 's/^\( *\)# Both review paths produce the _end still BEFORE the human-review\/G2 wait (and$/\1await self._notify_parent_retry_still_ready(shot_plan)  # MUTATED - early\n&/'

# 154: _end lead ref (start still) is downloaded + normalized + re-uploaded, never the provider output link
test_mutation 154 "_end lead ref re-uploaded, not provider link" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_pr10_216_fixes.py::test_end_still_lead_ref_is_downloaded_normalized_and_reuploaded" \
    sed -i 's/lead_local, lead_sha = await _localize_lead_ref(lead_ref, episode_id, shot_id) if lead_ref else (None, None)/lead_local, lead_sha = (lead_ref, "0" * 64) if lead_ref else (None, None)  # MUTATED (provider link passed through)/'

# 155: a failed/non-image start-still download refuses before any estimate/reserve/submit
test_mutation 155 "Lead ref download failure refuses before spend" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_pr10_216_fixes.py::test_end_still_lead_ref_download_failure_refuses_before_spend" \
    sed -i 's/if response.status_code != 200 or not content_type.startswith("image\/") or not data:/if False:  # MUTATED/'

# 156: concurrent normalization of one ref must not share a temp file (unique temp per call)
test_mutation 156 "Concurrent normalization of a shared ref does not collide" \
    "hfvg/image_normalize.py" \
    "tests/test_image_normalize_enhancements.py::test_concurrent_normalize_same_source_does_not_collide" \
    sed -i 's/temp_path = normalized_path.with_name(f"{cache_key}.{os.getpid()}-{uuid.uuid4().hex}.tmp")/temp_path = normalized_path.with_suffix(".tmp")  # MUTATED/'

# 157: EXIF orientation must be applied before normalizing
test_mutation 157 "EXIF orientation applied during normalization" \
    "hfvg/image_normalize.py" \
    "tests/test_image_normalize_enhancements.py::test_exif_orientation_applied" \
    sed -i 's/^        img = ImageOps.exif_transpose(img)$/        pass  # MUTATED/'

# 158: high-detail images fall back to an unoptimized save instead of crashing (Pillow optimize buffer)
test_mutation 158 "High-detail image saves without crashing" \
    "hfvg/image_normalize.py" \
    "tests/test_pr10_216_fixes.py::test_normalize_high_detail_image_does_not_crash" \
    sed -i 's/^                img.save(temp_path, "JPEG", quality=quality, optimize=False, subsampling=0)$/                raise  # MUTATED/'

# 159: normalized cache key includes the size limits (changing limits invalidates the cache)
test_mutation 159 "Normalize cache key includes size limits" \
    "hfvg/image_normalize.py" \
    "tests/test_image_normalize_enhancements.py::test_cache_key_includes_size_limits" \
    sed -i 's/cache_key = f"{source_sha}_{REF_MAX_LONG_SIDE}_{REF_MAX_BYTES}"/cache_key = f"{source_sha}"  # MUTATED/'

# 160: an embedded ICC profile is converted to sRGB pixel values (not silently skipped)
test_mutation 160 "ICC profile converted to sRGB" \
    "hfvg/image_normalize.py" \
    "tests/test_image_normalize_enhancements.py::test_icc_profile_converted_to_srgb" \
    sed -i 's/input_profile = ImageCms.ImageCmsProfile(_io.BytesIO(icc_bytes))/input_profile = ImageCms.ImageCmsProfile(icc_bytes)  # MUTATED (raw bytes: TypeError, swallowed)/'

# 161: RGBA refs (Studio PNGs) get their ICC profile converted too
test_mutation 161 "ICC conversion covers RGBA refs" \
    "hfvg/image_normalize.py" \
    "tests/test_image_normalize_enhancements.py::test_icc_profile_converted_for_rgba_png" \
    sed -i 's/img.mode in ("RGB", "RGBA", "CMYK"):/img.mode in ("RGB", "CMYK"):  # MUTATED/'

test_mutation 162 "Grok Image 2.0 effective ref cap is 5 (6 refused)" \
    "hfvg/data/model_caps.json" \
    "tests/test_round4_shot_data.py::test_still_provider_refuses_instead_of_truncating_refs" \
    sed -i '0,/"value": 5,/s//"value": 8,/'

test_mutation 163 "lead over cap drops the anchor first" \
    "hfvg/still_refs.py" \
    "tests/test_ref_cap_lead_anchor.py::test_end_still_drops_anchor_first_when_lead_pushes_over_cap" \
    sed -i 's/^    if lead and anchor and len(refs) > cap:$/    if False and lead and anchor and len(refs) > cap:  # MUTATED/'

test_mutation 164 "anchor drop removes the anchor, not the lead" \
    "hfvg/still_refs.py" \
    "tests/test_ref_cap_lead_anchor.py::test_end_still_drops_anchor_first_when_lead_pushes_over_cap" \
    sed -i 's/^        refs = \[lead\] + planned$/        refs = [anchor] + planned  # MUTATED/'

test_mutation 165 "anchor drop never drops a planned ref" \
    "hfvg/still_refs.py" \
    "tests/test_ref_cap_lead_anchor.py::test_end_still_drops_anchor_first_when_lead_pushes_over_cap" \
    sed -i 's/^        refs = \[lead\] + planned$/        refs = [lead, anchor] + planned[:-1]  # MUTATED/'

test_mutation 166 "anchor never dropped without a lead" \
    "hfvg/still_refs.py" \
    "tests/test_ref_cap_lead_anchor.py::test_start_still_never_drops_anchor_without_a_lead" \
    sed -i -e 's/^    if lead and anchor and len(refs) > cap:$/    if anchor and len(refs) > cap:  # MUTATED/' -e 's/^        refs = \[lead\] + planned$/        refs = ([lead] if lead else []) + planned  # MUTATED/'

test_mutation 167 "still over cap after anchor drop is refused" \
    "hfvg/preflight.py" \
    "tests/test_ref_cap_lead_anchor.py::test_end_still_still_over_cap_after_anchor_drop_is_refused_before_spend" \
    sed -i 's/^    if len(assembled) > cap:$/    if len(assembled) > cap + 1:  # MUTATED/'

test_mutation 168 "_end job id carries -lead<sha8>" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_ref_cap_lead_anchor.py::test_end_still_without_anchor_keeps_lead_first" \
    sed -i 's/lead_suffix = f"-lead{lead_sha8}" if lead_sha8 else ""/lead_suffix = ""  # MUTATED/'

test_mutation 169 "dropped anchor removes the -anchor suffix" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_ref_cap_lead_anchor.py::test_end_still_drops_anchor_first_when_lead_pushes_over_cap" \
    sed -i '/anchor_suffix = /s/ if anchor_used else ""/ if anchor else ""  # MUTATED/'

test_mutation 170 "lead within cap keeps the anchor second" \
    "hfvg/still_refs.py" \
    "tests/test_ref_cap_lead_anchor.py::test_end_still_keeps_anchor_after_lead_when_within_cap" \
    sed -i 's/^    if lead and anchor and len(refs) > cap:$/    if lead and anchor:  # MUTATED/'

test_mutation 171 "per-model cap override via MODEL_MAX_REFS_JSON" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_ref_cap_lead_anchor.py::test_cap_is_configurable_per_model_and_keeps_anchor_when_raised" \
    sed -i 's/    still_cap = max_refs_for(still_model_path())/    still_cap = 5  # MUTATED/'

test_mutation 172 "end backfill reuses the landed start (no start resubmit)" \
    "hfvg/workflows/shot.py" \
    "tests/test_end_still_backfill.py::test_retry_end_still_submits_only_the_end_still_with_the_landed_start_as_lead" \
    sed -i 's/                reuse = shot_plan.get("reuse_start_still")/                reuse = None  # MUTATED/'

test_mutation 173 "end backfill keeps the parked attempt (r3 ids)" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_end_still_backfill.py::test_retry_end_still_submits_only_the_end_still_with_the_landed_start_as_lead" \
    sed -i 's/        shot_plan\["version"\] = attempt$/        shot_plan["version"] = attempt + 1  # MUTATED/'

test_mutation 174 "end backfill leads with the landed start still" \
    "hfvg/workflows/shot.py" \
    "tests/test_end_still_backfill.py::test_retry_end_still_submits_only_the_end_still_with_the_landed_start_as_lead" \
    sed -i 's/poll_result = {"url": reuse\["url"\], "cost": 0}/poll_result = {"url": "fake:\/\/wrong-start", "cost": 0}  # MUTATED/'

test_mutation 175 "end backfill applies the supplied end_prompt" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_end_still_backfill.py::test_retry_end_still_submits_only_the_end_still_with_the_landed_start_as_lead" \
    sed -i 's/            shot_plan\["end_prompt"\] = end_prompt/            pass  # MUTATED/'

test_mutation 176 "end backfill refused when the start failed" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_end_still_backfill.py::test_retry_end_still_refused_when_start_failed" \
    sed -i 's/        if not str(failed.get("reason", "")).startswith("End still failed"):/        if False:  # MUTATED/'

test_mutation 177 "end backfill clears pending on resolve refusal" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_end_still_backfill.py::test_retry_end_still_resolve_refusal_spends_nothing_and_keeps_shot_failed" \
    sed -i '/start = await workflow.execute_activity(/,/raise ApplicationError(f"Cannot backfill/s/self.state.pending_retries.pop(shot_id, None)/pass  # MUTATED/'

test_mutation 178 "resolve refuses after an _end with lead was submitted" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_end_still_backfill.py::test_resolve_refuses_when_an_end_with_lead_was_already_submitted" \
    sed -i 's/    if prior_end:/    if False and prior_end:  # MUTATED/'

test_mutation 179 "resolve picks exactly this attempt's start" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_end_still_backfill.py::test_resolve_landed_start_still_finds_exactly_this_attempts_start" \
    sed -i 's/    suffix = f"-r{attempt - 1}" if attempt > 1 else f"-v{version}"/    suffix = f"-r{attempt - 2}" if attempt > 1 else f"-v{version}"  # MUTATED/'

test_mutation 180 "resolve requires a committed start" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_end_still_backfill.py::test_resolve_refuses_when_start_not_committed_or_not_completed" \
    sed -i 's/    committed = \[r\[0\] for r in rows if r\[1\] == "committed"\]/    committed = [r[0] for r in rows]  # MUTATED/'

test_mutation 181 "worker registers resolve_landed_start_still" \
    "hfvg/worker.py" \
    "tests/test_end_still_backfill.py::test_worker_registers_resolve_landed_start_still" \
    sed -i 's/^    activities.resolve_landed_start_still,/    # MUTATED activities.resolve_landed_start_still,/'

# RAW PROVIDER EVIDENCE MUTATIONS: full failure body + headers (X-Correlation-ID)

test_mutation 182 "terminal failure logs raw body+headers" \
    "hfvg/providers/higgsfield_still.py" \
    "tests/test_provider_raw_failure_logging.py::test_failed_status_keeps_raw_body_and_headers" \
    sed -i 's/^        if status_str in ("failed", "nsfw", "blocked", "canceled"):/        if False:  # MUTATED/'

test_mutation 183 "ProviderJob keeps raw status body" \
    "hfvg/providers/higgsfield_still.py" \
    "tests/test_provider_raw_failure_logging.py::test_failed_status_keeps_raw_body_and_headers" \
    sed -i 's/^            raw=data,/            raw=None,  # MUTATED/'

test_mutation 184 "cookies stripped from kept headers" \
    "hfvg/providers/higgsfield_still.py" \
    "tests/test_provider_raw_failure_logging.py::test_failed_status_keeps_raw_body_and_headers" \
    sed -i 's/ if k.lower() not in _HIDDEN_HEADERS}/}  # MUTATED/'

test_mutation 185 "submit summary counts image_urls" \
    "hfvg/providers/higgsfield_still.py" \
    "tests/test_provider_raw_failure_logging.py::test_submit_rejection_carries_body_headers_and_request_summary" \
    sed -i 's/"n_image_urls": len(payload.get("image_urls") or \[\]),/"n_image_urls": 0,  # MUTATED/'

test_mutation 186 "submit success logs correlation id" \
    "hfvg/providers/higgsfield_still.py" \
    "tests/test_provider_raw_failure_logging.py::test_submit_success_logs_correlation_id_and_summary" \
    sed -i 's/data.get("request_id"), hdrs.get("x-correlation-id"), json.dumps(summary),/data.get("request_id"), None, json.dumps(summary),  # MUTATED/'

test_mutation 187 "status HTTP error keeps body" \
    "hfvg/providers/higgsfield_still.py" \
    "tests/test_provider_raw_failure_logging.py::test_status_http_error_carries_body_and_correlation_id" \
    sed -i '/Higgsfield status {request_id} -> HTTP {response.status_code}/{n;s/: {body}",/: <dropped>",  # MUTATED/}'

test_mutation 188 "poll failure error carries correlation id" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_provider_raw_failure_logging.py::test_poll_activity_failure_returns_and_logs_raw_evidence" \
    sed -i 's/^                error = f"{error} (x-correlation-id {cid})"/                pass  # MUTATED/'

test_mutation 189 "poll failure returns raw body" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_provider_raw_failure_logging.py::test_poll_activity_failure_returns_and_logs_raw_evidence" \
    sed -i 's/^                "provider_raw": raw,/                "provider_raw": None,  # MUTATED/'

test_mutation 190 "poll failure logs raw body" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_provider_raw_failure_logging.py::test_poll_activity_failure_returns_and_logs_raw_evidence" \
    sed -i 's/^                f"| raw status body: {json.dumps(raw)} | response headers: {json.dumps(hdrs)}"/                f""  # MUTATED/'

# MODEL CAPABILITIES REGISTRY MUTATIONS

test_mutation 191 "resolve() falls back to the first model instead of raising" \
    "hfvg/model_caps.py" \
    "tests/test_model_caps_registry.py::test_unknown_model_refused" \
    sed -i 's/^        raise UnknownModelError($/        return list(self.models.values())[0]  # MUTATED\n&/'

test_mutation 192 "max_refs_for returns the Higgsfield value instead of the stricter value" \
    "hfvg/config.py" \
    "tests/test_model_ref_caps.py::test_default_caps_match_documented_limits" \
    sed -i 's/registry_value = limit.value/registry_value = limit.higgsfield or limit.value  # MUTATED/'

test_mutation 193 "override <= -> >= (raise allowed, lower refused)" \
    "hfvg/config.py" \
    "tests/test_model_caps_registry.py::test_override_can_lower_not_raise" \
    sed -i 's/if override_value <= registry_value:/if override_value >= registry_value:  # MUTATED/'

test_mutation 194 "still ref count uses the planned refs instead of assemble_still_refs output" \
    "hfvg/preflight.py" \
    "tests/test_caps_preflight.py::test_end_still_counts_after_anchor_drop" \
    sed -i 's/    assembled, _ = assemble_still_refs(lead=lead, anchor=route.get("anchor_ref"),/    assembled, _ = (list(shot.get("ref_keys") or []), None) if True else assemble_still_refs(lead=lead, anchor=route.get("anchor_ref"),  # MUTATED/'

test_mutation 195 "> -> >= in the ref-cap comparison" \
    "hfvg/preflight.py" \
    "tests/test_caps_preflight.py::test_still_over_cap_refused_with_creator_message" \
    sed -i 's/    if len(assembled) > cap:/    if len(assembled) >= cap:  # MUTATED/'

test_mutation 196 "unknown prompt limit treated as 0 (refuse)" \
    "hfvg/preflight.py" \
    "tests/test_caps_preflight.py::test_prompt_limit_kling_refused_unknown_grok_allowed" \
    sed -i 's/^    limit = caps.limit("prompt_max_chars")$/&\n    limit = limit.model_copy(update={"value": 0, "basis": "higgsfield"}) if limit is not None and limit.unknown else limit  # MUTATED/'

test_mutation 197 "whole-seconds duration check removed" \
    "hfvg/preflight.py" \
    "tests/test_caps_preflight.py::test_duration_rules" \
    sed -i 's/fractional = dlim.value.get("integer") and float(duration) != int(duration)/fractional = False  # MUTATED/'

test_mutation 198 "Kling prompt limit read from upstream (3072) instead of Higgsfield (2500)" \
    "hfvg/preflight.py" \
    "tests/test_caps_preflight.py::test_prompt_limit_kling_refused_unknown_grok_allowed" \
    sed -i 's/^    limit = caps.limit("prompt_max_chars")$/&\n    limit = limit.model_copy(update={"value": limit.upstream}) if limit is not None and limit.upstream else limit  # MUTATED/'

test_mutation 199 "aspect check skipped" \
    "hfvg/preflight.py" \
    "tests/test_caps_preflight_extended.py::test_aspect_resolution_quality" \
    sed -i 's/"aspect_ratio", "aspect_ratios",/"aspect_ratio", "aspect_ratios_MUTATED",/'

test_mutation 200 "frame format check skipped" \
    "hfvg/preflight.py" \
    "tests/test_caps_preflight_extended.py::test_frames_rules" \
    sed -i 's/if flim and not flim.unknown and isinstance(flim.value, list) and fmt not in flim.value:/if False and flim:  # MUTATED/'

test_mutation 201 "mcp_only_not_on_api status allowed" \
    "hfvg/preflight.py" \
    "tests/test_caps_preflight_extended.py::test_model_status_rules" \
    sed -i 's/    if caps.status in REFUSE_STATUSES:/    if False and caps.status in REFUSE_STATUSES:  # MUTATED/'

test_mutation 202 "SFX min 0.5 -> 0.1" \
    "hfvg/data/model_caps.json" \
    "tests/test_caps_preflight_extended.py::test_audio_limits" \
    sed -i 's/"min": 0.5,/"min": 0.1,/'

test_mutation 203 "submit preflight ignores the actual anchor" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_anchor_still.py::test_anchor_still_enforces_ref_cap" \
    sed -i 's/{"still_model": still_model_path(), "anchor_ref": anchor_path if anchor else None,/{"still_model": still_model_path(), "anchor_ref": None,  # MUTATED/'

test_mutation 204 "PreflightError made retryable" \
    "hfvg/preflight.py" \
    "tests/test_caps_enforcement.py::test_still_preflight_runs_before_estimate_and_reserve" \
    sed -i 's/super().__init__(message, type="PreflightError", non_retryable=True)/super().__init__(message, type="PreflightError", non_retryable=False)  # MUTATED/'

test_mutation 205 "clip preflight removed from submit" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_caps_enforcement.py::test_clip_preflight_runs_before_estimate_and_reserve" \
    sed -i '/# Preflight: validate the clip against/,/activity.logger.warning(f"Preflight warning: {preflight.format_violation(w)}")/d'

test_mutation 206 "G1 approval ignores preflight errors" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_caps_enforcement.py::test_g1_refused_while_preflight_errors" \
    sed -i 's/^        if preflight_errors:$/        if False and preflight_errors:  # MUTATED/'

test_mutation 207 "format_violation drops the source/checked suffix" \
    "hfvg/preflight.py" \
    "tests/test_caps_preflight.py::test_still_over_cap_refused_with_creator_message" \
    sed -i 's/        msg += f" Limit source:/        pass  # MUTATED; msg += f" Limit source:/'

test_mutation 208 "freshness check compares with > 3650 days" \
    "hfvg/model_caps.py" \
    "tests/test_model_caps_registry.py::test_caps_freshness_warns" \
    sed -i 's/return age_days > self.recheck_interval_days/return age_days > 3650  # MUTATED/'

test_mutation 209 "drift check ignores a maxItems change" \
    "scripts/recheck_model_caps.py" \
    "tests/test_recheck_model_caps.py::test_recheck_detects_schema_drift" \
    sed -i 's/if registry_value != max_items:/if False:  # MUTATED/'

test_mutation 210 "coverage collector skips AUDIO_COSTS keys" \
    "tests/test_model_caps_registry.py" \
    "tests/test_model_caps_registry.py::test_every_configured_model_has_caps" \
    sed -i 's/ids |= set(AUDIO_COSTS) | /ids |= /'

test_mutation 211 "still preflight removed from submit" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_caps_enforcement.py::test_still_preflight_runs_before_estimate_and_reserve" \
    sed -i '/# Preflight: validate the still against/,/activity.logger.warning(f"Preflight warning: {preflight.format_violation(w)}")/d'

test_mutation 212 "still preflight drops the actual lead (end stills under-counted at submit)" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_caps_enforcement.py::test_end_still_over_cap_with_lead_refused_before_fetching_the_lead" \
    sed -i 's/         "lead_ref": lead_ref or None},/         "lead_ref": None},  # MUTATED/'

test_mutation 213 "G1 plan skips preflight" \
    "hfvg/activities/g1_plan.py" \
    "tests/test_caps_enforcement.py::test_g1_refused_while_preflight_errors" \
    sed -i 's/    report = preflight_plans(shots, anchors=await _anchors(episode_id, shots))/    report = {"shots": {}, "errors": [], "violations": []}  # MUTATED/'

test_mutation 214 "end_frame False counted as an end frame" \
    "hfvg/preflight.py" \
    "tests/test_caps_preflight_extended.py::test_plan_normalizer_reads_plans_and_shots_json" \
    sed -i 's/    return value not in (None, False, "", 0)/    return value is not None  # MUTATED/'

test_mutation 215 "quality checked as asked instead of as sent (high refused)" \
    "hfvg/preflight.py" \
    "tests/test_caps_preflight_extended.py::test_aspect_resolution_quality" \
    sed -i 's/    sent = provider_quality(asked)/    sent = asked  # MUTATED/'

test_mutation 216 "preflight endpoint ignores the uploaded shots.json" \
    "api/main.py" \
    "tests/test_caps_enforcement.py::test_preflight_endpoint_reports_per_shot_pass_fail" \
    sed -i 's/        shots = raw\["shots"\]/        shots = []  # MUTATED/'

test_mutation 217 "registry cache ignores a changed MODEL_CAPS_PATH" \
    "hfvg/model_caps.py" \
    "tests/test_model_caps_registry.py::test_caps_freshness_warns" \
    sed -i 's/    if _registry is None or _registry_path != _default_path():/    if _registry is None:  # MUTATED/'

test_mutation 218 "raising an override without the flag is silent" \
    "hfvg/config.py" \
    "tests/test_model_caps_registry.py::test_override_can_lower_not_raise" \
    sed -i 's/            warnings.warn(msg, UserWarning, stacklevel=2)/            pass  # MUTATED/'


# ─────────────────────────────────────────────────────────────────────────────
# ROUND 1 MUTATIONS: Gate correctness and spend safety (G-GATE-1, G-QC-1,
# G-MODEL-1, G-RETRY-1, G-BUD-1). These must run BEFORE the summary.
# ─────────────────────────────────────────────────────────────────────────────

# 219: G-GATE-1a: a rejected shot is sent still_rejected, never stills_approved
test_mutation 219 "Rejected shots are never released to clip generation" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_gate_correctness_round1.py::TestPerShotG2Decisions::test_rejected_shot_never_reaches_clip_generation" \
    sed -i 's/                    if self\.state\.shot_decisions\.get(shot\["shot_id"\]) != "rejected":/                    if True:  # MUTATED/'

# 220: G-GATE-1b: G2 approval in the studio DB skips rejected/failed/blocked shots
test_mutation 220 "G2 only approves shots that are still awaiting review" \
    "hfvg/studio_db.py" \
    "tests/test_gate_correctness_round1.py::TestPerShotG2Decisions::test_studio_db_only_approves_pending_shots" \
    sed -i "/AND status NOT IN ('rejected', 'failed', 'blocked', 'approved')/d"

# 221: G-QC-1a: expected clip dims come from the shot params, not a 16:9 default
test_mutation 221 "Clip QC derives expected dims from params (preflight refuses bad spec)" \
    "hfvg/workflows/shot.py" \
    "tests/test_gate_correctness_round1.py::TestClipQCDefaults::test_clip_qc_fails_loudly_without_resolution" \
    sed -i 's/            expected_dims = expected_clip_dims(clip_params)/            expected_dims = {"resolution": "1024x576", "aspect_ratio": "16:9"}  # MUTATED/'

# 222: G-MODEL-1a: gpt_image_2 raises a plain ValueError (dry-run included)
test_mutation 222 "Higgsfield refuses gpt_image_2 instead of fallback" \
    "hfvg/providers/higgsfield.py" \
    "tests/test_gate_correctness_round1.py::TestModelDefaults::test_higgsfield_provider_refuses_gpt_image_2" \
    sed -i '/if model == "gpt_image_2":/,/)/{ s/raise ValueError(/_mutated = str(  # MUTATED/; }'

# 223: G-GATE-1c: reject_shot validator refuses unknown shots
test_mutation 223 "reject_shot refuses shots not launched in the episode" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_gate_correctness_round1.py::TestPerShotG2Decisions::test_reject_refused_outside_g2_and_for_unknown_shot" \
    sed -i 's/            return "unknown shot (not launched in this episode)"/            pass  # MUTATED/'

# 224: G-QC-1b: live clip QC never falls back to 1024x576 / 16:9
test_mutation 224 "Live clip QC escalates when the rubric has no expected dims" \
    "hfvg/activities/qc.py" \
    "tests/test_gate_correctness_round1.py::TestClipQCDefaults::test_live_review_clip_without_dims_escalates" \
    sed -i -e 's/expected_resolution = rubric.get("resolution")$/expected_resolution = rubric.get("resolution", "1024x576")/' -e 's/expected_aspect = rubric.get("aspect_ratio")$/expected_aspect = rubric.get("aspect_ratio", "16:9")/'

# 225: G-BUD-1a: per-round 80% stop is enforced on the USD ledger
test_mutation 225 "Round cap refuses a paid retry past the round stop" \
    "hfvg/budget.py" \
    "tests/test_gate_correctness_round1.py::TestBudgetUnification::test_round_cap_refuses_before_submit" \
    sed -i 's/                if round_total + prior + delta > settings\.round_stop_usd_micros:/                if False:  # MUTATED/'

# 226: G-BUD-1b: max paid retries per shot per round
test_mutation 226 "At most N (default 1) paid retries per shot per round" \
    "hfvg/budget.py" \
    "tests/test_gate_correctness_round1.py::TestBudgetUnification::test_max_one_paid_retry_per_shot_per_round" \
    sed -i 's/                    if other_retries >= limit:/                    if False:  # MUTATED/'

# 227: G-BUD-1c: live clip retry is authorized (with its retry key) before the provider call
test_mutation 227 "Live clip retry hold carries its retry key before submit" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_gate_correctness_round1.py::TestBudgetUnification::test_live_clip_retry_refused_before_provider_call" \
    sed -i 's/            retry_key=retry_key, reason=f"paid retry/            retry_key=None, reason=f"paid retry/'

# 228: G-RETRY-1a: retry_clip is bounded per shot per round
test_mutation 228 "retry_clip refuses beyond the per-shot per-round limit" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_gate_correctness_round1.py::TestClipRetry::test_retry_clip_reuses_approved_still_and_is_bounded" \
    sed -i 's/        if self\.clip_retries\.get(shot_id, 0) >= limit:/        if False:  # MUTATED/'

# 229: G-RETRY-1b: retry_clip never animates a still rejected at G2
test_mutation 229 "retry_clip refuses shots rejected at G2" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_gate_correctness_round1.py::TestClipRetry::test_retry_clip_refused_for_rejected_shot" \
    sed -i 's/            return "still was rejected at G2; a rejected still is never animated"/            pass  # MUTATED/'

# 230: G-RETRY-1c: retry_clip budget pre-check prices the actual clip
test_mutation 230 "retry_clip pre-check refuses when the round cap is exhausted" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_gate_correctness_round1.py::TestClipRetry::test_retry_clip_refused_when_round_cap_exhausted" \
    sed -i '/^    amount = clip_estimate_usd_micros(model, None, duration,$/{N;s/.*\n.*/    amount = 1  # MUTATED/}'

# 231: G-RETRY-1d: final cut approval waits for pending clip retries
test_mutation 231 "Final cut approval is held while a clip retry is pending" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_gate_correctness_round1.py::TestClipRetry::test_final_cut_waits_for_pending_clip_retry_and_report_has_real_caps" \
    sed -i 's/^        if self\.pending_clip_retries:$/        if False:  # MUTATED/'

# 232: G-BUD-1d: run report caps come from the ledger, not a placeholder
test_mutation 232 "Run report uses real ledger caps (no placeholder)" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_gate_correctness_round1.py::TestClipRetry::test_final_cut_waits_for_pending_clip_retry_and_report_has_real_caps" \
    sed -i 's/                    None,  # credits_cap: read from the credit ledger.*/                    total_credits * 2,  # MUTATED placeholder/'

# 233: G-GATE-1d / G-RETRY-1e: API maps refused workflow updates to 409 (no DB write)
test_mutation 233 "API returns 409 when the workflow refuses a reject/retry" \
    "api/main.py" \
    "tests/test_gate_correctness_round1.py::TestPerShotG2Decisions::test_reject_still_persists_state_in_db" \
    sed -i 's/^        raise HTTPException(status_code=409, detail=_update_refusal(update, e))$/        return {"refused": str(e)}  # MUTATED/'

# 234: G-RETRY-1f: a clip retry reuses the approved still (no new still submit)
test_mutation 234 "Clip retry child reuses the approved still" \
    "hfvg/workflows/shot.py" \
    "tests/test_gate_correctness_round1.py::TestClipRetry::test_retry_clip_reuses_approved_still_and_is_bounded" \
    sed -i 's/^        clip_only = shot_plan\.get("clip_only")/        clip_only = None  # MUTATED/'

# Round 2 mutations: moderation recovery ladder (G-REC-1), reconciler (G-REC-2), stall watchdog (G-REC-3)

# 235: G-REC-1a: Neutral reword rewrites only listed trigger words
test_mutation 235 "Neutral reword rewrites only listed trigger words" \
    "hfvg/activities/moderation_recovery.py" \
    "tests/test_moderation_recovery.py::TestLadderDecisions::test_first_rung_is_neutral_reword_and_audited" \
    sed -i 's/^        if key not in NEUTRALIZE:$/        if True:  # MUTATED/'

# 236: G-REC-1b: Hard-stop terms are never rewritten (straight to review)
test_mutation 236 "Hard-stop terms are never rewritten (straight to review)" \
    "hfvg/activities/moderation_recovery.py" \
    "tests/test_moderation_recovery.py::TestLadderDecisions::test_hard_stop_terms_escalate_without_rewrite" \
    sed -i 's/^    if terms:$/    if False:  # MUTATED/'

# 237: G-REC-1c: Per-shot-per-round paid retry cap counts ladder steps
test_mutation 237 "Per-shot-per-round paid retry cap counts ladder steps" \
    "hfvg/activities/moderation_recovery.py" \
    "tests/test_moderation_recovery.py::TestLadderDecisions::test_fallback_after_reword_when_budget_allows" \
    sed -i 's/^    if used >= settings\.max_paid_retries_per_shot_per_round:$/    if False:  # MUTATED/'

# 238: G-REC-1d: Ladder budget pre-check uses the per-round retry key
test_mutation 238 "Ladder budget pre-check uses the per-round retry key" \
    "hfvg/activities/moderation_recovery.py" \
    "tests/test_moderation_recovery.py::TestLadderDecisions::test_round_ledger_refuses_when_shot_already_used_its_paid_retry" \
    sed -i 's/retry_key=f"m{n}", reason="moderation retry pre-check"/retry_key=None, reason="moderation retry pre-check"/'

# 239: G-REC-1e: Fallback re-route validated against routing
test_mutation 239 "Fallback re-route validated against routing" \
    "hfvg/activities/moderation_recovery.py" \
    "tests/test_moderation_recovery.py::TestLadderDecisions::test_fallback_refused_by_routing" \
    sed -i 's/^            errors = validate_fallback(request, fallback)$/            errors = []  # MUTATED/'

# 240: G-REC-1f: Fallback re-route runs model_caps preflight
test_mutation 240 "Fallback re-route runs model_caps preflight" \
    "hfvg/activities/moderation_recovery.py" \
    "tests/test_moderation_recovery.py::TestLadderDecisions::test_fallback_refused_by_model_caps_preflight" \
    sed -i 's/^    errors\.extend(preflight\.format_violation(v) for v in violations if v\.severity == "error")$/    errors.extend([])  # MUTATED/'

# 241: G-REC-1g: Provider cancel is classified distinctly from a content block
test_mutation 241 "Provider cancel is classified distinctly from a content block" \
    "hfvg/providers/kling_video.py" \
    "tests/test_moderation_recovery.py::TestClassification::test_kling_status_mapping" \
    sed -i 's/^            status = ProviderJobStatus\.CANCELED$/            status = ProviderJobStatus.BLOCKED  # MUTATED/'

# 242: G-REC-1h: Only content blocks enter the ladder (cancel does not)
test_mutation 242 "Only content blocks enter the ladder (cancel does not)" \
    "hfvg/workflows/shot.py" \
    "tests/test_moderation_recovery.py::TestLadderInWorkflow::test_canceled_clip_never_enters_the_ladder" \
    sed -i 's/if status == "blocked" or status_result/if status in ("blocked", "canceled") or status_result/'

# 243: G-REC-1i: Moderation resubmit gets its own job id
test_mutation 243 "Moderation resubmit gets its own job id" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_moderation_recovery.py::TestLiveModerationSubmit::test_moderation_resubmit_gets_own_job_id_and_round_hold" \
    sed -i 's/^        job_id += f"-m{int(moderation_retry\[.n.\])}"$/        pass  # MUTATED/'

# 244: G-REC-1j: Moderation resubmit takes a per-round paid retry hold
test_mutation 244 "Moderation resubmit takes a per-round paid retry hold" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_moderation_recovery.py::TestLiveModerationSubmit::test_moderation_resubmit_gets_own_job_id_and_round_hold" \
    sed -i 's/paid_retry_key = f"m{int(moderation_retry\[.n.\])}"/paid_retry_key = None  # MUTATED/'

# 245: G-REC-1k: Workflow resubmits the reworded prompt
test_mutation 245 "Workflow resubmits the reworded prompt" \
    "hfvg/workflows/shot.py" \
    "tests/test_moderation_recovery.py::TestLadderInWorkflow::test_blocked_clip_reworded_and_resubmitted_once" \
    sed -i 's/^        return self\.moderation\["clip"\]\["prompt"\] or self\._submitted_base_prompt("clip", shot_plan)$/        return self._submitted_base_prompt("clip", shot_plan)  # MUTATED/'

# 246: G-REC-1l: Workflow counts ladder steps already paid this round
test_mutation 246 "Workflow counts ladder steps already paid this round" \
    "hfvg/workflows/shot.py" \
    "tests/test_moderation_recovery.py::TestLadderInWorkflow::test_repeated_block_escalates_with_exact_provider_message" \
    sed -i 's/"paid_retries_used": len(mod\["steps"\]),/"paid_retries_used": 0,  # MUTATED/'

# 247: G-REC-1m: No attempts left escalates instead of retrying
test_mutation 247 "No attempts left escalates instead of retrying" \
    "hfvg/activities/moderation_recovery.py" \
    "tests/test_moderation_recovery.py::TestLadderDecisions::test_no_attempts_left_escalates" \
    sed -i 's/^    if not request\.get("attempts_left", 1):$/    if False:  # MUTATED/'

# 248: G-REC-1n: Escalated (blocked) shot reported as needs_review by the episode
test_mutation 248 "Escalated (blocked) shot reported as needs_review by the episode" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_moderation_recovery.py::TestLadderInWorkflow::test_repeated_block_escalates_with_exact_provider_message" \
    sed -i 's/result\.get("status") in ("failed", "blocked")/result.get("status") in ("failed",)/g'

# 249: G-REC-2a: Reconciler commits late completions
test_mutation 249 "Reconciler commits late completions" \
    "hfvg/workflows/reconcile.py" \
    "tests/test_reconciler.py::TestReconcilerWorkflow::test_reconcile_commits_releases_lands_and_never_double_charges" \
    sed -i 's/^                if state == "completed":$/                if state == "never":  # MUTATED/'

# 250: G-REC-2b: Reconciler never re-polls committed jobs (no double charge)
test_mutation 250 "Reconciler never re-polls committed jobs (no double charge)" \
    "hfvg/activities/reconcile.py" \
    "tests/test_reconciler.py::TestReconcilerWorkflow::test_reconcile_commits_releases_lands_and_never_double_charges" \
    sed -i "s/FROM job_ledger WHERE status = 'pending_reconcile' ORDER BY/FROM job_ledger WHERE status IN ('pending_reconcile', 'committed') ORDER BY/"

# 251: G-REC-2c: Late content block / cancel releases the hold
test_mutation 251 "Late content block / cancel releases the hold" \
    "hfvg/workflows/reconcile.py" \
    "tests/test_reconciler.py::TestReconcilerWorkflow::test_content_block_and_cancel_on_reconcile_release" \
    sed -i 's/^_TERMINAL_FAILURES = ("failed", "blocked", "canceled")$/_TERMINAL_FAILURES = ("failed",)  # MUTATED/'

# 252: G-REC-2d: Late asset never overwrites an existing asset
test_mutation 252 "Late asset never overwrites an existing asset" \
    "hfvg/activities/reconcile.py" \
    "tests/test_reconciler.py::TestLandLateAsset::test_never_overwrites_existing_asset" \
    sed -i 's/^    attach = not is_end and (row is None or not row\[0\])$/    attach = True  # MUTATED/'

# 253: G-REC-2e: Failed landings are retried by later passes
test_mutation 253 "Failed landings are retried by later passes" \
    "hfvg/activities/reconcile.py" \
    "tests/test_reconciler.py::TestReconcilerWorkflow::test_failed_landing_is_retried_without_recommit" \
    sed -i 's/la\.attempts < ? AND/la.attempts < 0 + 0 * ? AND/'

# 254: G-REC-2f: Late stills are normalized to PNG
test_mutation 254 "Late stills are normalized to PNG" \
    "hfvg/activities/reconcile.py" \
    "tests/test_reconciler.py::TestReconcilerWorkflow::test_failed_landing_is_retried_without_recommit" \
    sed -i 's/^        return out\.getvalue(), "\.png"$/        return data, ext  # MUTATED/'

# 255: G-REC-2g: Worker creates the reconcile schedule
test_mutation 255 "Worker creates the reconcile schedule" \
    "hfvg/worker.py" \
    "tests/test_reconciler.py::TestScheduling::test_worker_creates_the_schedule_idempotently" \
    sed -i 's/^    await ensure_reconcile_schedule(client, task_queue)$/    pass  # MUTATED/'

# 256: G-REC-3a: Stall watchdog honours the threshold
test_mutation 256 "Stall watchdog honours the threshold" \
    "hfvg/activities/reconcile.py" \
    "tests/test_reconciler.py::TestStallWatchdog::test_threshold_alert_and_routing" \
    sed -i 's/^        if minutes >= threshold_minutes:$/        if minutes >= 0:  # MUTATED/'

# 257: G-REC-3b: Stall alert routes the job to the reconciler
test_mutation 257 "Stall alert routes the job to the reconciler" \
    "hfvg/activities/reconcile.py" \
    "tests/test_reconciler.py::TestStallWatchdog::test_threshold_alert_and_routing" \
    sed -i 's/^            await ledger\.mark_job_status(job\["job_id"\], "pending_reconcile")$/            pass  # MUTATED/'

# 258: G-REC-3c: Stall alert status filter in the API
test_mutation 258 "Stall alert status filter in the API" \
    "hfvg/activities/reconcile.py" \
    "tests/test_reconciler.py::TestStallWatchdog::test_alerts_visible_in_api" \
    sed -i 's/^        clauses\.append("status = ?")$/        clauses.append("? IS NOT NULL")  # MUTATED/'
# Round 3 mutations: picture assembly, motion QC, clip prompts (G-AUD-1a, G-QC-2, G-PROMPT-1)

# 259: G-AUD-1a-1: Assembly path is saved to workflow state
test_mutation 259 "Mute edit path is saved to workflow state (and exposed)" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_picture_assembly_round3.py::TestAssemblyInEpisode::test_no_checker_escalates_and_holds_final_cut" \
    sed -i 's/^                self\.state\.assembly_path = result\["assembly_path"\]$/                pass  # MUTATED/'

# 260: G-AUD-1a-2: A completed shot without a local clip escalates (never edited around)
test_mutation 260 "Completed shot without a local clip -> NEEDS_REVIEW" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_picture_assembly_round3.py::TestAssemblyInEpisode::test_completed_shot_without_local_clip_escalates" \
    sed -i 's/^        if missing:$/        if False:  # MUTATED/'

# 261: G-AUD-1a-3: Assembly is idempotent (up-to-date edit reused)
test_mutation 261 "Up-to-date mute edit is reused (idempotency)" \
    "hfvg/activities/media.py" \
    "tests/test_picture_assembly_round3.py::TestAssembleMuteEdit::test_assemble_mute_edit_idempotent" \
    sed -i 's/^        if old\.get("input_key") == input_key and old\.get("size_bytes") == assembly_path\.stat()\.st_size:$/        if False:  # MUTATED/'

# 262: G-QC-2a: Motion check runs on the assembly
test_mutation 262 "Assembly QC runs the stillgate on the mute edit" \
    "hfvg/activities/qc.py" \
    "tests/test_picture_assembly_round3.py::TestAssemblyQC::test_still_only_shot_fails" \
    sed -i 's/^        rows = await check_motion_async(assembly_path, manifest)$/        rows = []  # MUTATED/'

# 263: G-QC-2b: Stillgate decodes at its analysis fps (30 fps edit windows)
test_mutation 263 "Stillgate resamples to its analysis fps before windowing" \
    "hfvg/qc/motion.py" \
    "tests/test_picture_assembly_round3.py::TestStillgate::test_stillgate_windows_use_analysis_fps_on_30fps_edit" \
    sed -i 's/^        "-vf", f"fps={fps},scale={W}:{H}",$/        "-vf", f"scale={W}:{H}",  # MUTATED/'

# 264: G-PROMPT-1a: Clip prompt is parsed from shots.json
test_mutation 264 "shots.json clip_prompt field is parsed" \
    "hfvg/shot_data.py" \
    "tests/test_picture_assembly_round3.py::TestShotData::test_shot_data_clip_prompt_parsing" \
    sed -i 's/^            "clip_prompt": clip_prompt,  # None.*$/            "clip_prompt": None,  # MUTATED/'

# 265: G-PROMPT-1b: Clip prompt REPLACES the still prompt for the clip submit
test_mutation 265 "Clip submit uses clip_prompt alone (not still prompt)" \
    "hfvg/workflows/shot.py" \
    "tests/test_picture_assembly_round3.py::TestClipPromptInWorkflow::test_clip_prompt_replaces_still_prompt" \
    sed -i 's/^        if kind == "clip" and shot_plan\.get("clip_prompt"):$/        if False:  # MUTATED/'

# 266: G-PROMPT-1c: Preflight runs on the FINAL submitted clip prompt
test_mutation 266 "Live clip submit preflights the final clip prompt" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_picture_assembly_round3.py::TestClipPromptLimits::test_submit_clip_preflights_final_prompt" \
    sed -i 's/^        clip_violations = preflight\.preflight_shot($/        clip_violations = [] and preflight.preflight_shot(  # MUTATED/'

# 267: G-AUD-1a-4: Edit input key covers clip content (a changed clip rebuilds)
test_mutation 267 "Mute edit key includes clip content hash" \
    "hfvg/activities/media.py" \
    "tests/test_picture_assembly_round3.py::TestAssembleMuteEdit::test_assemble_mute_edit_idempotent" \
    sed -i 's/^        row = \[e\["shot_id"\], e\["sha256"\], e\["trim_in"\], e\["trim_out"\]\]$/        row = [e["shot_id"], e["trim_in"], e["trim_out"]]  # MUTATED/'

# 268: G-PROMPT-1d: merge_into_shots carries clip_prompt
test_mutation 268 "merge_into_shots carries clip_prompt to the plan" \
    "hfvg/shot_data.py" \
    "tests/test_picture_assembly_round3.py::TestShotData::test_merge_carries_clip_prompt_and_trim" \
    sed -i 's/^        new\["clip_prompt"\] = plan\.get("clip_prompt").*$/        pass  # MUTATED/'

# 269: G-QC-2c: NEEDS_REVIEW (no checker) blocks G_FINAL_CUT
test_mutation 269 "Assembly NEEDS_REVIEW verdict is blocking" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_picture_assembly_round3.py::TestAssemblyInEpisode::test_no_checker_escalates_and_holds_final_cut" \
    sed -i 's/^        qc\["blocking"\] = qc\["verdict"\] in ("FAIL", "NEEDS_REVIEW")$/        qc["blocking"] = qc["verdict"] in ("FAIL",)  # MUTATED/'

# 270: G-QC-2d: Final cut approval refused while assembly QC is blocking
test_mutation 270 "approve_g_final_cut refuses a blocking assembly verdict" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_picture_assembly_round3.py::TestAssemblyInEpisode::test_no_checker_escalates_and_holds_final_cut" \
    sed -i 's/^        if self\._assembly_blocking():$/        if False:  # MUTATED/'

# 271: G-QC-2e: An early approval is withdrawn by a blocking verdict
test_mutation 271 "Blocking assembly verdict withdraws an earlier approval" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_picture_assembly_round3.py::TestAssemblyInEpisode::test_still_only_fail_blocks_until_clip_retry_rebuilds" \
    sed -i 's/^            if self\.approved_g_final_cut:  # an approval sent before this verdict does not count$/            if False:  # MUTATED/'

# 272: G-QC-2f: Per-clip stillgate in review_clip fails a still-only clip
test_mutation 272 "review_clip fails a still-only clip (per-clip stillgate)" \
    "hfvg/activities/qc.py" \
    "tests/test_picture_assembly_round3.py::TestStillgate::test_live_review_clip_runs_stillgate_per_clip" \
    sed -i 's/^            if motion\["verdict"\] == "FAIL":$/            if False:  # MUTATED/'

# 273: G-QC-2g: No animal checker escalates (never a silent pass)
test_mutation 273 "No animal checker -> NEEDS_REVIEW" \
    "hfvg/compat/species_counter.py" \
    "tests/test_picture_assembly_round3.py::TestAnimalChecks::test_no_checker_escalates_never_passes" \
    sed -i 's/^        "status": NEEDS_REVIEW,$/        "status": PASS,  # MUTATED/'

# 274: G-AUD-1a-5: API exposes the mute edit path
test_mutation 274 "Episode state API exposes assembly_path" \
    "api/main.py" \
    "tests/test_picture_assembly_round3.py::TestAssemblyAPI::test_state_exposes_assembly_and_accept_sends_signal" \
    sed -i 's/^        assembly_path=(state\.get("assembly") or {})\.get("path"),$/        assembly_path=None,  # MUTATED/'

# 275: G-PROMPT-1e: Clip submit lints with the clip (motion) rules
test_mutation 275 "Clip lint uses the motion rules for kind=clip" \
    "hfvg/prompt_lint.py" \
    "tests/test_picture_assembly_round3.py::TestClipPromptLimits::test_submit_clip_lints_final_prompt_with_clip_rules" \
    sed -i 's/^        check = clip_lint_violations if kind == "clip" else lint_violations$/        check = lint_violations  # MUTATED/'

# 276: G-AUD-1a-6: Worker registers the assembly activities
test_mutation 276 "Production worker registers assemble_mute_edit" \
    "hfvg/worker.py" \
    "tests/test_picture_assembly_round3.py::test_worker_registers_assembly_activities" \
    sed -i '/^    activities\.assemble_mute_edit,$/d'

# 277: G-PROMPT-1f: Moderation rewords the clip prompt actually submitted
test_mutation 277 "Clip moderation reword starts from the submitted clip prompt" \
    "hfvg/workflows/shot.py" \
    "tests/test_picture_assembly_round3.py::TestClipPromptInWorkflow::test_moderation_rewords_the_submitted_clip_prompt" \
    sed -i 's/^            "prompt": mod\["prompt"\] or self\._submitted_base_prompt(kind, shot_plan),$/            "prompt": mod["prompt"] or shot_plan["prompt"],  # MUTATED/'

# 278: G-AUD-1a-7: Per-shot trims come from the shot plan
test_mutation 278 "Assembly plan uses the shot's trim_in" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_picture_assembly_round3.py::TestAssemblyInEpisode::test_no_checker_escalates_and_holds_final_cut" \
    sed -i 's/"trim_in": float(override.get("trim_in", trim.get("in", 0.0))),/"trim_in": 0.0,  # MUTATED/'

# 279: G-CAPS-1-1: Preflight refuses over-limit requests before spend
test_mutation 279 "Preflight enforces model_caps limits" \
    "hfvg/activities/audio.py" \
    "tests/test_audio_round4_activities.py::test_preflight_refuses_over_limit_before_any_spend" \
    sed -i 's/^        if value < lo or value > hi:$/        if False:  # MUTATED/'

# 280: G-CAPS-1-2: eleven_v3 char limit is the documented 5,000
test_mutation 280 "eleven_v3 caps limit is 5000" \
    "hfvg/data/model_caps.json" \
    "tests/test_audio_round4_activities.py::test_caps_rows_match_official_numbers_and_costs" \
    sed -i 's/^     "value": 5000,$/     "value": 10000,/'

# 281: G-CAPS-1-3: Deprecated models are refused before spend
test_mutation 281 "Preflight refuses deprecated models" \
    "hfvg/activities/audio.py" \
    "tests/test_audio_round4_activities.py::test_preflight_refuses_over_limit_before_any_spend" \
    sed -i 's/^    if caps.status in ("deprecated_upstream",):$/    if False:  # MUTATED/'

# 282: G-AUD-1b-1: Generated audio is reused by content hash (never paid twice)
test_mutation 282 "Generated VO reused by content hash" \
    "hfvg/activities/audio.py" \
    "tests/test_audio_round4_activities.py::test_live_generation_reserves_commits_and_reuses" \
    sed -i 's/^    if out.is_file():  # content-hash reuse: already paid for (needs no key, spends nothing)$/    if False:  # MUTATED/'

# 283: G-CAPS-1-4: A failed generation releases its ledger reservation
test_mutation 283 "Failed audio generation releases the reservation" \
    "hfvg/activities/audio.py" \
    "tests/test_audio_round4_activities.py::test_live_generation_failure_releases_hold" \
    sed -i 's/^        await ledger.release(episode_id, line, usd_micros, f"{kind} {asset_id} failed", job_id=job_id)$/        pass  # MUTATED/'

# 284: G-CAPS-1-5: Audio spend is authorized against the AUDIO round cap
test_mutation 284 "Audio spend authorized against the AUDIO round cap" \
    "hfvg/activities/audio.py" \
    "tests/test_audio_round4_activities.py::test_round_cap_refuses_audio_spend" \
    sed -i 's/^        await ledger.authorize_round_spend(episode_id, AUDIO_ROUND, /        0 and await ledger.authorize_round_spend(episode_id, AUDIO_ROUND, /'

# 285: G-CAPS-1-6: Provider cost is character-based, never 0.0 (no-header path: the API estimate)
test_mutation 285 "TTS job cost is the per-character price" \
    "hfvg/providers/elevenlabs.py" \
    "tests/test_audio_round4_activities.py::test_provider_tts_writes_durable_file_with_real_cost" \
    sed -i 's/^            cost = estimate_usd(job_type, params)$/            cost = 0.0  # MUTATED/'

# 286: G-CAPS-1-7: Music uses the real compose endpoint body
test_mutation 286 "Music request sends music_length_ms" \
    "hfvg/providers/elevenlabs.py" \
    "tests/test_audio_round4_activities.py::test_provider_music_uses_compose_endpoint" \
    sed -i 's/"music_length_ms": int(round(duration \* 1000)),/"duration_seconds": duration,/'

# 287: G-CAPS-1-8: Provider returns a durable file URI
test_mutation 287 "Job status returns the written file URI" \
    "hfvg/providers/elevenlabs.py" \
    "tests/test_audio_round4_activities.py::test_provider_tts_writes_durable_file_with_real_cost" \
    sed -i 's#output_url=Path(job\["path"\]).as_uri(), cost=job\["cost"\]#output_url=f"/tmp/{job_id}.mp3", cost=job["cost"]#'

# 288: G-AUD-1b-2: Missing audio inputs are non-retryable live
test_mutation 288 "Missing audio input errors are non-retryable" \
    "hfvg/activities/audio.py" \
    "tests/test_audio_round4_activities.py::test_missing_inputs_are_non_retryable_live" \
    sed -i 's/^    return ApplicationError(msg, type=kind, non_retryable=True)$/    return ApplicationError(msg, type=kind, non_retryable=False)/'

# 289: G-AUD-1b-3: A live episode without an audio plan fails loudly
test_mutation 289 "Missing audio plan raises live" \
    "hfvg/activities/audio.py" \
    "tests/test_audio_round4_activities.py::test_missing_inputs_are_non_retryable_live" \
    sed -i 's/^        raise _missing(f"No audio plan for {episode_id}: {p}", "MissingAudioPlan")$/        return {"plan_found": False}  # MUTATED/'

# 290: G-AUD-1b-4: VO placement enforces the minimum gap
test_mutation 290 "VO placement rejects gaps under the minimum" \
    "hfvg/audio_mix.py" \
    "tests/test_audio_delivery.py::test_mix_audio_vo_gap_validation" \
    sed -i 's/^        if gap < min_gap_s - 1e-6:$/        if False:  # MUTATED/'

# 291: G-AUD-1b-5: The VO minimum gap setting is validated (0.3-0.4 s)
test_mutation 291 "Min VO gap validated to 0.3-0.4 s" \
    "hfvg/audio_mix.py" \
    "tests/test_audio_delivery.py::test_vo_gap_constant" \
    sed -i 's/^    return _num(value, "min_vo_gap_s", lo, hi)$/    return float(value)  # MUTATED/'

# 292: G-AUD-1b-6: Music is ducked under VO
test_mutation 292 "Music bed gets the duck envelope" \
    "hfvg/audio_mix.py" \
    "tests/test_audio_delivery.py::test_music_is_ducked_under_vo" \
    sed -i 's/^                music\[off:\] = bed \* env\[off:, None\]$/                music[off:] = bed  # MUTATED/'

# 293: G-AUD-1b-7: Pickup lines are RMS-matched
test_mutation 293 "VO pickup RMS match applied" \
    "hfvg/audio_mix.py" \
    "tests/test_audio_delivery.py::test_mix_audio_final_basic" \
    sed -i 's/^        auto = pickup_gains(levels) if levels else {}$/        auto = {}  # MUTATED/'

# 294: G-AUD-1b-8: loudnorm JSON values must be finite
test_mutation 294 "loudnorm parse rejects non-finite values" \
    "hfvg/audio_mix.py" \
    "tests/test_audio_delivery.py::test_loudnorm_json_parse_is_real_and_strict" \
    sed -i 's/^        if not math.isfinite(out\[k\]):$/        if False:  # MUTATED/'

# 295: G-AUD-1b-9: Delivery QC checks the true-peak ceiling
test_mutation 295 "Delivery QC true-peak ceiling" \
    "hfvg/audio_mix.py" \
    "tests/test_audio_delivery.py::test_delivery_qc_fails_on_measured_misses" \
    sed -i 's/m\["true_peak_dbtp"\] <= loud\["tp_ceiling_dbtp"\], m\["true_peak_dbtp"\],/True, m["true_peak_dbtp"],/'

# 296: G-AUD-1b-10: Delivery QC checks loudness tolerance
test_mutation 296 "Delivery QC loudness tolerance" \
    "hfvg/audio_mix.py" \
    "tests/test_audio_delivery.py::test_delivery_qc_fails_on_measured_misses" \
    sed -i 's/abs(m\["integrated_lufs"\] - loud\["target_lufs"\]) <= loud\["tolerance_lu"\],/True,/'

# 297: G-AUD-1b-11: Delivery QC checks duration vs picture
test_mutation 297 "Delivery QC duration vs picture" \
    "hfvg/audio_mix.py" \
    "tests/test_audio_delivery.py::test_delivery_qc_fails_on_measured_misses" \
    sed -i 's/abs(dur - pic) <= DURATION_TOLERANCE_S,/True,/'

# 298: G-AUD-1b-12: Delivery QC requires an AAC audio stream
test_mutation 298 "Delivery QC audio stream" \
    "hfvg/audio_mix.py" \
    "tests/test_audio_delivery.py::test_delivery_qc_requires_audio_stream" \
    sed -i 's/bool(a) and a\[0\].get("codec_name") == "aac",/True,/'

# 299: G-AUD-1b-13: Delivery QC checks written subtitle timing
test_mutation 299 "Delivery QC subtitle timing" \
    "hfvg/audio_mix.py" \
    "tests/test_audio_delivery.py::test_delivery_qc_fails_on_measured_misses" \
    sed -i 's/bool(found) and dev <= CUE_TOLERANCE_S,/True,/'

# 300: G-AUD-1b-14: Over-size phone encode gets one re-encode
test_mutation 300 "Phone encode re-encodes once when over size" \
    "hfvg/audio_mix.py" \
    "tests/test_audio_delivery.py::test_phone_over_size_gets_one_reencode" \
    sed -i 's/^        if size > max_bytes:$/        if False:  # MUTATED/'

# 301: G-AUD-1b-15: Delivery reuse key hashes every input file
test_mutation 301 "Delivery input key includes file hashes" \
    "hfvg/audio_mix.py" \
    "tests/test_audio_delivery.py::test_mix_audio_idempotent_reuse" \
    sed -i 's/^    hashes = {p: sha256_file(p) for p in inputs}$/    hashes = {p: "same" for p in inputs}  # MUTATED/'

# 302: G-AUD-1b-16: Final cut approval refused while delivery QC blocks
test_mutation 302 "Final cut refused on blocking delivery QC" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_audio_delivery_workflow.py::TestDeliveryInEpisode::test_delivery_failure_blocks_final_cut_until_accepted" \
    sed -i 's/^        if self._delivery_blocking():$/        if False:  # MUTATED/'

# 303: G-AUD-1b-17: Delivery FAIL / NEEDS_REVIEW is blocking
test_mutation 303 "Delivery QC verdict sets blocking" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_audio_delivery_workflow.py::TestDeliveryInEpisode::test_delivery_failure_blocks_final_cut_until_accepted" \
    sed -i '/self.delivery_phase = "done"/{n;s/.*/        qc["blocking"] = False  # MUTATED/}'

# 304: G-AUD-1b-18: Delivery QC acceptance needs a reason
test_mutation 304 "Delivery acceptance requires a reason" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_audio_delivery_workflow.py::TestDeliveryInEpisode::test_delivery_failure_blocks_final_cut_until_accepted" \
    sed -i '/def accept_delivery_qc/,/a reason is required/s/if not (reason or "").strip():/if False:  # MUTATED/'

# 305: G-AUD-1b-19: API delivery accept sends the delivery signal
test_mutation 305 "API delivery accept signal" \
    "api/main.py" \
    "tests/test_audio_delivery_workflow.py::test_state_exposes_delivery_and_accept_sends_signal" \
    sed -i 's/await handle.signal("accept_delivery_qc", request.reason.strip())/await handle.signal("accept_assembly_qc", request.reason.strip())/'

# 306: G-AUD-1b-20: Production worker registers mix_and_deliver
test_mutation 306 "Worker registers mix_and_deliver" \
    "hfvg/worker.py" \
    "tests/test_audio_delivery_workflow.py::test_worker_registers_audio_delivery_activities" \
    sed -i '/^    activities.mix_and_deliver,$/d'

# 307: G-CAPS-1-9: TTS cost estimate needs the text
test_mutation 307 "TTS estimate refuses missing text" \
    "hfvg/providers/elevenlabs.py" \
    "tests/test_audio_round4_activities.py::test_char_based_cost_never_zero" \
    sed -i 's/^        if chars == 0:$/        if False:  # MUTATED/'

# 308: G-AUD-1b-21: Offline mix CLI never generates
test_mutation 308 "hfvg mix refuses generation offline" \
    "hfvg/cli.py" \
    "tests/test_audio_delivery_workflow.py::test_cli_mix_on_episode_dir" \
    sed -i 's/^            if not dry_run:$/            if False:  # MUTATED/'

# 309: G-AUD-1b-22: CLI stand-in delivery is DRY_RUN, not PASS
test_mutation 309 "hfvg mix --dry-run verdict is DRY_RUN" \
    "hfvg/cli.py" \
    "tests/test_audio_delivery_workflow.py::test_cli_mix_on_episode_dir" \
    sed -i '/if dry_inputs and qc.get("verdict") == "PASS":/s/if dry_inputs and/if False and/'

# 310: G-CAPS-1-10: Live ElevenLabs provider requires an API key
test_mutation 310 "Live provider requires an API key" \
    "hfvg/providers/elevenlabs.py" \
    "tests/test_audio_round4_activities.py::test_live_provider_requires_api_key" \
    sed -i 's/^        if not self.dry_run and not self.api_key:$/        if False:  # MUTATED/'

# 311: G-AUD-1b-23: Stand-in audio never reports PASS
test_mutation 311 "Stand-in inputs give DRY_RUN not PASS" \
    "hfvg/activities/audio.py" \
    "tests/test_audio_delivery.py::test_stand_in_inputs_are_never_a_pass" \
    sed -i 's/"verdict": "DRY_RUN" if qc\["verdict"\] == "PASS" else qc\["verdict"\],/"verdict": qc["verdict"],/'

# 312: G-CAPS-1-11: TTS preflight runs before the spend
test_mutation 312 "VO generation preflights text length" \
    "hfvg/activities/audio.py" \
    "tests/test_audio_round4_activities.py::test_preflight_refuses_over_limit_before_any_spend" \
    sed -i 's/^    _preflight(model, text=script)$/    pass  # MUTATED/'

# 313: G-AUTH-1: POST /api/lint requires authentication
test_mutation 313 "lint route requires auth" \
    "api/main.py" \
    "tests/test_api_routes.py::test_lint_route_requires_auth" \
    sed -i -e 's/^    ("POST", "\/api\/login"),$/&\n    ("POST", "\/api\/lint"),/' -e '/^async def lint_prompt_endpoint/,/^    return {"problems"/s/^    await verify_auth_unified(authorization, studio_admin_token.*$/    pass  # MUTATED/'

# 314: G-UI-1: review file route path containment (resolved is_relative_to)
test_mutation 314 "file route path containment" \
    "api/main.py" \
    "tests/test_api_routes.py::test_file_download_path_containment" \
    sed -i 's/^    if not resolved.is_relative_to(root_resolved):$/    if False:  # MUTATED/'

# 315: G-AUTH-1: app-wide auth guard (only the PUBLIC_ROUTES allowlist skips auth)
test_mutation 315 "global auth guard" \
    "api/main.py" \
    "tests/test_api_routes.py::test_all_mutating_routes_require_auth" \
    sed -i 's/^    if (method, path) in PUBLIC_ROUTES:$/    if method != "GET" or path.startswith("\/api\/episodes"):  # MUTATED/'

# 316: G-AUTH-1: approve workflow lookup query parenthesised
test_mutation 316 "approve query parentheses" \
    "api/main.py" \
    "tests/test_round5_guards.py::test_approve_lookup_query_is_parenthesised" \
    sed -i 's/(WorkflowId = "{episode_id}" OR WorkflowId STARTS_WITH "{episode_id}-") AND WorkflowType/WorkflowId = "{episode_id}" OR WorkflowId STARTS_WITH "{episode_id}-" AND WorkflowType/'

# 317: G-AUTH-1: web middleware verifier checks the HMAC
test_mutation 317 "middleware HMAC check" \
    "web/lib/session.mjs" \
    "tests/test_round5_guards.py::test_web_middleware_session_verifier_unit_tests" \
    sed -i "s/^  if (!timingSafeEqual(expected, token)) return { ok: false, reason: 'bad-signature' };$/  \/\/ MUTATED: signature not checked/"

# 318: G-AUTH-1: web middleware verifier checks expiry
test_mutation 318 "middleware expiry check" \
    "web/lib/session.mjs" \
    "tests/test_round5_guards.py::test_web_middleware_session_verifier_unit_tests" \
    sed -i "s/^  if (!(Number(parts\[1\]) > nowSeconds)) return { ok: false, reason: 'expired' };$/  \/\/ MUTATED: expiry not checked/"

# 319: G-AUTH-1: web middleware compare is constant-time over both lengths
test_mutation 319 "middleware compare folds length" \
    "web/lib/session.mjs" \
    "tests/test_round5_guards.py::test_web_middleware_session_verifier_unit_tests" \
    sed -i 's/^  let diff = x.length ^ y.length;$/  let diff = 0;  \/\/ MUTATED/; s/^  const n = Math.max(x.length, y.length);$/  const n = Math.min(x.length, y.length);/'

# 320: G-AUTH-1: API session signature compare
test_mutation 320 "API token signature check" \
    "api/main.py" \
    "tests/test_round5_guards.py::test_session_signature_check_rejects_forgery_expiry_and_malformed" \
    sed -i 's/^    if not secrets.compare_digest(expected.encode(), token.encode()):$/    if False:  # MUTATED/'

# 321: G-AUTH-1: API session token expiry from the signed payload
test_mutation 321 "API token expiry" \
    "api/main.py" \
    "tests/test_round5_guards.py::test_api_refuses_forged_expired_and_revoked_sessions" \
    sed -i 's/^    return int(parts\[1\]) > (time.time() if now is None else now)$/    return True  # MUTATED/'

# 322: G-AUTH-1: logout revokes the session row
test_mutation 322 "logout revokes session" \
    "api/main.py" \
    "tests/test_round5_guards.py::test_api_refuses_forged_expired_and_revoked_sessions" \
    sed -i 's/^        await db.execute("DELETE FROM sessions WHERE token = ?", (token,))$/        pass  # MUTATED/'

# 323: G-AUTH-1: API verifies the signature before trusting the DB row
test_mutation 323 "signature checked before DB" \
    "api/main.py" \
    "tests/test_round5_guards.py::test_api_refuses_forged_expired_and_revoked_sessions" \
    sed -i '/^async def verify_session_token/,/^async def revoke_session/s/^    if not check_session_signature(token):$/    if False:  # MUTATED/'

# 324: G-AUTH-1: web middleware verifies the token (not cookie presence)
test_mutation 324 "middleware uses verifier" \
    "web/middleware.ts" \
    "tests/test_round5_guards.py::test_web_middleware_uses_the_verifier" \
    sed -i 's/verifySessionToken(token, key)/({ ok: Boolean(token) })/'

# 325: G-UI-1: review file route whitelist
test_mutation 325 "file route whitelist" \
    "api/main.py" \
    "tests/test_api_routes.py::test_file_route_whitelist" \
    sed -i 's/^    "mute_edit": ("edit", "mute_assembly.mp4"),$/&\n    "shots.json": ("edit", "..\/shots.json"),/'

# 326: G-UI-1: start refuses an invalid uploaded shots.json before the workflow starts
test_mutation 326 "start refuses bad shots" \
    "api/main.py" \
    "tests/test_round5_guards.py::test_start_refuses_invalid_uploaded_shots_before_starting" \
    sed -i 's/^    if shots_problems:$/    if False:  # MUTATED/'

# 327: G-UI-1: approve G_FINAL_CUT refused (409) while assembly QC blocks
test_mutation 327 "final approve refused on assembly QC" \
    "api/main.py" \
    "tests/test_round5_guards.py::test_final_cut_approve_refused_while_blocked" \
    sed -i '/^def final_cut_blockers/,/^    return problems/s/^    if assembly.get("blocking"):$/    if False:  # MUTATED/'

# 328: G-UI-1: approve G_FINAL_CUT refused (409) while delivery QC blocks
test_mutation 328 "final approve refused on delivery QC" \
    "api/main.py" \
    "tests/test_round5_guards.py::test_final_cut_approve_refused_while_blocked" \
    sed -i '/^def final_cut_blockers/,/^    return problems/s/^    if delivery.get("blocking"):$/    if False:  # MUTATED/'

# 329: G-UI-1: approve G_FINAL_CUT route enforces the blockers
test_mutation 329 "final approve enforces blockers" \
    "api/main.py" \
    "tests/test_round5_guards.py::test_final_cut_approve_refused_while_blocked" \
    sed -i 's/^                problems = final_cut_blockers(state)$/                problems = []  # MUTATED/'

# 330: G-UI-1: final-cut reject refused off-gate
test_mutation 330 "final reject off-gate 409" \
    "api/main.py" \
    "tests/test_round5_guards.py::test_final_cut_reject_route" \
    sed -i '/^async def reject_final_cut/,/^class RaiseCapRequest/s/^    if state.get("current_gate") != "G_FINAL_CUT":$/    if False:  # MUTATED/'

# 331: G-UI-1: raise-cap only upward
test_mutation 331 "raise cap only upward" \
    "api/main.py" \
    "tests/test_round5_guards.py::test_raise_cap_route_only_upward" \
    sed -i 's/^    if current is not None and request.new_cap <= current:$/    if False:  # MUTATED/'

# 332: G-UI-1: episode id fullmatch (no trailing newline / longer ids)
test_mutation 332 "episode id fullmatch" \
    "api/main.py" \
    "tests/test_round5_guards.py::test_episode_id_format_is_exact" \
    sed -i 's/re.fullmatch(EPISODE_ID_PATTERN, episode_id)/re.match(EPISODE_ID_PATTERN, episode_id)/'

# 333: G-UI-1: episode id ASCII digits only
test_mutation 333 "episode id ascii digits" \
    "api/main.py" \
    "tests/test_round5_guards.py::test_episode_id_format_is_exact" \
    sed -i 's/^EPISODE_ID_PATTERN = r"ep\[0-9\]{2}(?:\[a-z\]\[a-z0-9\]{0,11})?"  # ASCII digits only.*/EPISODE_ID_PATTERN = r"ep\\d{2}(?:[a-z][a-z0-9]{0,11})?"  # MUTATED: \\d instead of [0-9]/'

# 334: G-UI-1: cap raise is applied while parked at G_FINAL_CUT
test_mutation 334 "cap raise at final gate" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_round5_guards.py::test_dry_run_final_gate_actions_real_workflow" \
    sed -i 's/lambda: self.state.new_credit_cap > 0 or (not (self.pending_clip_retries or self.pending_recompose) and (/lambda: (not (self.pending_clip_retries or self.pending_recompose) and (/'

# 335: G-UI-1: per-shot G2 approve records the decision
test_mutation 335 "per-shot approve recorded" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_round5_guards.py::test_dry_run_final_gate_actions_real_workflow" \
    sed -i 's/^        self.state.shot_decisions\[shot_id\] = "approved"$/        pass  # MUTATED/'

# 336: G-UI-1: final-cut reject recorded and approval withdrawn
test_mutation 336 "final reject recorded" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_round5_guards.py::test_dry_run_final_gate_actions_real_workflow" \
    sed -i '/^    def reject_g_final_cut/,/^    def accept_assembly_qc/s/^        self.final_cut_rejections.append({$/        [].append({/'

# 337: G-AUTH-1: login compares the admin secret in constant time
test_mutation 337 "login constant-time compare" \
    "api/main.py" \
    "tests/test_round5_guards.py::test_login_compares_secret_in_constant_time" \
    sed -i 's/^        if not secrets.compare_digest($/        if request.admin_secret.encode() != admin_secret.encode() or not (  # MUTATED/'

# 338: G-UI-1: preflight reports the offline cost estimate
test_mutation 338 "preflight cost estimate" \
    "api/main.py" \
    "tests/test_round5_guards.py::test_preflight_reports_offline_cost_estimate" \
    sed -i 's/"cost_estimate": /"cost_estimate_unused": /'

# 339: G-BRAND-1: the policy project comes from HFVG_PROJECT (default neutral), not a hardcoded name
test_mutation 339 "HFVG_PROJECT read from env" \
    "hfvg/gates.py" \
    "tests/test_no_brand_content.py::test_hfvg_project_defaults_to_neutral_and_is_read_from_env" \
    sed -i 's/^    active = os.getenv("HFVG_PROJECT", NEUTRAL_PROJECT)$/    active = NEUTRAL_PROJECT  # MUTATED: env ignored/'

# 340: G-BRAND-1: the denylist matcher is case-insensitive
test_mutation 340 "brand matcher case-insensitive" \
    "tests/test_no_brand_content.py" \
    "tests/test_no_brand_content.py::test_matcher_flags_content_and_file_names_case_insensitively" \
    sed -i 's/^        lowered = data.lower()$/        lowered = data  # MUTATED: case-sensitive/'

# 341: G-CI-2: the 5xx back-off sleeps the module poll interval (patchable), not a literal
test_mutation 341 "poll interval from module constant" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_exception_release.py::test_poll_502_releases_reservation" \
    sed -i 's/^        active_poll_interval = ACTIVE_POLL_INTERVAL_S$/        active_poll_interval = 5.0  # MUTATED: hardcoded/'

# 342: G-AUD-KEY: TTS checks the ElevenLabs key before preflight/override log/hold/reservation
test_mutation 342 "elevenlabs tts key check" \
    "hfvg/activities/audio.py" \
    "tests/test_audio_credentials.py::test_missing_elevenlabs_key_refused_before_any_ledger_row[tts]" \
    sed -i 's/^    _check_elevenlabs_credentials()  # G-AUD-KEY tts:.*$/    pass  # MUTATED/'

# 343: G-AUD-KEY: SFX checks the ElevenLabs key first
test_mutation 343 "elevenlabs sfx key check" \
    "hfvg/activities/audio.py" \
    "tests/test_audio_credentials.py::test_missing_elevenlabs_key_refused_before_any_ledger_row[sfx]" \
    sed -i 's/^    _check_elevenlabs_credentials()  # G-AUD-KEY sfx:.*$/    pass  # MUTATED/'

# 344: G-AUD-KEY: music checks the ElevenLabs key first
test_mutation 344 "elevenlabs music key check" \
    "hfvg/activities/audio.py" \
    "tests/test_audio_credentials.py::test_missing_elevenlabs_key_refused_before_any_ledger_row[music]" \
    sed -i 's/^    _check_elevenlabs_credentials()  # G-AUD-KEY music:.*$/    pass  # MUTATED/'

# 345: G-AUD-KEY: a live still checks the Higgsfield key before the smoke gate and any ledger row
test_mutation 345 "higgsfield still key check" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_higgsfield_credentials.py::test_live_submit_without_usable_key_refused_before_any_ledger_row[still-malformed-no-colon-InvalidCredentials]" \
    sed -i 's/^        _check_higgsfield_credentials()  # G-AUD-KEY still$/        pass  # MUTATED/'

# 346: G-AUD-KEY: a live clip checks the Higgsfield key first
test_mutation 346 "higgsfield clip key check" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_higgsfield_credentials.py::test_live_submit_without_usable_key_refused_before_any_ledger_row[clip-malformed-no-colon-InvalidCredentials]" \
    sed -i 's/^        _check_higgsfield_credentials()  # G-AUD-KEY clip$/        pass  # MUTATED/'

# 347: G-AUD-COST: the character-cost header is read
test_mutation 347 "character-cost header read" \
    "hfvg/providers/elevenlabs.py" \
    "tests/test_audio_cost.py::test_tts_commits_header_credits_and_releases_the_rest" \
    sed -i 's/^        if str(k).lower() == CHARACTER_COST_HEADER:$/        if False:  # MUTATED/'

# 348: G-AUD-COST: commit the header credits x rate, not the reservation
test_mutation 348 "commit header credits" \
    "hfvg/activities/audio.py" \
    "tests/test_audio_cost.py::test_tts_commits_header_credits_and_releases_the_rest" \
    sed -i 's/^        actual = credits_to_usd_micros(float(credits))$/        actual = usd_micros  # MUTATED: commit the reservation/'

# 349: G-AUD-COST: the migration adds every usage column to job_ledger
test_mutation 349 "job_ledger usage migration" \
    "hfvg/budget.py" \
    "tests/test_audio_cost.py::test_job_ledger_migration_adds_usage_columns_and_keeps_rows" \
    sed -i 's/for col, decl in (("characters", "INTEGER"), ("credits", "REAL"), ("cost_source", "TEXT"), ("user_id", "TEXT")):/for col, decl in (("characters", "INTEGER"), ("credits", "REAL"), ("user_id", "TEXT")):  # MUTATED/'

# 350: G-AUD-COST: commit stores the credits on the job row
test_mutation 350 "commit stores credits" \
    "hfvg/budget.py" \
    "tests/test_audio_cost.py::test_tts_commits_header_credits_and_releases_the_rest" \
    sed -i 's/credits = COALESCE(?, credits),$/credits = COALESCE(NULL * ?, credits),  -- MUTATED/'

# 351: G-AUD-COST: without the header the estimate is committed and flagged cost_source=estimate
test_mutation 351 "missing header flagged" \
    "hfvg/activities/audio.py" \
    "tests/test_audio_cost.py::test_missing_header_commits_the_estimate_flagged" \
    sed -i 's/^        cost_source = "estimate"$/        cost_source = COST_SOURCE_HEADER  # MUTATED: unflagged/'

# 352: G-BRAND-1: the denylist keeps every required term
test_mutation 352 "brand denylist complete" \
    "tests/test_no_brand_content.py" \
    "tests/test_no_brand_content.py::test_denylist_covers_the_required_terms" \
    sed -i '/^    # owner \/ brand \/ project$/{n;d}'

# 353: G-BRAND-1: HFVG_PROJECT must be a plain name (no path traversal)
test_mutation 353 "HFVG_PROJECT name validated" \
    "hfvg/gates.py" \
    "tests/test_no_brand_content.py::test_hfvg_project_rejects_path_like_names[../demo]" \
    sed -i 's/^    if not _PROJECT_RE.fullmatch(project or ""):$/    if False:  # MUTATED/'

# 354: G-AUD-COST: the header name is matched case-insensitively
test_mutation 354 "character-cost header case-insensitive" \
    "hfvg/providers/elevenlabs.py" \
    "tests/test_audio_cost.py::test_character_cost_header_parsing" \
    sed -i 's/^        if str(k).lower() == CHARACTER_COST_HEADER:$/        if str(k) == CHARACTER_COST_HEADER:  # MUTATED/'

# 355: G-AUD-COST: the reservation is the larger of the API estimate and the credit upper bound
test_mutation 355 "reservation upper bound" \
    "hfvg/providers/elevenlabs.py" \
    "tests/test_audio_cost.py::test_reservation_is_the_documented_upper_bound" \
    sed -i 's/^    return max(estimate_usd_micros(job_type, params),$/    return min(estimate_usd_micros(job_type, params),  # MUTATED/'

# 356: G-AUD-COST: the job row exists (reserved) during the provider call
test_mutation 356 "job row recorded before the call" \
    "hfvg/activities/audio.py" \
    "tests/test_audio_cost.py::test_job_row_is_reserved_during_the_provider_call" \
    sed -i '/^    if not await ledger\.record_job(episode_id, job_id, asset_id, model, "final", line, usd_micros, user_id=user_id):$/,/^        await ledger\.reopen_released_job(job_id).*$/{d;}'

# 357: G-AUD-COST: ELEVENLABS_USD_PER_CREDIT fails closed on zero/negative
test_mutation 357 "usd per credit fails closed" \
    "hfvg/providers/elevenlabs.py" \
    "tests/test_audio_cost.py::test_usd_per_credit_is_configurable_and_fails_closed" \
    sed -i 's/^    if not math.isfinite(rate) or rate <= 0:$/    if not math.isfinite(rate):  # MUTATED/'

# 358: G-AUD-COST: a bad rate is a non-retryable refusal before any ledger row
test_mutation 358 "bad rate refused non-retryable" \
    "hfvg/activities/audio.py" \
    "tests/test_audio_cost.py::test_bad_rate_refused_before_any_ledger_row" \
    sed -i '/^def _reservation/,/^$/s/^    except ValueError as e:$/    except ZeroDivisionError as e:  # MUTATED/'

# 359: G-AUD-COST: credits convert to micro-dollars rounding up
test_mutation 359 "credits to usd rounds up" \
    "hfvg/providers/elevenlabs.py" \
    "tests/test_audio_cost.py::test_credits_to_usd_micros_rounds_up" \
    sed -i 's/math.ceil(credits \* usd_per_credit() \* 1_000_000 - 1e-9)/int(credits * usd_per_credit() * 1_000_000)/'

# 360: G-AUD-COST: the default rate is the highest paid-plan rate (never under-reserves)
test_mutation 360 "default usd per credit" \
    "hfvg/providers/elevenlabs.py" \
    "tests/test_audio_cost.py::test_default_usd_per_credit_is_the_highest_paid_plan_rate" \
    sed -i 's/^DEFAULT_USD_PER_CREDIT = "0.0002"$/DEFAULT_USD_PER_CREDIT = "0.0001"  # MUTATED/'

# 361: G-AUD-COST: an actual above the reservation is flagged, never hidden
test_mutation 361 "over-reservation flagged" \
    "hfvg/activities/audio.py" \
    "tests/test_audio_cost.py::test_header_above_the_reservation_is_committed_honestly" \
    sed -i 's/^    over = actual > usd_micros$/    over = False  # MUTATED/'

# 362: G-CI-1: the shard coverage check fails when a declared id never ran
test_mutation 362 "coverage check catches a dropped id" \
    "scripts/redgreen_coverage.py" \
    "tests/test_redgreen_coverage.py::test_dropped_mutation_fails" \
    sed -i 's/^    if missing:$/    if False:  # MUTATED/'

# 363: G-CI-2: a rejected child records its own terminal status (late still_complete write race)
test_mutation 363 "rejected child records 'rejected' after a late still_complete write" \
    "hfvg/workflows/shot.py" \
    "tests/test_gate_correctness_round1.py::TestPerShotG2Decisions::test_rejected_status_survives_a_late_still_complete_write" \
    sed -i 's/^                    "rejected",$/                    "still_complete",  # MUTATED/'

# 364: G-CI-1: an INVALID id fails the shard (not only FAIL)
test_mutation 364 "redgreen summary fails a shard with INVALID ids" \
    "scripts/redgreen.sh" \
    "tests/test_redgreen_coverage.py::test_shard_summary_fails_on_invalid_ids" \
    sed -i 's/^    if \[ \$FAIL_COUNT -eq 0 \] \&\& \[ \$INVALID_COUNT -eq 0 \]; then$/    if [ $FAIL_COUNT -eq 0 ]; then  # MUTATED/'

# ---------------------------------------------------------------- Round 7 (PR #21)
# 365: B1: a pre-approved start still skips the still submit / spend
test_mutation 365 "pre-approved still skips the still spend" \
    "hfvg/workflows/shot.py" \
    "tests/test_round7_pre_approved.py::TestPreApprovedStills::test_two_of_four_pre_approved_full_lifecycle_and_clip_retry" \
    sed -i 's/^        if pre_approved:$/        if False:  # MUTATED/'

# 366: B2: HFVG_GATE_POLICY is searched first
test_mutation 366 "gate policy env var wins" \
    "hfvg/gates.py" \
    "tests/test_round7_gate_policy.py::test_hfvg_gate_policy_wins_over_run_dir_and_examples" \
    sed -i 's/^            paths.append(("HFVG_GATE_POLICY", Path(env_path)))$/            pass  # MUTATED/'

# 367: B3: a policy without owner_approval_points fails loudly (no silent empty default)
test_mutation 367 "owner approval points required" \
    "hfvg/gates.py" \
    "tests/test_round7_gate_policy.py::test_missing_owner_approval_points_fails_loudly" \
    sed -i -e 's/^        if legacy is None:$/        if False:  # MUTATED/' -e 's/^        value = data\[legacy\]$/        value = data.get(legacy, [])  # MUTATED/'

# 368: B4: G1 shows the per-call dry estimate the dry submits reserve (pre-approved: no still)
test_mutation 368 "G1 real per-call estimates (pre-approved still not priced)" \
    "hfvg/estimates.py" \
    "tests/test_round7_estimates.py::test_dry_g1_total_equals_the_dry_reservations_made" \
    sed -i 's/^        "start_still": not pre_approved,$/        "start_still": True,  # MUTATED/'

# 369: B5: the moderation lint runs before every live still submit (hard rule refuses)
test_mutation 369 "moderation lint before live still submit" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_round7_moderation_lint.py::test_live_hard_violation_refuses_before_estimate_reserve_and_submit" \
    sed -i 's/^    lint_record = moderation_lint.evaluate(shot_id, prompt, shot_meta, kind="still", refs=refs, live=True,$/    lint_record = moderation_lint.evaluate(shot_id, prompt, shot_meta, kind="still", refs=refs, live=False,  # MUTATED/'

# 370: B6: every declared code default is allowed by model_caps
test_mutation 370 "ref resolution default validated against model_caps" \
    "hfvg/defaults.py" \
    "tests/test_round7_code_defaults.py::test_declared_defaults_are_allowed_by_model_caps" \
    sed -i 's/^REF_RESOLUTION = "1080p"$/REF_RESOLUTION = "2k"  # MUTATED/'

# 371: B7: dry VO stand-ins follow the planned text length
test_mutation 371 "dry mode VO length from the plan" \
    "hfvg/activities/audio.py" \
    "tests/test_round7_audio_dry.py::test_dry_delivery_is_measured_on_a_planned_length_stand_in" \
    sed -i 's/^            await _stand_in(out, dry_vo_seconds(script), 440)$/            await _stand_in(out, 2.0, 440)  # MUTATED/'

# 372: B8: live preflight refuses a missing / stale manual balance
test_mutation 372 "balance freshness in live preflight" \
    "hfvg/activities/preflight.py" \
    "tests/test_round7_balance.py::test_live_preflight_refuses_missing_or_stale_balance" \
    sed -i 's/^        if not fresh\["ok"\]:$/        if False:  # MUTATED/'

# 373: trims: trim_head_s maps onto trim_in
test_mutation 373 "trim head maps onto trim_in" \
    "hfvg/shot_data.py" \
    "tests/test_round7_trims.py::test_head_and_tail_map_onto_the_trim_window" \
    sed -i 's/^        trim_in, trim_out = head, float(duration) - tail$/        trim_in, trim_out = 0.0, float(duration) - tail  # MUTATED/'

# 374: B1 old bug: pre-approved / anchor shots are launched (animated), not skipped
test_mutation 374 "pre-approved shots are launched for a clip" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_round7_pre_approved.py::TestPreApprovedStills::test_two_of_four_pre_approved_full_lifecycle_and_clip_retry" \
    sed -i 's/^            shots_to_generate = list(shots)$/            shots_to_generate = [s for s in shots if s["shot_id"] not in self.pre_approved_stills]  # MUTATED/'

# 375: B1 old bug: clip-only retry of a pre-approved shot is allowed
test_mutation 375 "clip-only retry of a pre-approved shot" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_round7_pre_approved.py::TestPreApprovedStills::test_two_of_four_pre_approved_full_lifecycle_and_clip_retry" \
    sed -i 's/^        if shot_id in self.pending_clip_retries:$/        if shot_id in self.pre_approved_stills or shot_id in self.pending_clip_retries:  # MUTATED/'

# 376: B1: pre_approved_still_of resolves to the shot's pre-approved still (continuity ref)
test_mutation 376 "pre-approved still usable as a continuity ref" \
    "hfvg/shot_data.py" \
    "tests/test_round7_pre_approved.py::test_pre_approved_still_of_requires_a_pre_approved_shot" \
    sed -i 's/^                ref_path = pre_approved_paths\[of\]$/                ref_path = ""  # MUTATED/'

# 377: B5: playbook rules are advisory unless configured hard
test_mutation 377 "moderation lint advisory by default" \
    "hfvg/moderation_lint.py" \
    "tests/test_round7_moderation_lint.py::test_missing_no_duck_phrase_is_advisory_by_default_even_live" \
    sed -i 's/^    rules = {name: {"violations": msgs, "hard": name in hard} for name, msgs in found.items()}$/    rules = {name: {"violations": msgs, "hard": True} for name, msgs in found.items()}  # MUTATED/'

# 378: B5: the moderation lint runs before every live clip submit
test_mutation 378 "moderation lint before live clip submit" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_round7_moderation_lint.py::test_live_hard_violation_refuses_before_estimate_reserve_and_submit" \
    sed -i 's/^        shot_id, prompt, shot_meta, kind="clip", model=route.model, tags=tags, live=use_live,$/        shot_id, prompt, shot_meta, kind="clip", model=route.model, tags=tags, live=False,  # MUTATED/'

# 379: B6: the source scan catches an undeclared literal default
test_mutation 379 "code default scan catches an undeclared resolution" \
    "hfvg/workflows/shot.py" \
    "tests/test_round7_code_defaults.py::test_every_literal_default_in_code_is_a_declared_value" \
    sed -i '0,/^                resolution = params.get("resolution", "1k")$/s//                resolution = params.get("resolution", "4k")  # MUTATED/'

# 380: B8: the stale-balance rule
test_mutation 380 "stale balance is not fresh" \
    "hfvg/budget.py" \
    "tests/test_round7_balance.py::test_freshness_rules" \
    sed -i 's/^    if age > max_age:$/    if False:  # MUTATED/'

# 381: B8: a live reservation refuses a missing / stale balance
test_mutation 381 "live reserve requires a fresh balance" \
    "hfvg/budget.py" \
    "tests/test_round7_balance.py::test_live_reserve_refuses_a_stale_balance_dry_does_not" \
    sed -i 's/^                    if not fresh\["ok"\]:$/                    if False:  # MUTATED/'

# 382: trims: head + tail must be shorter than the clip
test_mutation 382 "trim longer than the clip refused" \
    "hfvg/shot_data.py" \
    "tests/test_round7_trims.py::test_invalid_trims_fail_loudly" \
    sed -i 's/^        if head + tail >= duration:$/        if False:  # MUTATED/'

# 383: trims reach the assembly (pre-approved shots included)
test_mutation 383 "trims applied in assembly" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_round7_pre_approved.py::TestPreApprovedStills::test_two_of_four_pre_approved_full_lifecycle_and_clip_retry" \
    sed -i 's/"trim_in": float(override.get("trim_in", trim.get("in", 0.0))),/"trim_in": 0.0,  # MUTATED/'

# 384: QC constraints: no checker -> NEEDS_REVIEW (fail closed, never a silent pass)
test_mutation 384 "qc_fail_if without checker needs review" \
    "hfvg/qc/clip_constraints.py" \
    "tests/test_round7_qc_constraints.py::test_no_checker_is_needs_review_for_every_declared_constraint" \
    sed -i '0,/^            rows.append({"constraint": c, "status": NEEDS_REVIEW,$/s//            rows.append({"constraint": c, "status": PASS,  # MUTATED/'

# 385: QC constraints: a violated constraint fails the clip (no auto reroll)
test_mutation 385 "qc_fail_if violation fails the clip" \
    "hfvg/activities/qc.py" \
    "tests/test_round7_qc_constraints.py::test_live_clip_violated_constraint_fails_and_clean_clip_passes" \
    sed -i 's/^                if checked\["status"\] == CONSTRAINT_FAIL:$/                if False:  # MUTATED/'

# 386: QC constraints: qc_fail_if reaches the clip review of every clip
test_mutation 386 "qc_fail_if passed to the clip QC" \
    "hfvg/workflows/shot.py" \
    "tests/test_round7_pre_approved.py::TestPreApprovedStills::test_two_of_four_pre_approved_full_lifecycle_and_clip_retry" \
    sed -i 's/^                if shot_plan.get("qc_fail_if"):$/                if False:  # MUTATED/'

# 387: continuity: unlisted checks are advisory (WATCH), listed checks are hard
test_mutation 387 "continuity hard vs advisory split" \
    "hfvg/qc/continuity.py" \
    "tests/test_round7_qc_constraints.py::TestContinuityHardVsAdvisory::test_hard_size_fail_blocks_advisory_order_fail_only_watches" \
    sed -i 's/^    rows = \[{\*\*r, "hard": r\["check"\] in hard} for r in results\]$/    rows = [{**r, "hard": True} for r in results]  # MUTATED/'

# 388: continuity: a hard check nothing could verify is NEEDS_REVIEW
test_mutation 388 "unverified hard continuity check needs review" \
    "hfvg/activities/qc.py" \
    "tests/test_round7_qc_constraints.py::TestContinuityHardVsAdvisory::test_hard_check_without_checker_needs_review" \
    sed -i '/for c in continuity\["hard_review"\]/s/^    reviews += .*$/    pass  # MUTATED/'

# 389: continuity_hard_checks reaches the assembly QC
test_mutation 389 "continuity_hard_checks passed to assembly QC" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_round7_pre_approved.py::TestPreApprovedStills::test_two_of_four_pre_approved_full_lifecycle_and_clip_retry" \
    sed -i 's/^                hard_checks = ((self.parsed_beatmap or {}).get("episode_options") or {}).get("continuity_hard_checks")$/                hard_checks = None  # MUTATED/'

# 390: the G2 still route serves episode outputs only
test_mutation 390 "still route containment" \
    "api/main.py" \
    "tests/test_round7_still_route.py::test_still_route_serves_episode_outputs_only_behind_auth" \
    sed -i 's/^    inside = path.is_relative_to(root) or path.is_relative_to(dry_root)$/    inside = True  # MUTATED/'

test_mutation 391 "dry placeholder stills served at G2" \
    "api/main.py" \
    "tests/test_round7_still_route.py::test_still_route_serves_dry_placeholder_stills_from_the_run_dir" \
    sed -i 's/^    inside = path.is_relative_to(root) or path.is_relative_to(dry_root)$/    inside = path.is_relative_to(root)  # MUTATED/'

# 392: balance preflight gate blocks when balance < estimate + reserve
test_mutation 392 "balance preflight gate enforces sufficiency" \
    "hfvg/balance_monitor.py" \
    "tests/test_balance_monitor.py::test_preflight_balance_blocks_insufficient_known_balance" \
    sed -i 's/^        if balance.balance_usd < required:$/        if False:  # MUTATED: balance check bypassed/'

# 393: ElevenLabsError with permanent=True is non-retryable
test_mutation 393 "permanent ElevenLabs errors are non-retryable" \
    "hfvg/activities/audio.py" \
    "tests/test_audio.py::test_elevenlabs_permanent_error_is_non_retryable" \
    sed -i 's/^        if isinstance(e, ElevenLabsError) and e.permanent:$/        if isinstance(e, ElevenLabsError) and False:  # MUTATED: permanent errors now retryable/'

# 394: stale balance check warns when age > max_age_hours
test_mutation 394 "stale balance check warns on stale data" \
    "hfvg/balance_monitor.py" \
    "tests/test_balance_monitor.py::test_preflight_balance_warns_on_stale_higgsfield_balance" \
    sed -i 's/^        if provider == "higgsfield":$/        if False:  # MUTATED: stale balance check bypassed/' 

# 395: alert deduplication suppresses duplicate alerts
test_mutation 395 "alert deduplication prevents spam" \
    "hfvg/balance_notifier.py" \
    "tests/test_balance_notifier.py::test_alert_deduplication_suppresses_recent_duplicates" \
    sed -i 's/^        if await self._is_recent_duplicate(dedupe_key):$/        if False:  # MUTATED: alert deduplication bypassed/'

# 396: InsufficientBalance workflow pause (status set) - first still handler
test_mutation 396 "InsufficientBalance pause sets status" \
    "hfvg/workflows/shot.py" \
    "tests/test_insufficient_balance_pause_resume.py::test_insufficient_balance_pause_resume" \
    sed -i '/elif e.cause and isinstance(e.cause, ApplicationError) and e.cause.type == "InsufficientBalance":/,/self.balance_resumed = False/{s/self.status = "paused_insufficient_balance"/self.status = "running"  # MUTATED/;}'  

# 397: 403 body match distinguishes balance from auth errors
test_mutation 397 "403 body match requires insufficient balance text" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_403_handling.py::test_403_auth_error_not_treated_as_insufficient_balance" \
    sed -i 's/if e.response.status_code == 403 and "insufficient balance" in e.response.text.lower():/if e.response.status_code == 403:  # MUTATED: accept any 403/'

# 398: provider-scoped balance preflight (check right provider)
test_mutation 398 "balance preflight checks the provider being used" \
    "hfvg/balance_monitor.py" \
    "tests/test_balance_monitor.py::test_preflight_balance_ignores_other_providers" \
    sed -i 's/balance = await self._check_single_provider_balance(provider)/balance = await self._check_single_provider_balance("elevenlabs")  # MUTATED: wrong provider/'

# 399: notifier dedupe key includes episode and job
test_mutation 399 "notifier dedupe key scoped to episode and job" \
    "hfvg/balance_notifier.py" \
    "tests/test_balance_notifier.py::test_alert_deduplication_scoped_to_episode_and_shot" \
    sed -i 's/key_data = f"{self.alert_type}:{self.subject}:{episode}:{job}"/key_data = f"{self.alert_type}:{self.subject}"  # MUTATED: no episode\/job scope/'

# 400: balance status only counts Higgsfield spend (excludes el_* ElevenLabs lines)
test_mutation 400 "balance status excludes ElevenLabs lines" \
    "hfvg/budget.py" \
    "tests/test_budget.py::test_balance_status_excludes_elevenlabs_spend_with_100k_micros_higgsfield" \
    sed -i "s/AND bl.line_name NOT LIKE 'el|_%' ESCAPE '|'/AND TRUE  -- MUTATED: include all lines/"

# 401: GAP-32 recompose headcount query  
test_mutation 401 "recompose_still_plans query exists" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_gap32_recompose_meta.py::test_recompose_still_plans_query" \
    sed -i '$!N;s/@workflow\.query\n    def recompose_still_plans/# @workflow.query  # MUTATED\n    def recompose_still_plans/;P;D' 

# 402: GAP-33 edit fps conform
test_mutation 402 "edit fps conform matches generated clips" \
    "hfvg/edit_plan.py" \
    "tests/test_gap33_edit_fps_conform.py::test_edit_fps_defaults_to_30" \
    sed -i 's/return EDIT_FPS$/return 24  # MUTATED: wrong default/'

# 403: GAP-34 bed dips validation
test_mutation 403 "bed dips window validation" \
    "hfvg/audio_mix.py" \
    "tests/test_gap34_35_bed_dips_subtitle_dur.py::test_validate_bed_dips_rejects_empty_window" \
    sed -i 's/if b <= a:/if False:  # MUTATED: allow empty windows/'

# 404: GAP-35 subtitle duration per line
test_mutation 404 "subtitle duration respects per-line overrides" \
    "hfvg/audio_mix.py" \
    "tests/test_gap34_35_bed_dips_subtitle_dur.py::test_normalize_plan_with_subtitle_dur" \
    sed -i '/"subtitle_dur": None if ln.get("subtitle_dur") is None/{N;s/"subtitle_dur": None if ln.get("subtitle_dur") is None\n            else _num(ln\["subtitle_dur"\].*/"subtitle_dur": None,  # MUTATED: always None/;}'

# 405: GAP-36 Kling reserve floor opt-in
test_mutation 405 "Kling reserve floor requires explicit opt-in" \
    "hfvg/providers/kling_video.py" \
    "tests/test_gap36_kling_reserve_floor.py::test_kling_reserve_usd_micros_uses_live_when_floor_disabled" \
    sed -i 's/if not kling_list_floor_enabled():/if False:  # MUTATED: always apply floor/'

# 406: GAP-37 unique recompose job IDs
test_mutation 406 "recompose job IDs must be unique" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_gap37_unique_recompose_job_ids.py::test_refuse_committed_job_id_refuses_committed" \
    sed -i 's/if row and row\[0\] == "committed":/if False and row and row[0] == "committed":  # MUTATED: allow duplicates/'

# 407: GAP-38 codec guard heartbeat
test_mutation 407 "codec guard sends heartbeat during encode" \
    "hfvg/audio_mix.py" \
    "tests/test_gap38_codec_guard_heartbeat.py::test_codec_guard_heartbeats_on_initial_pass" \
    sed -i '0,/beat({"stage": "codec_tp_guard"/s//pass  # MUTATED: no heartbeat; beat({"stage": "codec_tp_guard"/'

# 408: GAP-39 recompose grant max 2 limit enforced
test_mutation 408 "recompose grant limited to MAX_RECOMPOSE_GRANTS_PER_SHOT" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_gap39_recompose_grant.py::test_grant_recompose_problem_max_grants_reached" \
    sed -i 's/if int(self.recompose_grants.get(shot_id, 0)) >= self.MAX_RECOMPOSE_GRANTS_PER_SHOT:/if False:  # MUTATED: no grant limit/'

# 409-429: hosted data paths (worker cwd /app, API cwd /app/api, DATA_DIR=/data, EPISODES_DIR=/data/episodes).
# Each mutation reintroduces a cwd-relative data/... path or breaks the hfvg/paths.py resolution order.
# 409: preflight reads the episode inputs from EPISODES_DIR
test_mutation 409 "preflight reads the episode from EPISODES_DIR" \
    "hfvg/activities/preflight.py" \
    "tests/test_hosted_data_paths.py::test_preflight_reads_the_episode_from_episodes_dir" \
    sed -i 's|base_path = episode_dir(episode_id)$|base_path = Path(f"data/episodes/{episode_id}")  # MUTATED: cwd-relative|'

# 410: saved assets land where the API serves them (DATA_DIR/episodes/<ep>/outputs/<shot>)
test_mutation 410 "saved assets land under DATA_DIR outputs" \
    "hfvg/activities/save_assets.py" \
    "tests/test_hosted_data_paths.py::test_save_asset_lands_in_the_data_dir_outputs_the_api_reads" \
    sed -i 's|output_dir = outputs_dir(episode_id, shot_id)$|output_dir = Path(f"data/episodes/{episode_id}/outputs/{shot_id}")  # MUTATED: cwd-relative|'

# 411: mute edit reads the GAP-76 shot metadata from EPISODES_DIR/<ep>/shots.json
test_mutation 411 "mute edit reads shots.json from EPISODES_DIR" \
    "hfvg/activities/media.py" \
    "tests/test_hosted_data_paths.py::test_mute_edit_reads_shot_metadata_from_episodes_dir" \
    sed -i 's|_sj = json.loads(shots_json_path(episode_id).read_text(encoding="utf-8"))$|_sj = json.loads(Path(f"data/episodes/{episode_id}/shots.json").read_text(encoding="utf-8"))  # MUTATED: cwd-relative|'

# 412: dry-run ref generation scratch lives under DATA_DIR/dry_run_outputs
test_mutation 412 "ref generation dry-run scratch under DATA_DIR" \
    "hfvg/activities/ref_generation.py" \
    "tests/test_hosted_data_paths.py::test_ref_generation_dry_run_scratch_is_under_data_dir" \
    sed -i '/^async def generate_ref_activity(/,/^async def load_refs_to_generate_activity(/ s|scratch_dir = dry_run_outputs_dir() / workflow_id / "refs"$|scratch_dir = Path(f"data/dry_run_outputs/{workflow_id}/refs")  # MUTATED: cwd-relative|'

# 413: dry-run ref edit scratch lives under DATA_DIR/dry_run_outputs
test_mutation 413 "ref edit dry-run scratch under DATA_DIR" \
    "hfvg/activities/ref_generation.py" \
    "tests/test_hosted_data_paths.py::test_ref_generation_dry_run_scratch_is_under_data_dir" \
    sed -i '/^async def generate_ref_edit_activity(/,$ s|scratch_dir = dry_run_outputs_dir() / workflow_id / "refs"$|scratch_dir = Path(f"data/dry_run_outputs/{workflow_id}/refs")  # MUTATED: cwd-relative|'

# 414: reconcile lands late assets under EPISODES_DIR when HFVG_EPISODES_DIR is unset
test_mutation 414 "reconcile output root honours EPISODES_DIR" \
    "hfvg/activities/reconcile.py" \
    "tests/test_hosted_data_paths.py::test_reconcile_lands_late_assets_under_episodes_dir" \
    sed -i 's|return Path(override) if override else episodes_dir()$|return Path(override) if override else Path("data/episodes")  # MUTATED: EPISODES_DIR ignored|'

# 415: HFVG_EPISODES_DIR still overrides the reconcile output root
test_mutation 415 "reconcile HFVG_EPISODES_DIR override wins" \
    "hfvg/activities/reconcile.py" \
    "tests/test_hosted_data_paths.py::test_reconcile_lands_late_assets_under_episodes_dir" \
    sed -i 's|return Path(override) if override else episodes_dir()$|return episodes_dir()  # MUTATED: override ignored|'

# 416: dry-run placeholder stills from poll_job_status land under DATA_DIR/dry_run_outputs
test_mutation 416 "poll_job_status dry-run placeholder under DATA_DIR" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_hosted_data_paths.py::test_stills_written_by_the_worker_are_served_by_the_api_from_another_cwd" \
    sed -i '/^async def poll_job_status(/,/^async def commit_job_credits(/ s|output_dir = dry_run_outputs_dir()$|output_dir = Path("./data/dry_run_outputs")  # MUTATED: cwd-relative|'

# 417: await_job_enforced dry-run placeholder dir (static guard)
test_mutation 417 "await_job_enforced dry-run placeholder not hardcoded" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_no_hardcoded_data_paths.py::test_no_hardcoded_episode_or_dry_run_paths_outside_the_helper" \
    sed -i '/^async def await_job_enforced(/,$ s|output_dir = dry_run_outputs_dir()$|output_dir = Path("./data/dry_run_outputs")  # MUTATED: cwd-relative|'

# 418: the API (cwd /app/api) serves dry-run placeholder stills from DATA_DIR/dry_run_outputs
test_mutation 418 "API still preview dry-run root from DATA_DIR" \
    "api/main.py" \
    "tests/test_hosted_data_paths.py::test_stills_written_by_the_worker_are_served_by_the_api_from_another_cwd" \
    sed -i 's|dry_root = paths.dry_run_outputs_dir().resolve()$|dry_root = Path("./data/dry_run_outputs").resolve()  # MUTATED: cwd-relative|'

# 419: the API (cwd /app/api) serves saved stills from DATA_DIR/episodes/<ep>/outputs/<shot>
test_mutation 419 "API still preview outputs root from DATA_DIR" \
    "api/main.py" \
    "tests/test_hosted_data_paths.py::test_stills_written_by_the_worker_are_served_by_the_api_from_another_cwd" \
    sed -i 's|root = paths.outputs_dir(episode_id, shot_id).resolve()$|root = (Path("./data/episodes") / episode_id / "outputs" / shot_id).resolve()  # MUTATED: cwd-relative|'

# 420: run reports are written under DATA_DIR/reports
test_mutation 420 "run report saved under DATA_DIR" \
    "hfvg/activities/run_report.py" \
    "tests/test_hosted_data_paths.py::test_run_report_and_story_shape_cache_live_under_data_dir" \
    sed -i 's|output_dir = data_dir() / "reports"$|output_dir = "./data/reports"  # MUTATED: cwd-relative|'

# 421: the story shape cache lives under DATA_DIR
test_mutation 421 "story shape cache under DATA_DIR" \
    "hfvg/activities/story_shaping.py" \
    "tests/test_hosted_data_paths.py::test_run_report_and_story_shape_cache_live_under_data_dir" \
    sed -i 's|cache_dir = data_dir()$|cache_dir = Path("./data")  # MUTATED: cwd-relative|'

# 422: data_dir() honours DATA_DIR
test_mutation 422 "data_dir honours DATA_DIR" \
    "hfvg/paths.py" \
    "tests/test_paths.py::test_episodes_dir_falls_back_to_data_dir" \
    sed -i 's|return _env_path("DATA_DIR") or Path("data")$|return Path("data")  # MUTATED: DATA_DIR ignored|'

# 423: episodes_dir() honours EPISODES_DIR (the production bug)
test_mutation 423 "episodes_dir honours EPISODES_DIR" \
    "hfvg/paths.py" \
    "tests/test_paths.py::test_episodes_dir_wins_for_inputs_and_outputs_stay_under_data_dir" \
    sed -i 's|return _env_path("EPISODES_DIR") or data_dir() / "episodes"$|return data_dir() / "episodes"  # MUTATED: EPISODES_DIR ignored|'

# 424: episodes_dir() falls back to DATA_DIR/episodes
test_mutation 424 "episodes_dir falls back to DATA_DIR/episodes" \
    "hfvg/paths.py" \
    "tests/test_paths.py::test_episodes_dir_falls_back_to_data_dir" \
    sed -i 's|return _env_path("EPISODES_DIR") or data_dir() / "episodes"$|return _env_path("EPISODES_DIR") or Path("data") / "episodes"  # MUTATED: no DATA_DIR fallback|'

# 425: outputs stay under DATA_DIR even when EPISODES_DIR points elsewhere
test_mutation 425 "outputs_dir stays under DATA_DIR" \
    "hfvg/paths.py" \
    "tests/test_paths.py::test_episodes_dir_wins_for_inputs_and_outputs_stay_under_data_dir" \
    sed -i 's|root = data_dir() / "episodes" / episode_id / "outputs"$|root = episodes_dir() / episode_id / "outputs"  # MUTATED: outputs follow EPISODES_DIR|'

# 426: dry-run outputs live under DATA_DIR
test_mutation 426 "dry_run_outputs_dir under DATA_DIR" \
    "hfvg/paths.py" \
    "tests/test_paths.py::test_episodes_dir_wins_for_inputs_and_outputs_stay_under_data_dir" \
    sed -i 's|return data_dir() / "dry_run_outputs"$|return Path("data") / "dry_run_outputs"  # MUTATED: DATA_DIR ignored|'

# 427: a blank DATA_DIR / EPISODES_DIR means unset
test_mutation 427 "blank path env values mean unset" \
    "hfvg/paths.py" \
    "tests/test_paths.py::test_blank_values_mean_unset" \
    sed -i 's|value = os.getenv(name, "").strip()$|value = os.getenv(name, "")  # MUTATED: blank not unset|'

# 428: shots.json default path resolves under EPISODES_DIR
test_mutation 428 "shots_json_path default under EPISODES_DIR" \
    "hfvg/shot_data.py" \
    "tests/test_hosted_data_paths.py::test_mute_edit_reads_shot_metadata_from_episodes_dir" \
    sed -i 's|return episode_dir(episode_id) / "shots.json"$|return Path(f"data/episodes/{episode_id}/shots.json")  # MUTATED: cwd-relative|'

# 429: EPISODES_DIR / DATA_DIR are read only by hfvg/paths.py (static guard)
test_mutation 429 "audio_mix episodes root via hfvg.paths" \
    "hfvg/audio_mix.py" \
    "tests/test_no_hardcoded_data_paths.py::test_episodes_and_data_dir_env_vars_are_read_only_by_the_helper" \
    sed -i '/^def episodes_root() -> Path:$/{n;s|return episodes_dir()$|return Path(os.getenv("EPISODES_DIR") or "./data/episodes")  # MUTATED: own env read|;}'

# 430: a per-episode prompt kit with no "lint" section gets the built-in default profile
test_mutation 430 "kit without a lint section uses the default lint profile" \
    "hfvg/prompt_lint.py" \
    "tests/test_default_prompt_lint.py::test_freeform_draft_kit_and_shots_pass_the_default_profile_with_zero_hits" \
    sed -i 's/^    if "lint" not in data and override:$/    if "lint" not in data:  # MUTATED/'

# 431: the default profile refuses content-policy hard-stop terms before any spend
test_mutation 431 "default lint profile refuses hard-stop terms" \
    "hfvg/prompt_lint.py" \
    "tests/test_default_prompt_lint.py::test_live_still_with_a_hard_stop_term_is_refused_before_any_spend" \
    sed -i 's/^        for term in hard:$/        for term in ():  # MUTATED/'

# 432: the default profile refuses what the live still precheck refuses (substrings)
test_mutation 432 "default lint profile refuses the precheck banned words" \
    "hfvg/prompt_lint.py" \
    "tests/test_default_prompt_lint.py::test_default_profile_refuses_exactly_what_the_live_still_precheck_refuses[explicitly]" \
    sed -i 's/^        for word in precheck_banned_words(prompt):$/        for word in ():  # MUTATED/'

# 433: a "lint" value that is neither an object nor "default" fails closed
test_mutation 433 "unknown lint value fails closed" \
    "hfvg/prompt_lint.py" \
    "tests/test_default_prompt_lint.py::test_any_other_lint_value_fails_closed_before_spend[strict]" \
    sed -i 's/^    if "lint" in data and data\["lint"\] != DEFAULT_LINT_PROFILE:$/    if False:  # MUTATED/'

# 434: the default profile leaves the series bare-"waves" rule off
test_mutation 434 "default lint profile has no bare-waves rule" \
    "hfvg/prompt_lint.py" \
    "tests/test_default_prompt_lint.py::test_default_profile_requires_no_series_clauses" \
    sed -i 's/^\(    if \)rules\.forbid_bare_waves and \(.*\)$/\1\2  # MUTATED/'

# 435: the live episode preflight refuses a lint kit the paid submits cannot load
test_mutation 435 "live preflight refuses a broken prompt lint kit" \
    "hfvg/activities/preflight.py" \
    "tests/test_prompt_lint_early_detection.py::test_live_preflight_refuses_a_lint_kit_that_cannot_load[unknown-lint-value]" \
    sed -i 's/^                problems.extend(lint_kit_problems(episode_id))$/                pass  # MUTATED/'

# 436: the G1 plan shows what the prompt lint gate will decide
test_mutation 436 "G1 plan carries the prompt lint preview" \
    "hfvg/activities/g1_plan.py" \
    "tests/test_prompt_lint_early_detection.py::test_g1_plan_shows_the_default_profile_and_what_it_will_refuse" \
    sed -i 's/^    preflight_fields\["prompt_lint"\] = _prompt_lint_preview(episode_id, shots, pre_approved)$/    pass  # MUTATED/'

# 437: like the submit gate, the G1 lint preview skips the still of a pre-approved shot
test_mutation 437 "G1 prompt lint preview skips pre-approved stills" \
    "hfvg/activities/g1_plan.py" \
    "tests/test_prompt_lint_early_detection.py::test_g1_plan_shows_the_default_profile_and_what_it_will_refuse" \
    sed -i 's/^\(    plans = .*"pre_approved_still": \)s\["shot_id"\] in pre_approved\(} for s in shots}\)$/\1False\2  # MUTATED/'

# 438: POST /api/episodes refuses a live start while the lint kit cannot load
test_mutation 438 "live start refused for a broken prompt lint kit" \
    "api/main.py" \
    "tests/test_prompt_lint_early_detection.py::test_live_start_is_refused_while_the_lint_kit_cannot_load[unknown-lint-value]" \
    sed -i 's/^    lint_problems = \[\] if request.dry_run else lint_kit_problems(request.episode_id)$/    lint_problems = []  # MUTATED/'

# 439: start-again of a live run re-checks the lint kit
test_mutation 439 "live start-again refused for a broken prompt lint kit" \
    "api/main.py" \
    "tests/test_prompt_lint_early_detection.py::test_start_again_rechecks_the_lint_kit_of_a_live_run[False]" \
    sed -i 's/^    problems += \[\] if dry_run else lint_kit_problems(episode_id)$/    problems += []  # MUTATED/'

# 440: draft-from-idea kits name the built-in default lint profile (over any model-invented lint)
test_mutation 440 "draft-from-idea prompt kit names the default lint profile" \
    "api/main.py" \
    "tests/test_default_prompt_lint.py::test_drafts_name_the_default_profile_and_pass_every_gate[writer]" \
    sed -i 's/^    prompt_kit_data = {\*\*prompt_kit_data, "aspect_ratio": shot_aspect, "lint": DEFAULT_LINT_PROFILE}$/    prompt_kit_data = {**prompt_kit_data, "aspect_ratio": shot_aspect}  # MUTATED/'

# 441: an activity heartbeats while its ffmpeg child runs (an encode longer than the heartbeat timeout)
test_mutation 441 "mix_and_deliver heartbeats through an encode longer than the heartbeat timeout" \
    "hfvg/subproc.py" \
    "tests/test_subprocess_heartbeat.py::test_mix_and_deliver_heartbeats_through_an_encode_longer_than_the_heartbeat_timeout" \
    sed -i 's/^        out, err = await keep_alive(comm, what)$/        out, err = await comm  # MUTATED/'

# 442: the keep-alive beats at least 4x per heartbeat timeout (the 20 s default outlasts a short one)
test_mutation 442 "keep-alive interval follows the attempt's heartbeat timeout" \
    "hfvg/subproc.py" \
    "tests/test_subprocess_heartbeat.py::test_run_heartbeats_while_the_child_runs" \
    sed -i 's/^        every = min(every, timeout\.total_seconds() \/ 4)$/        pass  # MUTATED/'

# 443: a cancelled delivery (cancel delivered in a heartbeat response) kills its encode
test_mutation 443 "cancelled delivery kills its encode (real Temporal server)" \
    "hfvg/subproc.py" \
    "tests/test_temporal_heartbeat_timeout.py::test_cancelling_a_delivery_kills_its_encode" \
    sed -i 's/^        await _kill(proc)$/        pass  # MUTATED/'

# 444: ...and the child's own children (process group)
test_mutation 444 "cancelled child is killed with its process group" \
    "hfvg/subproc.py" \
    "tests/test_subprocess_heartbeat.py::test_cancel_kills_the_child_and_its_process_group" \
    sed -i 's/^            os\.killpg(proc\.pid, signal\.SIGKILL)$/            pass  # MUTATED/'

# 445: a provider call longer than the heartbeat timeout keeps its attempt (the retry would pay again)
test_mutation 445 "slow TTS call is paid for once (real Temporal server)" \
    "hfvg/activities/audio.py" \
    "tests/test_temporal_heartbeat_timeout.py::test_a_tts_call_longer_than_the_heartbeat_timeout_is_paid_for_once" \
    sed -i 's/^        result = await subproc\.keep_alive(call(), f"{kind} {asset_id} provider call")$/        result = await call()  # MUTATED/'

# 446: a cancelled attempt cancels its RIFE render (so media._run kills the child)
test_mutation 446 "cancelled attempt stops its RIFE render" \
    "hfvg/interp_rife.py" \
    "tests/test_subprocess_heartbeat.py::test_cancelled_rife_render_does_not_outlive_the_attempt" \
    sed -i 's/^        if not task\.done():$/        if False:  # MUTATED/'

# 447: clip motion QC runs ffmpeg off the worker's event loop
test_mutation 447 "clip motion QC keeps the worker's event loop free" \
    "hfvg/activities/qc.py" \
    "tests/test_subprocess_heartbeat.py::test_clip_motion_qc_heartbeats_and_keeps_the_event_loop_free" \
    sed -i 's/^        result = await _run_text(blackdetect_cmd, timeout=60)$/        result = subprocess.run(blackdetect_cmd, capture_output=True, text=True, timeout=60)  # MUTATED/'

# 448: the RIFE frame check (worker thread, hundreds of full-size PNGs) heartbeats while it runs
test_mutation 448 "RIFE frame check heartbeats while it runs" \
    "hfvg/interp_rife.py" \
    "tests/test_subprocess_heartbeat.py::test_rife_retime_heartbeats_through_a_slow_frame_check" \
    sed -i 's/^            await subproc\.keep_alive(asyncio\.to_thread(check_interp_frames, /            await (lambda aw, what: aw)(asyncio.to_thread(check_interp_frames, /'

# 449: a cancel that lands while the child is starting still kills the child and its process group
test_mutation 449 "child cancelled while starting is killed with its process group" \
    "hfvg/subproc.py" \
    "tests/test_subprocess_heartbeat.py::test_cancel_while_the_child_starts_kills_it_and_its_group" \
    sed -i 's/^        return await asyncio\.shield(start)$/        return await start  # MUTATED/'

# 450: the process checks' alive() treats a pid reaped between its open() and read() of
#      /proc/<pid>/stat (ESRCH) as gone instead of raising (444's restored run failed on this in CI)
test_mutation 450 "alive() survives a reap between open and read" \
    "tests/slow_bin.py" \
    "tests/test_slow_bin.py::test_alive_is_false_for_a_process_reaped_between_open_and_read" \
    sed -i 's/^    except (FileNotFoundError, ProcessLookupError, IndexError):$/    except (FileNotFoundError, IndexError):  # MUTATED/'

# 451: alive() treats a pid that is being reaped (state X) as gone, like a zombie
test_mutation 451 "alive() counts a process being reaped as gone" \
    "tests/slow_bin.py" \
    "tests/test_slow_bin.py::test_alive_is_false_for_a_process_being_reaped" \
    sed -i 's/^    return _state(pid) not in (None, "Z", "X")$/    return _state(pid) not in (None, "Z")  # MUTATED/'

# 452: cast reference uploads under the minimum size are refused
test_mutation 452 "cast upload refuses pictures under the minimum size" \
    "hfvg/cast_store.py" \
    "tests/test_cast_api.py::test_bad_uploads_are_refused" \
    sed -i 's/^    if min(width, height) < min_px:$/    if False:  # MUTATED/'

# 453: every cast upload needs the rights attestation (original or owned)
test_mutation 453 "cast upload needs the rights attestation" \
    "hfvg/cast_store.py" \
    "tests/test_cast_api.py::test_an_upload_needs_the_rights_attestation" \
    sed -i 's/^    if rights_value not in RIGHTS_VALUES:$/    if False:  # MUTATED/'

# 454: a picture of a real person needs the likeness-consent attestation
test_mutation 454 "cast upload of a real person needs likeness consent" \
    "hfvg/cast_store.py" \
    "tests/test_cast_api.py::test_an_upload_needs_the_rights_attestation" \
    sed -i 's/^    if real and not consent:$/    if False:  # MUTATED/'

# 455: a locked (approved) character sheet refuses uploads, deletes and sheet steps
test_mutation 455 "locked character sheet cannot be changed" \
    "hfvg/cast_store.py" \
    "tests/test_cast_api.py::test_a_dry_sheet_from_the_description_to_the_lock" \
    sed -i '/^def _require_unlocked(/,/^    return row$/ s/^    if row\["locked"\]:$/    if False:  # MUTATED/'

# 456: a shot without a chosen version stays on the first locked look when an outfit is locked later
test_mutation 456 "shot cast without a version keeps the first locked look" \
    "hfvg/cast_store.py" \
    "tests/test_cast_plan.py::test_a_locked_outfit_is_used_only_where_a_shot_picks_it" \
    sed -i 's/^        return min(locked)$/        return max(locked)  # MUTATED/'

# 457: a locked sheet image changed on disk is detected before the sheet is used
test_mutation 457 "locked sheet image changed on disk is detected" \
    "hfvg/cast_store.py" \
    "tests/test_cast_store.py::test_tampering_with_a_locked_sheet_is_detected" \
    sed -i 's/^        elif hashlib\.sha256(path\.read_bytes())\.hexdigest() != img\["sha256"\]:$/        elif False:  # MUTATED/'

# 458: live plans never use dry-run placeholder sheet images as identity refs
test_mutation 458 "live cast plans skip placeholder images" \
    "hfvg/cast_store.py" \
    "tests/test_cast_plan.py::test_live_plans_never_use_placeholder_images" \
    sed -i 's/^    if live and any(i\.get("placeholder") for i in chosen):$/    if False:  # MUTATED/'

# 459: still prompts of a no_text shot get the no-text constraint
test_mutation 459 "cast prompt injection adds the no-text constraint" \
    "hfvg/cast_prompt.py" \
    "tests/test_cast_prompt.py::test_injection_adds_each_description_and_the_no_text_constraint_once" \
    sed -i 's/^    if no_text_required(shot_meta) and _norm(NO_TEXT_CLAUSE) not in _norm(out):$/    if False:  # MUTATED/'

# 460: still prompts get each in-frame character's description
test_mutation 460 "cast prompt injection adds each character's description" \
    "hfvg/cast_prompt.py" \
    "tests/test_cast_prompt.py::test_injection_adds_each_description_and_the_no_text_constraint_once" \
    sed -i 's/^    missing = \[c for c in cast_entries(shot_meta) if _norm(c\["clause"\]) not in _norm(out)\]$/    missing = []  # MUTATED/'

# 461: the dry still submit injects the cast clauses before the lint, like the live one
test_mutation 461 "dry still submit injects the cast prompt" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_cast_prompt.py::test_the_dry_still_submit_injects_before_the_lint" \
    sed -i 's/^        prompt, _cast = inject_cast_prompt(prompt, shot_meta)$/        _cast = []  # MUTATED/'

# 462: lint rule 13 (cast descriptions and the no-text constraint) is part of the still lint
test_mutation 462 "still lint requires the cast clauses (rule 13)" \
    "hfvg/prompt_lint.py" \
    "tests/test_cast_prompt.py::test_rule_13_is_part_of_the_still_lint_only" \
    sed -i 's/^        problems\.extend(cast_lint_violations(prompt, meta))$/        pass  # MUTATED/'

# 463: cast refs over the still model's max refs merge into a grid sheet
test_mutation 463 "cast refs over the model limit merge into a grid sheet" \
    "hfvg/cast_plan.py" \
    "tests/test_cast_plan.py::test_refs_over_the_models_limit_merge_into_a_grid_sheet" \
    sed -i 's/^    if len(wanted) <= budget:$/    if True:  # MUTATED/'

# 464: a series cast changes only with the series' owner (or an admin)
test_mutation 464 "series cast needs the series owner" \
    "api/cast_routes.py" \
    "tests/test_cast_api.py::test_a_series_cast_needs_the_series_owner" \
    sed -i 's/^    if not is_admin and owner is not None and owner != user_id:$/    if False:  # MUTATED/'

# 465: a sheet request is refused when the fresh estimate is above the approved total
test_mutation 465 "sheet generate refuses an estimate above the approval" \
    "api/cast_routes.py" \
    "tests/test_cast_api.py::test_a_sheet_is_refused_when_the_estimate_is_above_the_approval" \
    sed -i 's/^    if total > approved:$/    if False:  # MUTATED/'

# 466: the sheet activity re-checks the provider estimate against the approval before any spend
test_mutation 466 "sheet image estimate above the approval spends nothing" \
    "hfvg/activities/cast_sheet.py" \
    "tests/test_cast_sheet_activity.py::test_live_estimate_above_the_approval_spends_nothing" \
    sed -i 's/^            if estimated_usd > job\["approved_usd_micros"\]:$/            if False:  # MUTATED/'

# 467: the sheet activity runs the balance gate before any reservation or submit
test_mutation 467 "sheet image balance gate spends nothing" \
    "hfvg/activities/cast_sheet.py" \
    "tests/test_cast_sheet_activity.py::test_live_balance_gate_spends_nothing" \
    sed -i 's/^            if not passed:$/            if False:  # MUTATED/'

# 468: the parse activity plans the cast (lock hashes, composite sheets, SQLite) off the worker's event loop
test_mutation 468 "cast planning runs off the event loop" \
    "hfvg/activities/workflow_support.py" \
    "tests/test_cast_event_loop.py::test_the_parse_activity_plans_the_cast_off_the_event_loop" \
    sed -i 's/^    return await asyncio\.to_thread(_parse_and_plan, beatmap_path, episode_id, require_shot_data)$/    return _parse_and_plan(beatmap_path, episode_id, require_shot_data)  # MUTATED/'

# 469: the G2 reference re-check checks files off the worker's event loop
test_mutation 469 "ref re-check runs off the event loop" \
    "hfvg/activities/workflow_support.py" \
    "tests/test_cast_event_loop.py::test_the_ref_recheck_runs_off_the_event_loop" \
    sed -i 's/^    return await asyncio\.to_thread(_recheck_refs, episode_id, ref_keys_by_shot)$/    return _recheck_refs(episode_id, ref_keys_by_shot)  # MUTATED/'

# 470: a reference picture is normalized (Pillow) off the event loop before its upload
test_mutation 470 "reference normalization runs off the event loop" \
    "hfvg/providers/higgsfield_still.py" \
    "tests/test_cast_event_loop.py::test_a_reference_picture_is_normalized_off_the_event_loop" \
    sed -i 's/^        upload_path = await asyncio\.to_thread(_normalized_reference, image_path)$/        upload_path = _normalized_reference(image_path)  # MUTATED/'

# 471: only whoever may change an episode (its owner, or anyone while it has none) sees its cast
test_mutation 471 "another member does not see an episode's cast" \
    "api/cast_routes.py" \
    "tests/test_cast_api.py::test_another_member_cannot_see_the_cast_and_admins_can_change_it" \
    sed -i 's/^        if owner is None or owner == user_id:$/        if True:  # MUTATED/'

# 472: the episode cast view checks the viewer
test_mutation 472 "episode cast view needs a viewer" \
    "api/cast_routes.py" \
    "tests/test_cast_api.py::test_another_member_cannot_see_the_cast_and_admins_can_change_it" \
    sed -i '/^async def get_episode_cast(/,/^get_episode_cast\.allow_members/ s/^    await _require_viewer(library, authorization, studio_admin_token, CAST_HIDDEN)$/    pass  # MUTATED/'

# 473: one character (versions, sheet jobs, audit) checks the viewer before looking the character up
test_mutation 473 "cast character view needs a viewer" \
    "api/cast_routes.py" \
    "tests/test_cast_api.py::test_a_series_cast_is_seen_by_its_owner_and_the_owners_of_its_episodes" \
    sed -i '/^async def get_cast_character(/,/^get_cast_character\.allow_members/ s/^    await _require_viewer(library, authorization, studio_admin_token, CAST_HIDDEN)$/    pass  # MUTATED/'

# 474: cast pictures and thumbnails only for whoever may see the cast
test_mutation 474 "cast image needs a viewer" \
    "api/cast_routes.py" \
    "tests/test_cast_api.py::test_upload_list_view_and_delete" \
    sed -i 's/^    if library is None or not await _may_see(library, user_id, is_admin):$/    if False:  # MUTATED/'

# 475: a series (with its characters) only for whoever may see it
test_mutation 475 "series view needs a viewer" \
    "api/cast_routes.py" \
    "tests/test_cast_api.py::test_a_series_cast_is_seen_by_its_owner_and_the_owners_of_its_episodes" \
    sed -i 's/^    if not await _may_see_series(series, user_id, is_admin):$/    if False:  # MUTATED/'

# 476: the series list leaves out the series the caller may not see
test_mutation 476 "series list leaves out hidden series" \
    "api/cast_routes.py" \
    "tests/test_cast_api.py::test_a_series_cast_is_seen_by_its_owner_and_the_owners_of_its_episodes" \
    sed -i 's/^        if not await _may_see_series(row, user_id, is_admin):$/        if False:  # MUTATED/'

# 477: linking an episode to a series it may not see answers like a missing series
test_mutation 477 "series link answers 404 for a hidden series" \
    "api/cast_routes.py" \
    "tests/test_cast_api.py::test_a_series_cast_needs_the_series_owner" \
    sed -i '/^        await _require_viewer(("series", request\.series_id), authorization, studio_admin_token,$/,+1d'

# 478: the preflight checks a cast (and names its characters) only for whoever may see it
test_mutation 478 "preflight cast check only for viewers" \
    "api/main.py" \
    "tests/test_cast_api.py::test_the_preflight_checks_a_cast_only_for_those_who_may_see_it" \
    sed -i 's/^    cast_hidden = has_cast and not await cast_routes\.may_see_episode_cast(episode_id, authorization, studio_admin_token)$/    cast_hidden = False  # MUTATED/'

# ---- Creator-first episode page: member reads and who-am-I (docs/AUTHENTICATION.md). Ids 482-499
# sit here, before 479, so they stay clear of the cost dashboard's 500+ after 481.

# 482-485: a member reads the scene pictures' states, the credit line, the episode's stall alerts and
# the model limits that the episode page shows (the app-wide guard refuses them without the flag)
test_mutation 482 "members read shot states" \
    "api/main.py" \
    "tests/test_member_studio_reads.py::test_members_read_the_episode_page_routes" \
    sed -i 's/^get_shot_states\.allow_members = True$/get_shot_states.allow_members = False  # MUTATED/'

test_mutation 483 "members read the credit line" \
    "api/main.py" \
    "tests/test_member_studio_reads.py::test_members_read_the_episode_page_routes" \
    sed -i 's/^get_credit_status\.allow_members = True$/get_credit_status.allow_members = False  # MUTATED/'

test_mutation 484 "members read one episode's stall alerts" \
    "api/main.py" \
    "tests/test_member_studio_reads.py::test_members_read_the_episode_page_routes" \
    sed -i 's/^get_episode_stall_alerts\.allow_members = True$/get_episode_stall_alerts.allow_members = False  # MUTATED/'

test_mutation 485 "members read model limits" \
    "api/main.py" \
    "tests/test_member_studio_reads.py::test_members_read_the_episode_page_routes" \
    sed -i 's/^get_models\.allow_members = True$/get_models.allow_members = False  # MUTATED/'

# 486: GET /api/me answers the session's role (the shell shows admin links only for admins)
test_mutation 486 "who-am-I reports the session role" \
    "api/main.py" \
    "tests/test_member_studio_reads.py::test_me_says_who_is_signed_in" \
    sed -i 's/^    role = await get_session_role(studio_admin_token) if studio_admin_token else None$/    role = "admin" if studio_admin_token else None  # MUTATED/'

# 487: an episode without an owner (legacy/shared) lists no owner
test_mutation 487 "episode list names no owner for legacy episodes" \
    "api/main.py" \
    "tests/test_member_studio_reads.py::test_the_episode_list_names_each_owner" \
    sed -i 's/^                owned = row\["user_id"\] not in (None, "", LEGACY_USER_ID)$/                owned = True  # MUTATED/'

# 488-492: the shot states leave the free text that can quote the cast out for a member who may not
# see the episode's cast
test_mutation 488 "shot-state details only for cast viewers" \
    "api/main.py" \
    "tests/test_member_studio_reads.py::test_shot_states_leave_cast_details_out_for_who_may_not_see_the_cast" \
    sed -i 's/^    cast_hidden = not await cast_routes\.may_see_episode_cast(episode_id, authorization, studio_admin_token)$/    cast_hidden = False  # MUTATED/'

test_mutation 489 "hidden shot states carry no still error" \
    "api/main.py" \
    "tests/test_member_studio_reads.py::test_shot_states_leave_cast_details_out_for_who_may_not_see_the_cast" \
    sed -i 's/^            "still_error": None if cast_hidden else child\.get("still_error"),$/            "still_error": child.get("still_error"),  # MUTATED/'

test_mutation 490 "hidden shot states carry no clip error" \
    "api/main.py" \
    "tests/test_member_studio_reads.py::test_shot_states_leave_cast_details_out_for_who_may_not_see_the_cast" \
    sed -i 's/^            "clip_error": None if cast_hidden else child\.get("clip_error"),$/            "clip_error": child.get("clip_error"),  # MUTATED/'

test_mutation 491 "hidden escalation keeps no provider text" \
    "api/main.py" \
    "tests/test_member_studio_reads.py::test_shot_states_leave_cast_details_out_for_who_may_not_see_the_cast" \
    sed -i 's/^            escalation = {k: escalation\.get(k) for k in ("kind", "steps", "blocked_job_id")}$/            pass  # MUTATED/'

test_mutation 492 "hidden shot states carry no lint messages" \
    "api/main.py" \
    "tests/test_member_studio_reads.py::test_shot_states_leave_cast_details_out_for_who_may_not_see_the_cast" \
    sed -i 's/^            "moderation_lint": {} if cast_hidden else child\.get("moderation_lint") or {},$/            "moderation_lint": child.get("moderation_lint") or {},  # MUTATED/'

# 493-494: GET /shots leaves the prompt out for a member who may not see the episode's cast
test_mutation 493 "hidden shots carry no prompt" \
    "api/main.py" \
    "tests/test_member_studio_reads.py::test_shots_leave_the_prompt_out_for_who_may_not_see_the_cast" \
    sed -i 's/^                    "prompt": None if cast_hidden else row\[6\],$/                    "prompt": row[6],  # MUTATED/'

test_mutation 494 "shots ask who may see the cast" \
    "api/main.py" \
    "tests/test_member_studio_reads.py::test_shots_leave_the_prompt_out_for_who_may_not_see_the_cast" \
    sed -i '/^async def get_shots(/,/^get_shots\.allow_members = True$/ s/^    cast_hidden = not await cast_routes\.may_see_episode_cast(episode_id, authorization, studio_admin_token)$/    cast_hidden = False  # MUTATED/'

# 495: GET /story-shape reads the approval the workflow reports (approvals.story_shape)
test_mutation 495 "story-shape approval from the workflow's approvals" \
    "api/main.py" \
    "tests/test_story_shaping_api.py::test_get_story_shape_says_approved_once_the_story_is_approved" \
    sed -i 's/^            "approved": bool((state\.get("approvals") or {})\.get("story_shape")),$/            "approved": state.get("approved_story_shape", False),  # MUTATED/'

# 479: a series without an owner changes only through an admin
test_mutation 479 "ownerless series changes only through an admin" \
    "api/cast_routes.py" \
    "tests/test_cast_api.py::test_a_series_without_an_owner_changes_only_through_an_admin" \
    sed -i 's/^    if not is_admin and owner is None:$/    if False:  # MUTATED/'

# 480: nobody owns a series without an owner (no can_edit, not seen without one of its episodes)
test_mutation 480 "nobody owns an ownerless series" \
    "api/cast_routes.py" \
    "tests/test_cast_api.py::test_a_series_without_an_owner_changes_only_through_an_admin" \
    sed -i 's/^    return owner is not None and owner == user_id$/    return owner is None or owner == user_id  # MUTATED/'

# 481: a series cast seen through an episode, character or image route needs a viewer of the series
test_mutation 481 "series cast needs a viewer of the series" \
    "api/cast_routes.py" \
    "tests/test_cast_api.py::test_a_series_cast_is_seen_by_its_owner_and_the_owners_of_its_episodes" \
    sed -i 's/^        return await _may_see_series(await _call(cast_store\.get_series, library\[1\]), user_id, False)$/        return True  # MUTATED/'

# ---- Provider-reported costs, balance readings and alert delivery (docs/ACTUAL-COSTS.md,
# docs/BALANCE-ALERTS.md). Ids start at 500, leaving room after the cast follow-up's 468-481.

# 500: an alert whose delivery failed is not a duplicate: the next check sends it again
test_mutation 500 "failed alert delivery is retried, not deduplicated" \
    "hfvg/balance_notifier.py" \
    "tests/test_balance_alert_delivery.py::test_a_failed_delivery_is_retried_at_the_next_check" \
    sed -i 's/^                "AND (delivered IS NULL OR COALESCE(channels, ..) = ..)",$/                "AND 1 = 1",  # MUTATED/'

# 501: an alert with no destination is recorded as not delivered (not a silent success)
test_mutation 501 "alert without destination is recorded as not delivered" \
    "hfvg/balance_notifier.py" \
    "tests/test_balance_alert_delivery.py::test_no_destination_is_recorded_as_not_sent_and_shown" \
    sed -i 's/^        delivered = any(v == "sent" for v in results.values())$/        delivered = True  # MUTATED/'

# 502: the test alert uses its own short dedupe window
test_mutation 502 "test alert dedupe window is 30 seconds" \
    "hfvg/balance_notifier.py" \
    "tests/test_balance_alert_delivery.py::test_test_alert_is_marked_and_double_clicks_are_suppressed" \
    sed -i 's/^        self\._dedupe_windows\[dedupe_key\] = window$/        pass  # MUTATED/'

# 503: an incomplete webhook setting is not used as a destination
test_mutation 503 "incomplete webhook setting is not a destination" \
    "hfvg/balance_notifier.py" \
    "tests/test_balance_alert_delivery.py::test_incomplete_destinations_are_reported_and_not_used" \
    sed -i 's/^        return bool(self\.webhook_url) and not any(p\.startswith("webhook:") for p in self\.problems)$/        return bool(self.webhook_url)  # MUTATED/'

# 504: alerts recorded without a destination do not suppress a newly configured one
test_mutation 504 "new alert destination is not suppressed by unsent alerts" \
    "hfvg/balance_notifier.py" \
    "tests/test_balance_alert_delivery.py::test_a_new_destination_is_not_suppressed_by_unsent_alerts" \
    sed -i 's/^        return "|"\.join(parts) or "none"$/        return "none"  # MUTATED/'

# 505: balance reads reuse the usage figure of the same manual entry for a few minutes
test_mutation 505 "usage figure is cached per manual entry" \
    "hfvg/balance_monitor.py" \
    "tests/test_balance_readings.py::test_the_usage_figure_is_reused_for_a_few_minutes_per_entry" \
    sed -i 's/^        if ttl <= 0:$/        if True:  # MUTATED/'

# 506: two equal Higgsfield entries are only flagged when Higgsfield spend happened in between
test_mutation 506 "unchanged balance entry needs spend in between" \
    "hfvg/balance_monitor.py" \
    "tests/test_balance_readings.py::test_an_entry_that_did_not_move_despite_spend_is_flagged" \
    sed -i 's/^    unchanged = latest_bal == prev_bal and spent >= UNCHANGED_ENTRY_MIN_SPEND_MICROS$/    unchanged = latest_bal == prev_bal  # MUTATED/'

# 507: the balance read before a paid step is stored as a preflight reading
test_mutation 507 "preflight balance reading is stored as preflight" \
    "hfvg/balance_monitor.py" \
    "tests/test_balance_readings.py::test_the_preflight_reading_is_stored_and_the_gate_decides_as_before" \
    sed -i 's/^        await record_balance_reading(self\.db_path, provider, balance, "preflight",$/        await record_balance_reading(self.db_path, provider, balance, "on_demand",  # MUTATED/'

# 508: the derived Higgsfield figure subtracts the usage report's spend since the entry
test_mutation 508 "usage report lowers the derived Higgsfield balance" \
    "hfvg/balance_monitor.py" \
    "tests/test_balance_readings.py::test_the_usage_report_brings_the_figure_down_after_an_episode" \
    sed -i 's/^        return await usage_spend_since(datetime\.fromtimestamp(since_unix, tz=timezone\.utc))$/        return None  # MUTATED/'

# 509: the dashboard says when the scheduled balance check is overdue
test_mutation 509 "scheduled balance check overdue is reported" \
    "hfvg/balance_monitor.py" \
    "tests/test_balance_readings.py::test_overview_says_when_the_scheduled_check_is_overdue" \
    sed -i 's/^        overdue = last is None or .*$/        overdue = False  # MUTATED/'

# 510: the shared ADMIN_SECRET login names nobody
test_mutation 510 "shared admin login is not a person" \
    "hfvg/spend_attribution.py" \
    "tests/test_cost_truth.py::test_the_shared_login_and_system_ids_name_nobody" \
    sed -i 's/^    return frozenset({SHARED_ADMIN_USER_ID, LEGACY_USER_ID, SYSTEM_USER_ID, ""})$/    return frozenset({LEGACY_USER_ID, SYSTEM_USER_ID, ""})  # MUTATED/'

# 511: an admin's assignment takes precedence over who started the run
test_mutation 511 "assigned person comes first in spend attribution" \
    "hfvg/spend_attribution.py" \
    "tests/test_cost_truth.py::test_spend_goes_to_whoever_started_the_run_not_the_shared_login" \
    sed -i 's/^        if is_person(assigned):$/        if False:  # MUTATED/'

# 512: the monthly run-rate counts committed estimates where no actual exists
# (the run-rate computes through cost_report.month_spend, the dashboard's one projection rule)
test_mutation 512 "run-rate counts spend without actuals" \
    "hfvg/cost_report.py" \
    "tests/test_cost_truth.py::test_runrate_counts_committed_spend_without_actuals" \
    sed -i 's/^        return (actual if actual is not None else job\["usd_micros"\] or 0), actual$/        return (actual if actual is not None else 0), actual  # MUTATED/'

# 513: released jobs cost nothing in the run-rate
test_mutation 513 "run-rate leaves out released jobs" \
    "hfvg/cost_report.py" \
    "tests/test_cost_truth.py::test_runrate_counts_committed_spend_without_actuals" \
    sed -i 's/^    if job\["status"\] == "committed":$/    if job["status"] in ("committed", "released"):  # MUTATED/'

# 514: actual vs estimate is compared over jobs that have both numbers only
test_mutation 514 "actual vs estimate compares jobs with both numbers" \
    "hfvg/cost_report.py" \
    "tests/test_cost_truth.py::test_actual_next_to_estimate_by_provider_stage_and_episode" \
    sed -i 's/^        delta = self\.compared_actual - self\.compared_estimate if self\.compared else None$/        delta = self.actual - self.estimate if self.compared else None  # MUTATED/'

# 515: the month-end projection divides by at least one day
test_mutation 515 "month projection counts at least one day" \
    "hfvg/cost_report.py" \
    "tests/test_cost_truth.py::test_projection_early_in_the_month_counts_at_least_one_day" \
    sed -i 's/^    elapsed_days = max((now - start)\.total_seconds() \/ 86400, 1\.0)$/    elapsed_days = (now - start).total_seconds() \/ 86400  # MUTATED/'

# 516: a dry-run delivery is not a finished episode
test_mutation 516 "dry-run delivery is not a finished episode" \
    "hfvg/cost_report.py" \
    "tests/test_cost_truth.py::test_cost_per_finished_episode_and_minute" \
    sed -i 's/^        is_finished = episode_id in approvals and totals\.spend > 0 and not delivery\["dry_run"\]$/        is_finished = episode_id in approvals and totals.spend > 0  # MUTATED/'

# 517: spend by the shared login is a dashboard warning
test_mutation 517 "shared login spend is warned about" \
    "hfvg/cost_report.py" \
    "tests/test_cost_truth.py::test_warnings_say_what_is_missing" \
    sed -i 's/^    if shared:$/    if False:  # MUTATED/'

# 518: missing or incomplete alert destinations are a dashboard warning
test_mutation 518 "missing alert destination is warned about" \
    "hfvg/cost_report.py" \
    "tests/test_cost_truth.py::test_warnings_say_what_is_missing" \
    sed -i 's/^    if alerts is not None:$/    if False:  # MUTATED/'

# 519: usage is matched to jobs only when the generation counts agree
test_mutation 519 "usage with a different count stays unmatched" \
    "hfvg/provider_usage.py" \
    "tests/test_provider_usage.py::test_counts_that_differ_stay_unmatched_and_untouched" \
    sed -i 's/^        elif quantity != len(generations):$/        elif False:  # MUTATED/'

# 520: a usage day is matched only after it has settled
test_mutation 520 "unsettled usage days wait" \
    "hfvg/provider_usage.py" \
    "tests/test_provider_usage.py::test_unsettled_days_wait" \
    sed -i 's/^        if _parse_ts(bucket_start) + timedelta(days=1) + settle > now:$/        if False:  # MUTATED/'

# 521: usage of other API keys is not this studio's spend
test_mutation 521 "other API keys' usage is not matched" \
    "hfvg/provider_usage.py" \
    "tests/test_provider_usage.py::test_other_api_keys_are_not_this_studios_spend" \
    sed -i 's/^        if key_mode and auth_method != key_id:$/        if False:  # MUTATED/'

# 522: a usage allocation never replaces a per-request charge
test_mutation 522 "usage allocation keeps per-request charges" \
    "hfvg/actual_costs.py" \
    "tests/test_provider_usage.py::test_allocation_never_replaces_a_per_request_charge" \
    sed -i 's/^        sql = sql\.rstrip() + _ALLOCATION_GUARD$/        pass  # MUTATED/'

# 523: a bare cost without a currency is not read as a charge
test_mutation 523 "status cost without a unit is ignored" \
    "hfvg/actual_costs.py" \
    "tests/test_actual_costs.py::test_documented_status_body_has_no_charge" \
    sed -i 's/^        if cost is not None and currency == "usd":$/        if cost is not None:  # MUTATED/'

# 524: backfilled actuals are labelled as backfilled
test_mutation 524 "backfilled actuals are labelled" \
    "hfvg/actual_costs.py" \
    "tests/test_actual_costs.py::test_backfill_labels_what_older_rows_hold" \
    sed -i 's/^            sql, params = charge_update(charge, job_id, backfilled=True, recorded_at=updated_at)$/            sql, params = charge_update(charge, job_id, backfilled=False, recorded_at=updated_at)  # MUTATED/'

# 525: the ElevenLabs header charge is stored as the job's actual at commit
test_mutation 525 "ElevenLabs header charge stored at commit" \
    "hfvg/activities/audio.py" \
    "tests/test_actual_costs.py::test_voiceover_records_the_header_charge_next_to_the_estimate" \
    sed -i 's/^                        provider_charge=charge)$/                        provider_charge=None)  # MUTATED/'

# 526: a charge in a completed Higgsfield status is stored by the poll
test_mutation 526 "poll stores a reported status charge" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_actual_costs.py::test_poll_records_a_reported_charge_on_completion" \
    sed -i 's/^            await record_status_charge(db_path, job_id, getattr(job_status, "raw", None))$/            pass  # MUTATED/'

# 527: starting an episode again records who started the run
test_mutation 527 "start again records who started the run" \
    "api/main.py" \
    "tests/test_cost_dashboard_api.py::test_starting_an_episode_again_records_who_did" \
    sed -i 's/^    await _record_run_start(episode_id, new\.result_run_id, studio_admin_token, "start_again")$/    pass  # MUTATED/'

# 528: the scheduled balance check syncs the Higgsfield usage report
test_mutation 528 "scheduled check syncs the usage report" \
    "hfvg/activities/balance_check.py" \
    "tests/test_balance_readings.py::test_scheduled_check_reads_syncs_and_alerts_on_an_unchanged_entry" \
    sed -i 's/^    usage = await sync_higgsfield_usage(db_path)$/    usage = {"ok": False}  # MUTATED/'

# 529: the scheduled balance check alerts on an entry that did not move despite spend
test_mutation 529 "scheduled check alerts on an unchanged entry" \
    "hfvg/activities/balance_check.py" \
    "tests/test_balance_readings.py::test_scheduled_check_reads_syncs_and_alerts_on_an_unchanged_entry" \
    sed -i 's/^    if consistency\["unchanged_despite_spend"\]:$/    if False:  # MUTATED/'

# 530: BALANCE_CHECK_SCHEDULE_ENABLED=false leaves the balance check schedule out
test_mutation 530 "balance check schedule can be disabled" \
    "hfvg/worker.py" \
    "tests/test_balance_readings.py::test_worker_creates_the_balance_check_schedule_idempotently" \
    sed -i 's/^    if not balance_check_schedule_enabled():$/    if False:  # MUTATED/'

# 531: the page never words the guard's estimates as provider-reported
test_mutation 531 "estimates are not shown as provider-reported" \
    "web/lib/cost-dashboard.mjs" \
    "tests/test_cost_dashboard_api.py::test_dashboard_display_helpers_unit_tests" \
    sed -i 's#^  const actual = totals.actual_usd_micros || 0;$#  const actual = totals.actual_usd_micros || totals.spend_usd_micros;  // MUTATED#'

# 532: coverage that rounds to 100% is not full coverage
test_mutation 532 "rounded 100% coverage is not full coverage" \
    "web/lib/cost-dashboard.mjs" \
    "tests/test_cost_dashboard_api.py::test_dashboard_display_helpers_unit_tests" \
    sed -i 's#^  if (actual >= totals.spend_usd_micros) return#  if (totals.coverage_pct >= 100) return#'

# 533: a missing alert destination is said on the page, not left blank
test_mutation 533 "missing alert destination is shown" \
    "web/lib/cost-dashboard.mjs" \
    "tests/test_cost_dashboard_api.py::test_dashboard_display_helpers_unit_tests" \
    sed -i 's#^  if (!status || !status.configured) return .No destination configured: alerts are only recorded on this page.;$#  if (!status || !status.configured) return "";  // MUTATED#'

# 534: a test alert without a destination answers "not sent"
test_mutation 534 "test alert without destination says not sent" \
    "web/lib/cost-dashboard.mjs" \
    "tests/test_cost_dashboard_api.py::test_dashboard_display_helpers_unit_tests" \
    sed -i 's#^  if (!result.channels || !result.channels.length) {$#  if (false) {  // MUTATED#'

# 535: a reading without a balance shows why, never an amount
test_mutation 535 "unknown balance is not shown as an amount" \
    "web/lib/cost-dashboard.mjs" \
    "tests/test_cost_dashboard_api.py::test_dashboard_display_helpers_unit_tests" \
    sed -i 's#^  if (typeof reading.balance_usd_micros !== .number.) {$#  if (reading.balance_usd_micros === undefined) {  // MUTATED#'

# 536: an old balance reading shows its age (a stale reading never reads as just now)
test_mutation 536 "stale balance reading shows its age" \
    "web/lib/cost-dashboard.mjs" \
    "tests/test_cost_dashboard_api.py::test_dashboard_display_helpers_unit_tests" \
    sed -i 's#^  const minutes = Math.floor(Math.max(0, now - t) / 60_000);$#  const minutes = 0;  // MUTATED#'

# 537: a run its worker dropped schedules nothing when the garbage collector closes it
test_mutation 537 "dropped run schedules nothing when closed" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_dropped_run_close.py::test_closing_a_dropped_run_schedules_nothing" \
    sed -i 's/^            if not dropped_by_worker:$/            if True:  # MUTATED/'

# 538: the worker never logs the alert webhook URL (httpx request lines)
test_mutation 538 "worker logs never carry the webhook URL" \
    "hfvg/worker.py" \
    "tests/test_log_safety.py::test_sending_an_alert_never_logs_the_webhook_url[worker]" \
    sed -i 's/^quiet_http_client_logs()$/pass  # MUTATED/'

# 539: the api never logs the alert webhook URL, even with root logging at DEBUG
test_mutation 539 "api logs never carry the webhook URL" \
    "api/main.py" \
    "tests/test_log_safety.py::test_sending_an_alert_never_logs_the_webhook_url[api]" \
    sed -i 's/^quiet_http_client_logs()$/pass  # MUTATED/'

# 540: URLs in HTTP client log lines keep only scheme and host
test_mutation 540 "logged URLs keep only scheme and host" \
    "hfvg/log_safety.py" \
    "tests/test_log_safety.py::test_redact_urls_keeps_only_scheme_and_host" \
    sed -i 's/^    return _URL\.sub(host_only, text)$/    return text  # MUTATED/'

# 541: HTTP client request lines are not logged at INFO
test_mutation 541 "HTTP client request lines are quiet" \
    "hfvg/log_safety.py" \
    "tests/test_log_safety.py::test_http_client_loggers_drop_requests_and_redact_what_they_still_log" \
    sed -i 's/^        logging\.getLogger(family)\.setLevel(logging\.WARNING)$/        pass  # MUTATED/'

# 542: httpcore's child loggers redact too (a parent's filter does not see their records)
test_mutation 542 "httpcore child loggers redact URLs" \
    "hfvg/log_safety.py" \
    "tests/test_log_safety.py::test_http_client_loggers_drop_requests_and_redact_what_they_still_log" \
    sed -i 's/^            names\.extend(f"{family}\.{child}" for child in _HTTPCORE_CHILDREN)$/            pass  # MUTATED/'

# 543: a destination that delivered an alert is not sent it again while another one is retried
test_mutation 543 "delivered alert channel is not sent twice" \
    "hfvg/balance_notifier.py" \
    "tests/test_balance_alert_delivery.py::test_only_the_channel_that_failed_is_retried" \
    sed -i 's/^        pending = \[c for c in config\.channels if c not in already_sent\]$/        pending = list(config.channels)  # MUTATED/'

# 544: only a "sent" outcome counts as delivered for a channel (a failed one is retried)
test_mutation 544 "failed alert channel is retried" \
    "hfvg/balance_notifier.py" \
    "tests/test_balance_alert_delivery.py::test_only_the_channel_that_failed_is_retried" \
    sed -i 's/^                if outcome == "sent":$/                if True:  # MUTATED/'

# 545: once every destination delivered the alert, the next check is suppressed
test_mutation 545 "alert delivered everywhere is suppressed" \
    "hfvg/balance_notifier.py" \
    "tests/test_balance_alert_delivery.py::test_only_the_channel_that_failed_is_retried" \
    sed -i 's/^        if config\.channels and not pending:$/        if False:  # MUTATED/'

# 546: spend is not assigned to an episode that does not exist (404)
test_mutation 546 "spend is not assigned to an unknown episode" \
    "api/main.py" \
    "tests/test_cost_dashboard_api.py::test_spend_is_only_assigned_to_an_episode_that_exists" \
    sed -i 's/^    if not await episode_known(DATABASE_PATH, episode_id):$/    if False:  # MUTATED/'

# 547: an episode with recorded spend (and no studio row) can be assigned
test_mutation 547 "episode with recorded spend can be assigned" \
    "hfvg/spend_attribution.py" \
    "tests/test_cost_dashboard_api.py::test_admins_assign_an_episodes_spend_to_a_person" \
    sed -i 's/^        for table in ("episodes", "job_ledger"):$/        for table in ("episodes",):  # MUTATED/'

# 548: an episode created in the studio can be assigned before anything is spent
test_mutation 548 "studio episode can be assigned before spend" \
    "hfvg/spend_attribution.py" \
    "tests/test_cost_dashboard_api.py::test_spend_is_only_assigned_to_an_episode_that_exists" \
    sed -i 's/^        for table in ("episodes", "job_ledger"):$/        for table in ("job_ledger",):  # MUTATED/'

# 549: a charge a provider already reported for a job in flight is part of the month's spend
test_mutation 549 "reported in-flight charge counts in the projection" \
    "hfvg/cost_report.py" \
    "tests/test_cost_truth.py::test_the_projection_and_the_ledger_run_rate_are_one_number" \
    sed -i 's/^    if job\["status"\] in IN_FLIGHT and actual is not None:$/    if False:  # MUTATED/'

# 550: a hold of a job in flight is not spend in the projection
test_mutation 550 "hold is not spend in the projection" \
    "hfvg/cost_report.py" \
    "tests/test_cost_truth.py::test_the_projection_and_the_ledger_run_rate_are_one_number" \
    sed -i 's/^    if job\["status"\] == "committed":$/    if job["status"] in ("committed", *IN_FLIGHT):  # MUTATED/'

# 551: a committed job adds its provider-reported charge where one is recorded
test_mutation 551 "committed job adds its charge to the projection" \
    "hfvg/cost_report.py" \
    "tests/test_cost_truth.py::test_the_projection_and_the_ledger_run_rate_are_one_number" \
    sed -i 's/^        return (actual if actual is not None else job\["usd_micros"\] or 0), actual$/        return (job["usd_micros"] or 0), actual  # MUTATED/'

# 552: the cost truth's projection is built by the same rule as the ledger run-rate
test_mutation 552 "cost truth projection uses the shared rule" \
    "hfvg/cost_report.py" \
    "tests/test_cost_truth.py::test_the_projection_and_the_ledger_run_rate_are_one_number" \
    sed -i 's/^        "monthly": monthly_projection(_month_timeline(jobs), now),$/        "monthly": monthly_projection(_month_timeline([j for j in jobs if j["status"] == "committed"]), now),  # MUTATED/'

# 553: one person's run-rate counts only that person's jobs
test_mutation 553 "per-person run-rate counts only their jobs" \
    "hfvg/cost_report.py" \
    "tests/test_cost_truth.py::test_the_projection_and_the_ledger_run_rate_are_one_number" \
    sed -i 's/^        if user_id:$/        if False:  # MUTATED/'

# 554: the run-rate projects at the moment it is given (the dashboard's), not its own clock
test_mutation 554 "run-rate projects at the given moment" \
    "hfvg/cost_tracking.py" \
    "tests/test_cost_truth.py::test_the_projection_and_the_ledger_run_rate_are_one_number" \
    sed -i 's/now or datetime\.now(timezone\.utc)/datetime.now(timezone.utc)/'

# 555: the headline counts committed jobs only (not a charge already reported for a job in flight)
test_mutation 555 "headline counts committed jobs only" \
    "hfvg/cost_report.py" \
    "tests/test_cost_dashboard_api.py::test_the_headline_and_the_projection_agree_with_the_cost_truth_after_a_backfill" \
    sed -i 's/^        counted = month_spend(job) if job\["status"\] == "committed" else None$/        counted = month_spend(job)  # MUTATED/'

# 556: the headline says when it mixes provider charges and estimates
test_mutation 556 "headline says when it mixes actuals and estimates" \
    "hfvg/cost_report.py" \
    "tests/test_cost_dashboard_api.py::test_the_headline_and_the_projection_agree_with_the_cost_truth_after_a_backfill" \
    sed -i 's/^    label = "estimated" if not with_actual else .*$/    label = "estimated" if not with_actual else "actual"  # MUTATED/'

# 557: spend_summary's headline is the Spend card's figure, not the sum of actuals
test_mutation 557 "dashboard headline is the cost truth spend" \
    "api/main.py" \
    "tests/test_cost_dashboard_api.py::test_the_headline_and_the_projection_agree_with_the_cost_truth_after_a_backfill" \
    sed -i 's/^                "headline_spend_usd_micros": headline\["spend_usd_micros"\],$/                "headline_spend_usd_micros": total_actual,  # MUTATED/'

# 558: the exports carry the page's spend, not the provider-reported part of it
test_mutation 558 "exports carry the page's spend headline" \
    "web/lib/cost-dashboard.mjs" \
    "tests/test_cost_dashboard_api.py::test_dashboard_display_helpers_unit_tests" \
    sed -i 's/^    spend_usd_micros: totals\.spend_usd_micros,$/    spend_usd_micros: totals.actual_usd_micros,  \/\/ MUTATED/'

# 559: the JSON export leads with the same headline as the page and the CSV
test_mutation 559 "JSON export leads with the headline" \
    "web/lib/cost-dashboard.mjs" \
    "tests/test_cost_dashboard_api.py::test_dashboard_display_helpers_unit_tests" \
    sed -i 's/^  return JSON\.stringify({ headline: exportHeadline(data && data\.cost_truth), \.\.\.data }, null, 2);$/  return JSON.stringify({ ...data }, null, 2);  \/\/ MUTATED/'

# 560: CSV cells with commas or quotes are quoted
test_mutation 560 "CSV export quotes cells with commas" \
    "web/lib/cost-dashboard.mjs" \
    "tests/test_cost_dashboard_api.py::test_dashboard_display_helpers_unit_tests" \
    sed -i 's|^    return /\[",\\n]/\.test(s) ? .*$|    return s;  // MUTATED|'

# 561: the CSV's month-end row is the page's projection
test_mutation 561 "CSV month-end row is the projection" \
    "web/lib/cost-dashboard.mjs" \
    "tests/test_cost_dashboard_api.py::test_dashboard_display_helpers_unit_tests" \
    sed -i "s/^      csvRow(\['Month-end projection', usdCell(h\.projected_month_end_usd_micros)/      csvRow(['Month-end projection', usdCell(h.month_spend_so_far_usd_micros)/"

# 562: a purged run reads as finished only while no run change was audited after its saved state
test_mutation 562 "archived run: a run change after the save is not finished" \
    "hfvg/saved_state.py" \
    "tests/test_archived_run_state.py::test_finished_only_while_nothing_changed_since_the_save" \
    sed -i 's/^        if r\.get("action") in RUN_CHANGING_ACTIONS and at is not None and at > saved:$/        if False:  # MUTATED/'

# 563: ... nor once another run started after it
test_mutation 563 "archived run: a run started after the save is not finished" \
    "hfvg/saved_state.py" \
    "tests/test_archived_run_state.py::test_finished_only_while_nothing_changed_since_the_save" \
    sed -i 's/^        if at is not None and at > saved:$/        if False:  # MUTATED/'

# 564: only the saved state of an approved final cut reads as finished
test_mutation 564 "archived run: only an approved final cut is finished" \
    "hfvg/saved_state.py" \
    "tests/test_archived_run_state.py::test_only_an_approved_final_cut_with_nothing_in_flight_is_finished" \
    sed -i 's/^    if "G_FINAL_CUT" not in (attrs\.get("passed_gates") or \[\]) or not attrs\.get("approved_g_final_cut"):$/    if False:  # MUTATED/'

# 565: a saved state with work in flight is not finished
test_mutation 565 "archived run: work in flight is not finished" \
    "hfvg/saved_state.py" \
    "tests/test_archived_run_state.py::test_only_an_approved_final_cut_with_nothing_in_flight_is_finished" \
    sed -i 's/^    if attrs\.get("pending_clip_retries") or attrs\.get("pending_recompose") or state\.get("pending_retries"):$/    if False:  # MUTATED/'

# 566: another episode's saved state never reads as this one finished
test_mutation 566 "archived run: another episode's saved state is not finished" \
    "hfvg/saved_state.py" \
    "tests/test_archived_run_state.py::test_a_saved_state_for_another_episode_or_an_unknown_episode_is_not_finished" \
    sed -i 's/^        if problem is None and persisted\.get("episode_id") != episode_id:$/        if False:  # MUTATED/'

# 567: an episode the studio DB does not know is not finished
test_mutation 567 "archived run: an unknown episode is not finished" \
    "hfvg/saved_state.py" \
    "tests/test_archived_run_state.py::test_a_saved_state_for_another_episode_or_an_unknown_episode_is_not_finished" \
    sed -i 's/^        problem = (None if rows\.get("known") else "the episode is not in the studio DB") or finished_problem(persisted)$/        problem = finished_problem(persisted)  # MUTATED/'

# 568: an episode that never ran has no archived state (GET stays a 404)
test_mutation 568 "archived run: an episode that never ran stays a 404" \
    "hfvg/saved_state.py" \
    "tests/test_archived_run_state.py::test_an_episode_that_never_ran_has_no_archived_state" \
    sed -i 's/^    if not has_run(rows, snapshot_saved=snapshot_saved, has_files=has_files):$/    if False:  # MUTATED/'

# 569: the rebuild from saved artifacts needs the final cut approval to be the last run change
test_mutation 569 "archived run: rebuild only when the approval is the last run change" \
    "hfvg/saved_state.py" \
    "tests/test_archived_run_state.py::test_rebuilt_from_the_saved_artifacts_when_no_state_was_saved" \
    sed -i 's/^    if any(r\["action"\] in RUN_CHANGING_ACTIONS for r in audit\[approvals\[-1\] + 1:\]):$/    if False:  # MUTATED/'

# 570: the home card reads a purged run's archived state (a delivered episode showed "Not started")
test_mutation 570 "home card: an archived finished run is not 'Not started'" \
    "web/lib/next-step.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[next-step.test.mjs]" \
    sed -i "s/^  if (!state) return { label: 'Not started', tone: 'wait' };$/  return { label: 'Not started', tone: 'wait' };  \/\/ MUTATED/"

# 571: the Next step of an expired run points at its delivered files
test_mutation 571 "next step: an expired run points at the delivered files" \
    "web/lib/next-step.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[next-step.test.mjs]" \
    sed -i "s/^    if (run\.outcome === 'completed' || run\.outcome === 'expired') {$/    if (run.outcome === 'completed') {  \/\/ MUTATED/"

# 572: the finish card of an expired run says so and still plays the delivered video
test_mutation 572 "finish card: an expired run still shows its video" \
    "web/lib/next-step.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[next-step.test.mjs]" \
    sed -i "s/^  if (!run || run\.outcome === 'expired') {$/  if (!run) {  \/\/ MUTATED/"

# 573: delivered files show even when no run state could be read
test_mutation 573 "next step: delivered files without a run state" \
    "web/lib/next-step.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[next-step.test.mjs]" \
    sed -i 's/^    if (VIDEO_FILES\.some((type) => files?\.\[type\]?\.available)) {$/    if (false) {  \/\/ MUTATED/'

# 574: the stepper claims no steps for a run whose history expired
test_mutation 574 "stepper: an expired run claims no steps" \
    "web/lib/next-step.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[next-step.test.mjs]" \
    sed -i "s/^  if (next?\.step === 'expired' || state?\.run?\.outcome === 'expired') return null;$/  ;  \/\/ MUTATED/"

# 575: the episode page stops polling an ended (or archived) run
test_mutation 575 "page stops polling an ended run" \
    "web/lib/run-outcome.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[run-outcome.test.mjs]" \
    sed -i 's/^  return !state?\.run?\.ended;$/  return true;  \/\/ MUTATED/'

# 576: a run whose history expired offers no Start again
test_mutation 576 "an expired run offers no Start again" \
    "web/lib/run-outcome.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[run-outcome.test.mjs]" \
    sed -i 's/^  const canStartAgain = !done \&\& !expired \&\& run\.can_start_again === true;$/  const canStartAgain = !done \&\& run.can_start_again === true;  \/\/ MUTATED/'

# 577: a series cast takes a character with a picture only from the series' owner (PR #40 rules; the
# episode's owner check runs before the route)
test_mutation 577 "cast with a picture: a series cast needs its owner" \
    "api/cast_routes.py" \
    "tests/test_cast_api.py::test_a_series_cast_with_a_picture_needs_the_series_owner" \
    sed -i '/^async def create_cast_character_with_picture(/,/^create_cast_character_with_picture\.allow_members = True$/ s/^    await _require_library_writer(library, authorization, studio_admin_token)$/    pass  # MUTATED/'

# 578: a character with a picture follows the content policy
test_mutation 578 "cast with a picture: content policy" \
    "api/cast_routes.py" \
    "tests/test_cast_api.py::test_character_text_with_a_picture_follows_the_content_policy" \
    sed -i 's/^    _check_text(name, role, description, sheet_pose)$/    pass  # MUTATED/'

# 579: the picture's rights questions are answered before anything is kept
test_mutation 579 "cast with a picture: rights attestation" \
    "api/cast_routes.py" \
    "tests/test_cast_api.py::test_a_refused_character_with_a_picture_keeps_no_character_and_no_picture" \
    sed -i '/^async def create_cast_character_with_picture(/,/^create_cast_character_with_picture\.allow_members = True$/ s/cast_store\.validate_attestation, rights,/(lambda r, d, c, n: {"rights": r, "depicts_real_person": d, "likeness_consent": c, "note": n}), rights,/'

# 580: the picture size limit holds for a character with a picture
test_mutation 580 "cast with a picture: size limit" \
    "api/cast_routes.py" \
    "tests/test_cast_api.py::test_an_oversize_picture_adds_no_character" \
    sed -i '/^async def create_cast_character_with_picture(/,/^create_cast_character_with_picture\.allow_members = True$/ s/^    if len(data) > limit:$/    if False:  # MUTATED/'

# 581: the upload size middleware covers the with-picture route
test_mutation 581 "cast with a picture: upload middleware limit" \
    "api/cast_routes.py" \
    "tests/test_cast_api.py::test_the_size_limit_covers_a_character_with_a_picture" \
    sed -i 's/images|with-picture)/images)/'

# 582: a character and its picture are recorded in one transaction
test_mutation 582 "cast with a picture: one transaction" \
    "hfvg/cast_store.py" \
    "tests/test_cast_store.py::test_a_picture_that_cannot_be_recorded_takes_its_character_with_it" \
    sed -i '/^def create_character_with_upload(/,/^    ensure_thumb(info\["sha256"\], info\["ext"\])$/ s/^        with _tx(conn):$/        if True:  # MUTATED/'

# 583: the Cast panel's add form only for those who may change the cast
test_mutation 583 "cast panel: add form only for the cast's writers" \
    "web/lib/cast.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[cast.test.mjs]" \
    sed -i 's/^    shown: Boolean(view?\.can_edit) \&\& count < (view?\.limits?\.max_characters ?? 0),$/    shown: count < (view?.limits?.max_characters ?? 0),  \/\/ MUTATED/'

# 584: a character with a photo needs the rights answers before it can be sent
test_mutation 584 "cast panel: photo form needs the rights answers" \
    "web/lib/cast.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[cast.test.mjs]" \
    sed -i 's/^  return rightsProblem(answers);$/  return null;  \/\/ MUTATED/'

# 585: the photo form sends the rights answers with the character
test_mutation 585 "cast panel: photo form sends the rights answers" \
    "web/lib/cast.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[cast.test.mjs]" \
    sed -i 's/^    \.\.\.rightsFields(answers),$/    \/\/ MUTATED/'

# 586: a redo is made for the price the owner approved and no more
test_mutation 586 "redo refused when it now costs more than approved" \
    "api/main.py" \
    "tests/test_redo_with_feedback.py::test_a_redo_is_made_for_the_price_the_owner_approved_and_no_more" \
    sed -i 's/^    if total > approved_usd_micros:$/    if False:  # MUTATED/'

# 587: a live redo waits for the balance gate
test_mutation 587 "live redo passes the balance gate" \
    "api/main.py" \
    "tests/test_redo_with_feedback.py::test_a_live_redo_waits_for_the_balance_gate" \
    sed -i 's/^        if not passed:$/        if False:  # MUTATED/'

# 588: a still redo gets the GAP-65 paid gates before it is counted
test_mutation 588 "still redo: GAP-65 paid gates" \
    "api/main.py" \
    "tests/test_redo_with_feedback.py::test_a_live_redo_is_refused_before_it_is_counted_without_a_recorded_balance" \
    sed -i 's/^    await _refuse_if_paid_gates_fail(episode_id, "Picture redo")  # GAP-65$/    pass  # MUTATED/'

# 589: a redo the workflow cannot list the pictures of is not priced as free
test_mutation 589 "redo without a picture list is not priced" \
    "api/main.py" \
    "tests/test_redo_with_feedback.py::test_a_redo_that_cannot_be_priced_is_not_made" \
    sed -i 's/^    stills = plan\.get("stills")$/    stills = plan.get("stills") or []  # MUTATED/'

# 590: the redo estimate refuses a note the redo itself would refuse
test_mutation 590 "redo estimate runs the amended-prompt preflight" \
    "api/main.py" \
    "tests/test_redo_with_feedback.py::test_the_estimate_refuses_a_note_the_redo_would_refuse" \
    sed -i 's/^        problem = _retry_prompt_problem(episode_id, shot_id, plan)$/        problem = None  # MUTATED/'

# 591: a turned-down uploaded start picture is made (and priced) again
test_mutation 591 "redo plan: a rejected uploaded start is paid for" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_redo_with_feedback.py::test_the_plan_of_a_redo_lists_the_paid_stills_its_child_would_submit" \
    sed -i 's/^        if shot_id not in self\.pre_approved_stills or self\.state\.shot_decisions\.get(shot_id) == "rejected":$/        if shot_id not in self.pre_approved_stills:  # MUTATED/'

# 592: an end-frame shot's redo prices its end picture too
test_mutation 592 "redo plan: the end picture is priced" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_redo_with_feedback.py::test_the_plan_of_a_redo_lists_the_paid_stills_its_child_would_submit" \
    sed -i 's/^        if params\.get("end_frame"):$/        if False:  # MUTATED/'

# 593: the run state says why a picture was turned down
test_mutation 593 "run state reports rejection reasons" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_redo_with_feedback.py::test_the_state_reports_why_a_picture_was_turned_down_until_it_is_redone" \
    sed -i 's/^            "rejection_reasons": dict(self\.rejection_reasons),$/            "rejection_reasons": {},  # MUTATED/'

# 594: ... only to whoever may see the episode's cast
test_mutation 594 "rejection reasons only for who may see the cast" \
    "api/main.py" \
    "tests/test_member_studio_reads.py::test_the_run_state_leaves_out_why_a_picture_was_turned_down_for_who_may_not_see_the_cast" \
    sed -i '/^async def get_episode_state(/,/^get_episode_state\.allow_members = True$/ s/^            and not await cast_routes\.may_see_episode_cast(episode_id, authorization, studio_admin_token)):$/            and False):  # MUTATED/'

# 595: the redo note is framed as a change request
test_mutation 595 "redo note framed as a change request" \
    "web/lib/redo.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[redo.test.mjs]" \
    sed -i "s/^export const REDO_PREFIX = 'Change requested: ';$/export const REDO_PREFIX = '';  \/\/ MUTATED/"

# 596: a long note is cut to the 1000-character prompt_append limit
test_mutation 596 "redo note fits the prompt_append limit" \
    "web/lib/redo.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[redo.test.mjs]" \
    sed -i 's/^  const fitted = chars\.length > REDO_NOTE_MAX ? .*$/  const fitted = text;  \/\/ MUTATED/'

# 597: the redo sends the price the owner was shown (its approved total, through approvedRequest)
test_mutation 597 "redo sends the approved price" \
    "web/lib/redo.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[redo.test.mjs]" \
    sed -i "s/^  return approvedRequest(redoEstimateRequest(note), estimate, 'approved_usd_micros');\$/  return redoEstimateRequest(note);  \/\/ MUTATED/"

# 598: the estimate and the redo send the note
test_mutation 598 "redo sends the note" \
    "web/lib/redo.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[redo.test.mjs]" \
    sed -i 's/^  return prompt_append ? { prompt_append } : {};$/  return {};  \/\/ MUTATED/'

# ── Props and places, the shot plan editor (599-626) ─────────────────────────────────────────────

# 599: the shot plan (its prompts, cast and props) only for whoever may see the episode's cast
test_mutation 599 "shot plan hidden from who may not see the cast" \
    "api/shot_plan_routes.py" \
    "tests/test_shot_plan_api.py::test_another_member_can_neither_see_nor_change_the_shot_plan" \
    sed -i 's/^    await cast_api\._require_viewer(library, authorization, studio_admin_token, SHOT_PLAN_HIDDEN)$/    pass  # MUTATED/'

# 600: the shot plan view offers changes only to the episode's owner or an admin
test_mutation 600 "shot plan: only the owner or an admin may change it" \
    "api/shot_plan_routes.py" \
    "tests/test_shot_plan_api.py::test_the_owner_of_another_episode_of_the_series_sees_the_plan_but_cannot_change_it" \
    sed -i 's/^    return owner is None or owner == user_id, actor, name$/    return True, actor, name  # MUTATED/'

# 601: a prompt or pick change is an episode write: another member's is refused (episode owner guard)
test_mutation 601 "shot plan edits need the episode's owner or an admin" \
    "api/main.py" \
    "tests/test_shot_plan_api.py::test_another_member_can_neither_see_nor_change_the_shot_plan" \
    sed -i 's/^    if owner is not None and owner != user_id:$/    if False:  # MUTATED/'

# 602: once G1 is approved (or the run is past it) the shot plan stays as it is
test_mutation 602 "shot plan locked after approval" \
    "api/shot_plan_routes.py" \
    "tests/test_shot_plan_api.py::test_after_approval_the_shot_plan_is_locked" \
    sed -i 's/^        if phase\["state"\] == "locked":$/        if False:  # MUTATED/'

# 603: a change the run refuses puts the previous shots.json back
test_mutation 603 "refused re-plan restores shots.json" \
    "api/shot_plan_routes.py" \
    "tests/test_shot_plan_api.py::test_a_refused_replan_puts_the_old_shot_plan_back" \
    sed -i 's/^                await asyncio\.to_thread(_write, episode_id, before)$/                pass  # MUTATED/'

# 604: while a run waits at G1, a change goes through the workflow's replan_shots
test_mutation 604 "shot plan change at G1 goes through the workflow" \
    "api/shot_plan_routes.py" \
    "tests/test_shot_plan_api.py::test_at_g1_the_change_goes_through_the_workflow" \
    sed -i 's/^        if phase\["state"\] == "g1":$/        if False:  # MUTATED/'

# 605: G1 approval waits while a shot plan change is being checked
test_mutation 605 "G1 approval waits for a re-plan" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_shot_plan_replan.py::test_approval_waits_while_a_replan_is_checked" \
    sed -i 's/^        if self\._replanning:$/        if False:  # MUTATED/'

# 606: no re-plan once G1 is approved
test_mutation 606 "no re-plan after G1 approval" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_shot_plan_replan.py::test_a_replan_outside_the_open_g1_gate_is_refused" \
    sed -i 's/^        if self\.approved_g1_shot_plan or "G1_SHOT_PLAN" in self\.passed_gates:$/        if False:  # MUTATED/'

# 607: a re-plan is applied to the shots that run (the still gets the new prompt, photos and descriptions)
test_mutation 607 "re-plan applied to the shots that run" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_shot_plan_replan.py::test_props_picked_at_g1_reach_the_still_submit" \
    sed -i 's/^                    shot\.update(change)$/                    pass  # MUTATED/'

# 608: a re-plan's G1 plan (estimates, preflight errors) replaces the old one
test_mutation 608 "re-plan recomputes the G1 plan" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_shot_plan_replan.py::test_props_picked_at_g1_reach_the_still_submit" \
    sed -i 's/^            self\.state\.g1_plan = g1_plan$/            pass  # MUTATED/'

# 609: a re-plan may not change the shot's own refs.json refs (they need a new run)
test_mutation 609 "re-plan keeps the package refs" \
    "hfvg/plan_resync.py" \
    "tests/test_shot_plan_replan.py::test_structural_changes_and_an_empty_prompt_are_refused" \
    sed -i 's/^        if own != \[k for k in n\.get("ref_keys") or \[\] if not is_cast_key(k)\]:$/        if False:  # MUTATED/'

# 610: a re-plan may not change a shot's trim, tags or pre-approved still
test_mutation 610 "re-plan keeps the fixed fields" \
    "hfvg/plan_resync.py" \
    "tests/test_shot_plan_replan.py::test_structural_changes_and_an_empty_prompt_are_refused" \
    sed -i 's/^        for f in REPLAN_FIXED_FIELDS:$/        for f in ():  # MUTATED/'

# 611: a prop or place photo only for whoever may see its library
test_mutation 611 "prop photos are private" \
    "api/prop_routes.py" \
    "tests/test_props_api.py::test_another_member_can_neither_change_nor_see_the_props" \
    sed -i 's/^    if library is None or not await cast_api\._may_see(library, user_id, is_admin):$/    if library is None:  # MUTATED/'

# 612: the props and places only for whoever may see the episode's cast
test_mutation 612 "props library hidden from who may not see the cast" \
    "api/prop_routes.py" \
    "tests/test_props_api.py::test_another_member_can_neither_change_nor_see_the_props" \
    sed -i 's/^    await cast_api\._require_viewer(library, authorization, studio_admin_token, PROPS_HIDDEN)$/    pass  # MUTATED/'

# 613: prop photo uploads get the size limit before the body is read
test_mutation 613 "prop photo uploads: size limit" \
    "api/cast_routes.py" \
    "tests/test_props_api.py::test_the_size_limit_counts_a_prop_photo_body_without_a_declared_length" \
    sed -i 's/^    return bool(UPLOAD_PATH_RE\.match(path) or PROP_UPLOAD_PATH_RE\.match(path) or UNIVERSE_UPLOAD_PATH_RE\.match(path))$/    return bool(UPLOAD_PATH_RE.match(path) or UNIVERSE_UPLOAD_PATH_RE.match(path))  # MUTATED/'

# 614: props and places are not deleted while a run of the library is in progress
test_mutation 614 "props deletes wait for the run" \
    "api/prop_routes.py" \
    "tests/test_props_api.py::test_deletes_are_refused_while_a_run_is_in_progress" \
    sed -i 's/^    await cast_api\._refuse_during_runs(library, episode_id, "its props and places can be deleted")$/    pass  # MUTATED/'

# 615: a prop or place with a photo: the rights questions are answered before anything is kept
test_mutation 615 "prop with a photo: rights attestation" \
    "api/prop_routes.py" \
    "tests/test_props_api.py::test_a_photo_needs_the_rights_attestation" \
    sed -i '/^async def create_prop_with_photo(/,/^create_prop_with_photo\.allow_members = True$/ s/cast_store\.validate_attestation, rights,/(lambda r, d, c, n: {"rights": r, "depicts_real_person": d, "likeness_consent": c, "note": n}), rights,/'

# 616: an image file shared by a cast picture and a prop photo stays while either uses it
test_mutation 616 "shared image file stays while a prop photo uses it" \
    "hfvg/cast_store.py" \
    "tests/test_prop_store.py::test_a_file_shared_by_a_cast_picture_and_a_prop_photo_stays_until_neither_uses_it" \
    sed -i 's/"SELECT 1 FROM prop_images WHERE sha256 = ? UNION ALL "/"SELECT 1 FROM prop_images WHERE 0 AND sha256 = ? UNION ALL "/'

# 617: a shot's place and props send their photos with the shot
test_mutation 617 "picked props send their photos" \
    "hfvg/cast_plan.py" \
    "tests/test_props_plan.py::test_a_shot_with_a_place_and_a_prop_gets_their_photos_and_descriptions" \
    sed -i 's/^        things\.append({"name": item\["name"\], "images": photos})$/        things.append({"name": item["name"], "images": []})  # MUTATED/'

# 618: a prop picked as the place (or the other way round) refuses the plan
test_mutation 618 "a prop is not a place" \
    "hfvg/cast_plan.py" \
    "tests/test_props_plan.py::test_unknown_ids_and_the_wrong_kind_refuse_the_plan" \
    sed -i 's/^        if item\["kind"\] != kind:$/        if False:  # MUTATED/'

# 619: the still prompt carries each picked place's and prop's description
test_mutation 619 "still prompt carries the props descriptions" \
    "hfvg/cast_prompt.py" \
    "tests/test_props_plan.py::test_the_still_prompt_gets_the_descriptions_after_the_cast_once" \
    sed -i 's/^    missing_props = \[p for p in prop_entries(shot_meta) if _norm(p\["clause"\]) not in _norm(out)\]$/    missing_props = []  # MUTATED/'

# 620: the preflight measures the clip prompt with the props keep line the clip submit appends
test_mutation 620 "preflight measures the clip prompt with the keep line" \
    "hfvg/preflight.py" \
    "tests/test_props_plan.py::test_the_preflight_measures_the_clip_prompt_with_the_keep_line" \
    sed -i 's/^        "clip_prompt": _with_props_lock(shot\.get("clip_prompt") or shot\.get("prompt") or "", shot\.get("shot_meta")),$/        "clip_prompt": shot.get("clip_prompt") or shot.get("prompt") or "",  # MUTATED/'

# 621: the Props & places add form only for whoever may change the library
test_mutation 621 "props add form only for who may change the library" \
    "web/lib/props.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[props.test.mjs]" \
    sed -i 's/^    shown: Boolean(view?\.can_edit) && count < (view?\.limits?\.max_items ?? 0),$/    shown: count < (view?.limits?.max_items ?? 0),  \/\/ MUTATED/'

# 622: a prop or place photo gets the picture checks (type, size) before it is sent
test_mutation 622 "prop photo: picture checks before upload" \
    "web/lib/props.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[props.test.mjs]" \
    sed -i 's/^  if (picture) return picture;$/  if (false) return picture;  \/\/ MUTATED/'

# 623: a prop or place photo needs the rights answer before it is sent
test_mutation 623 "prop photo: rights answer before upload" \
    "web/lib/props.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[props.test.mjs]" \
    sed -i 's/^  return rightsProblem(answers);$/  return null;  \/\/ MUTATED/'

# 624: a shot plan save sends only the picks that changed
test_mutation 624 "shot plan save sends only changed picks" \
    "web/lib/props.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[props.test.mjs]" \
    sed -i 's/^  return JSON\.stringify(a ?? \[\]) === JSON\.stringify(b ?? \[\]);$/  return false;  \/\/ MUTATED/'

# 625: the editor shows the unsaved edit of a field, not the saved value
test_mutation 625 "shot plan editor shows the unsaved edit" \
    "web/lib/props.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[props.test.mjs]" \
    sed -i 's/^  return draft && field in draft ? draft\[field\] : shotDraft(shot)\[field\];$/  return shotDraft(shot)[field];  \/\/ MUTATED/'

# 626: a shot without a picture prompt cannot be saved
test_mutation 626 "shot plan save needs a picture prompt" \
    "web/lib/props.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[props.test.mjs]" \
    sed -i "s/^    if (draft && 'prompt' in draft && !String(draft\.prompt ?? '')\.trim()) return/    if (false) return/"

# 627: the clip plans leave the prompt out for whoever may not see the episode's cast
test_mutation 627 "clip plans: prompts only for who may see the cast" \
    "api/main.py" \
    "tests/test_member_studio_reads.py::test_clip_plans_leave_the_prompt_out_for_who_may_not_see_the_cast" \
    sed -i '/^async def get_clip_plans(/,/^get_clip_plans\.allow_members = True$/ s/^    if not await cast_routes\.may_see_episode_cast(episode_id, authorization, studio_admin_token):$/    if False:  # MUTATED/'

# 628: ... and the fail-if lines read from it
test_mutation 628 "clip plans: fail-if lines only for who may see the cast" \
    "api/main.py" \
    "tests/test_member_studio_reads.py::test_clip_plans_leave_the_prompt_out_for_who_may_not_see_the_cast" \
    sed -i 's/^\(                      "clip_prompt": None, "clip_prompt_is_still_prompt": None, \)"qc_fail_if": \[\],$/\1"qc_fail_if": list(row.get("qc_fail_if") or []),  # MUTATED/'

# 629: the clip plans of an episode without a run answer 404
test_mutation 629 "clip plans: 404 without a run" \
    "api/main.py" \
    "tests/test_member_studio_reads.py::test_clip_plans_of_an_episode_without_a_run_answer_404" \
    sed -i '/^async def get_clip_plans(/,/^get_clip_plans\.allow_members = True$/ s/^        if isinstance(e, RPCError) and e\.status == RPCStatusCode\.NOT_FOUND:$/        if False:  # MUTATED/'

# 630: the audit trail's details only for whoever may see the episode's cast
test_mutation 630 "audit details only for who may see the cast" \
    "api/main.py" \
    "tests/test_member_studio_reads.py::test_the_audit_trail_leaves_the_details_out_for_who_may_not_see_the_cast" \
    sed -i 's/^                    "details": None if cast_hidden else row\[3\],$/                    "details": row[3],  # MUTATED/'

# 631: the shots' QC results only for whoever may see the episode's cast
test_mutation 631 "shots: QC results only for who may see the cast" \
    "api/main.py" \
    "tests/test_member_studio_reads.py::test_shots_leave_the_qc_results_out_for_who_may_not_see_the_cast" \
    sed -i 's/^                    "qc_results": {} if cast_hidden else qc_results,$/                    "qc_results": qc_results,  # MUTATED/'

# 632: the run state's failed shot errors only for whoever may see the episode's cast
test_mutation 632 "run state: failed shot errors only for who may see the cast" \
    "api/main.py" \
    "tests/test_member_studio_reads.py::test_the_run_state_leaves_out_failed_shot_errors_and_qc_lines_for_who_may_not_see_the_cast" \
    sed -i 's/^_FAILED_SHOT_FIELDS = ("shot_id", "status")$/_FAILED_SHOT_FIELDS = ("shot_id", "status", "reason")  # MUTATED/'

# 633: ... and of each shot's outcome only its status, picture and clip
test_mutation 633 "run state: shot outcomes cut for who may not see the cast" \
    "api/main.py" \
    "tests/test_member_studio_reads.py::test_the_run_state_leaves_out_failed_shot_errors_and_qc_lines_for_who_may_not_see_the_cast" \
    sed -i 's/^            {sid: {k: o\[k\] for k in _OUTCOME_FIELDS if k in o} if isinstance(o, dict) else {}$/            {sid: o if isinstance(o, dict) else {}  # MUTATED/'

# 634: ... checked even when no picture was turned down
test_mutation 634 "run state: the cast check runs for failed shots and outcomes too" \
    "api/main.py" \
    "tests/test_member_studio_reads.py::test_the_run_state_leaves_out_failed_shot_errors_and_qc_lines_for_who_may_not_see_the_cast" \
    sed -i 's/^    if ((rejection_reasons or blank != (failed_shots, shot_outcomes))$/    if ((rejection_reasons)  # MUTATED/'

# 635: an update the worker does not know yet answers a plain 409
test_mutation 635 "unknown update: plain 409" \
    "api/main.py" \
    "tests/test_shot_plan_api.py::test_a_worker_without_replan_shots_answers_a_plain_409" \
    sed -i "s/^    if str(getattr(cause, \"message\", text))\.startswith(f\"Update handler for '{update}' expected but not found\"):\$/    if False:  # MUTATED/"

# 636: ... read from the error's message, as a real older worker sends it (str() starts with its type)
test_mutation 636 "unknown update: matched on the SDK's message" \
    "api/main.py" \
    "tests/test_shot_plan_api.py::test_an_older_worker_turns_the_change_down_with_a_plain_409" \
    sed -i "s/^    if str(getattr(cause, \"message\", text))\.startswith(\(.*\)\$/    if text.startswith(\1  # MUTATED/"

# 637: a decision's chip says who it waits on to whoever may not take it
test_mutation 637 "gate chip: neutral for who may not decide" \
    "web/lib/next-step.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[next-step.test.mjs]" \
    sed -i "s/^  return waitingOn ? .*/  return { label: 'Waiting for you', tone: 'todo' };  \/\/ MUTATED/"

# 638: ... that is, whoever may not take the step
test_mutation 638 "gate chip: who waits on the owner" \
    "web/lib/next-step.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[next-step.test.mjs]" \
    sed -i "s/^  return canAct ? null : ownerName || 'the owner';\$/  return null;  \/\/ MUTATED/"

# 639: a Universe only for who may see it: everyone else gets the 404 a missing one gets
test_mutation 639 "universe: hidden from who may not see it" \
    "api/world_routes.py" \
    "tests/test_world_api.py::test_another_member_gets_the_404_a_missing_universe_gets" \
    sed -i 's/^    if not await cast_api\._may_see_series(series, user_id, is_admin):$/    if False:  # MUTATED/'

# 640: ... and changed only by its owner or an admin (an episode editor sees it, nothing more)
test_mutation 640 "universe: only its owner or an admin changes it" \
    "api/world_routes.py" \
    "tests/test_world_api.py::test_episode_editors_see_the_universe_but_do_not_change_it" \
    sed -i 's/^    if who\["can_edit"\]:$/    if True:  # MUTATED/'

# 641: "Used in N episodes" counts each episode once per item, not each shot
test_mutation 641 "universe: used-in counts episodes, not shots" \
    "hfvg/world_store.py" \
    "tests/test_world_store.py::test_used_in_counts_each_episode_once_per_item_and_tolerates_bad_files" \
    sed -i 's/^        for slug in {\*usage\["places"\], \*usage\["props"\]}:$/        for slug in [s for shot in shot_usage(episode_id) for s in [shot["place"], *shot["props"]] if s]:  # MUTATED/'

# 642: a draft without a Universe asks the model byte for byte what it asked before
test_mutation 642 "draft: nothing added without a Universe" \
    "api/main.py" \
    "tests/test_world_api.py::test_a_draft_without_a_universe_asks_the_model_exactly_what_it_asked_before" \
    sed -i 's/^\( *studio_admin_token) if request\.world_id else \)None)$/\1{"context": "", "names": None})  # MUTATED/'

# 643: a locked look whose pictures changed since the lock reads "Look changed since lock"
test_mutation 643 "consistency: a changed lock shows" \
    "web/lib/consistency.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[consistency.test.mjs]" \
    sed -i "s/^  if (version\.locked && (version\.problems ?? \[\])\.length > 0) return BADGES\.drift;\$/  if (false) return BADGES.drift;  \/\/ MUTATED/"

# 644: a drafted character takes the Universe character of its name, unless two share the name
test_mutation 644 "consistency: a shared name is not auto-mapped" \
    "web/lib/consistency.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[consistency.test.mjs]" \
    sed -i "s/^    byName\.set(key, byName\.has(key) ? null : c\.slug);\$/    byName.set(key, c.slug);  \/\/ MUTATED/"

# 645: a character's saved voice is changed only by the Universe's owner or an admin
test_mutation 645 "voices: only the owner saves a character's voice" \
    "api/world_routes.py" \
    "tests/test_world_api.py::test_saving_a_picked_voice_calls_no_provider_and_only_owners_see_it" \
    sed -i '/^async def save_character_voice(/,/^save_character_voice\.allow_members = True$/ s/^    who = await _editor(series_id, authorization, studio_admin_token)$/    who = await _viewer(series_id, authorization, studio_admin_token)  # MUTATED/'

# 646: in a Universe, a speaker named like one of its characters starts with that character's saved voice
test_mutation 646 "wizard: speakers start with the saved voice" \
    "web/lib/wizard.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[wizard.test.mjs]" \
    sed -i "s/^    const voice = slot\.role === 'narrator' ? narrator : slot\.role === 'speaker' ? byName\.get(sameName(slot\.speaker)) : null;\$/    const voice = slot.role === 'narrator' ? narrator : null;  \/\/ MUTATED/"

# 647: an episode in a Universe does not start before every look it uses is locked
test_mutation 647 "lock: the start waits for locked looks" \
    "api/main.py" \
    "tests/test_world_api.py::test_a_universe_episode_does_not_start_before_every_look_it_uses_is_locked" \
    sed -i 's/^    await _refuse_unlocked_universe_cast(request\.episode_id, "start")$/    pass  # MUTATED/'

# 648: ... nor starts again
test_mutation 648 "lock: start again waits for locked looks" \
    "api/main.py" \
    "tests/test_world_api.py::test_a_universe_episode_does_not_start_again_before_its_looks_are_locked" \
    sed -i 's/^    await _refuse_unlocked_universe_cast(episode_id, "start")$/    pass  # MUTATED/'

# 649: ... nor has its shot plan approved
test_mutation 649 "lock: the shot plan approval waits for locked looks" \
    "api/main.py" \
    "tests/test_world_api.py::test_a_universe_episode_waits_for_locked_looks_before_its_shot_plan" \
    sed -i 's/^                await _refuse_unlocked_universe_cast(episode_id)$/                pass  # MUTATED/'

# 650: ... nor puts a character without a locked look in a shot while the run waits at the shot plan
test_mutation 650 "lock: picks at the shot plan need a locked look" \
    "api/shot_plan_routes.py" \
    "tests/test_world_api.py::test_at_the_shot_plan_a_universe_episode_takes_only_characters_with_a_locked_look" \
    sed -i 's/^            if unlocked:$/            if False:  # MUTATED/'

# 651: an episode's Universe, strip and locks only for who may see its cast
test_mutation 651 "episode strip: only for who may see the cast" \
    "api/world_routes.py" \
    "tests/test_world_api.py::test_the_episode_universe_view_shows_the_strip_only_to_who_may_see_the_cast" \
    sed -i 's/^    if not await cast_api\._may_see(library, user_id, is_admin):$/    if False:  # MUTATED/'

# 652: reference photos and open mood boards only for the Universe's owner and admins
test_mutation 652 "universe images: references only for the owner" \
    "api/world_routes.py" \
    "tests/test_world_api.py::test_universe_images_follow_who_may_see_them" \
    sed -i 's/^    if who\["can_edit"\] or image\.get("board_status") == "approved":$/    if True:  # MUTATED/'

# 653: a worker older than live mood boards gets the owner a plain 409 before any price is asked or anything charged
test_mutation 653 "mood board: an older worker is a plain 409" \
    "api/world_routes.py" \
    "tests/test_world_api.py::test_a_live_board_without_a_worker_for_it_is_a_plain_409_before_anything_is_asked_or_charged" \
    sed -i '/^async def _board_worker_problem() /,/^    return None$/ s/^    if not polling:$/    if False:  # MUTATED/'

# 654: the story bible and style notes go into a draft only for the Universe's owner and admins
test_mutation 654 "draft: bible and style notes only for the owner" \
    "api/world_routes.py" \
    "tests/test_world_api.py::test_a_draft_in_a_universe_is_written_with_its_context" \
    sed -i 's/include_private=who\["can_edit"\])$/include_private=True)  # MUTATED/'

# 655: the episode page takes who may act from the episode's Universe view
test_mutation 655 "episode viewer: may act only when the API says so" \
    "web/lib/next-step.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[next-step.test.mjs]" \
    sed -i "s/^    canAct: info\.can_act === true,\$/    canAct: true,  \/\/ MUTATED/"

# 656: the start request kept for an episode that waits for its looks starts only that episode
test_mutation 656 "kept start: only for its own episode" \
    "web/lib/world.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[world.test.mjs]" \
    sed -i "s/^  if (!body || typeof body !== 'object' || body\.episode_id !== episodeId) return null;\$/  if (!body || typeof body !== 'object') return null;  \/\/ MUTATED/"

# 657: a Universe reference photo upload is counted against the size limit before its form is parsed
test_mutation 657 "universe reference photo uploads: size limit" \
    "api/cast_routes.py" \
    "tests/test_world_api.py::test_the_size_limit_counts_a_universe_upload_without_a_declared_length[/api/worlds/sr_000000000000/photos-True]" \
    sed -i 's/^    return bool(UPLOAD_PATH_RE\.match(path) or PROP_UPLOAD_PATH_RE\.match(path) or UNIVERSE_UPLOAD_PATH_RE\.match(path))$/    return bool(UPLOAD_PATH_RE.match(path) or PROP_UPLOAD_PATH_RE.match(path))  # MUTATED/'

# 658: a live mood board picture whose provider estimate is above its approved share is refused before any spend
test_mutation 658 "mood board: estimates guard before each picture" \
    "hfvg/activities/universe_board.py" \
    "tests/test_universe_board.py::test_live_estimate_above_the_approved_share_spends_nothing" \
    sed -i 's/^            if estimated_usd > job\["approved_usd_micros"\]:$/            if False:  # MUTATED/'

# 659: ... and passes the balance gate before anything is reserved
test_mutation 659 "mood board: balance gate before each picture" \
    "hfvg/activities/universe_board.py" \
    "tests/test_universe_board.py::test_live_balance_gate_spends_nothing" \
    sed -i '/^async def _generate_live(/,/^    finally:$/ s/^            if not passed:$/            if False:  # MUTATED/'

# 660: a paid picture's job ledger row is in the Universe owner's name (dashboard, cost truth)
test_mutation 660 "mood board: ledger row in the owner's name" \
    "hfvg/activities/universe_board.py" \
    "tests/test_universe_board.py::test_live_success_reserves_submits_commits_records_the_ledger_and_keeps_the_picture" \
    sed -i 's/^                                            user_id=job\["owner_user_id"\])$/                                            user_id=None)  # MUTATED/'

# 661: cost truth counts the U1_mood_board line as the mood board stage
test_mutation 661 "mood board: cost truth stage" \
    "hfvg/cost_report.py" \
    "tests/test_universe_board.py::test_live_success_reserves_submits_commits_records_the_ledger_and_keeps_the_picture" \
    sed -i 's/^    "U1_mood_board": "mood_boards",$/    "U1_mood_board": "stills",  # MUTATED/'

# 662: a board picture the provider has not finished goes to the reconciler as a mood board job
test_mutation 662 "mood board: reconciler routes uboard- jobs" \
    "hfvg/activities/reconcile.py" \
    "tests/test_universe_board.py::test_poll_exhaustion_keeps_the_holds_and_the_reconciler_settles" \
    sed -i '/^    if job_id\.startswith("uboard-"):$/{n;s/^        return "universe_board"$/        return "cast_sheet"  # MUTATED/}'

# 663: the API starts a live board only within the total the owner approved
test_mutation 663 "mood board: the approved total" \
    "api/world_routes.py" \
    "tests/test_world_api.py::test_a_live_board_is_priced_by_the_provider_checked_and_handed_to_the_worker" \
    sed -i '/^async def _start_live_board(/,/^    return {"board": None, "request": made/ s/^    if total > approved:$/    if False:  # MUTATED/'

# 664: ... and within what the Universe's mood board budget has left before its stop
test_mutation 664 "mood board: the budget line before the start" \
    "api/world_routes.py" \
    "tests/test_world_api.py::test_a_live_board_is_priced_by_the_provider_checked_and_handed_to_the_worker" \
    sed -i '/^async def _start_live_board(/,/^    return {"board": None, "request": made/ s/^    if total > budget\["available_usd_micros"\]:$/    if False:  # MUTATED/'

# 665: ... only with a recorded balance (GC.01)
test_mutation 665 "mood board: GC.01 before the start" \
    "api/world_routes.py" \
    "tests/test_world_api.py::test_a_live_board_is_priced_by_the_provider_checked_and_handed_to_the_worker" \
    sed -i '/^async def _start_live_board(/,/^    return {"board": None, "request": made/ s/^    if not fresh\.get("ok"):$/    if False:  # MUTATED/'

# 666: ... and only past the balance gate
test_mutation 666 "mood board: balance gate before the start" \
    "api/world_routes.py" \
    "tests/test_world_api.py::test_a_live_board_is_priced_by_the_provider_checked_and_handed_to_the_worker" \
    sed -i '/^async def _start_live_board(/,/^    return {"board": None, "request": made/ s/^    if not passed:$/    if False:  # MUTATED/'

# 667: a live board that stopped early keeps the pictures that were paid for
test_mutation 667 "mood board: paid pictures are kept" \
    "hfvg/world_store.py" \
    "tests/test_world_store.py::test_a_live_board_keeps_every_picture_that_was_made" \
    sed -i 's/^    elif not made:$/    elif True:  # MUTATED/'

# 668: the Universe page follows a live board while the worker makes it
test_mutation 668 "mood board: the page follows the board being made" \
    "web/lib/world.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[world.test.mjs]" \
    sed -i "s/^  if (request\.status === 'making') {\$/  if (false) {  \/\/ MUTATED/"

# 669: the live estimate shows what the Universe's mood board budget has left before anything is spent
test_mutation 669 "mood board: the estimate shows the budget left" \
    "web/lib/world.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[world.test.mjs]" \
    sed -i "s/^  if (estimate\.budget) {\$/  if (false) {  \/\/ MUTATED/"

# ---- An episode's prompts reach only admins, its Universe's owner and whoever may change it
# (docs/AUTHENTICATION.md): the editor of another episode of the Universe gets them stripped. Ids 670-685

# 670: the prompt rule is the episode's, not the series cast's (an editor of another episode sees the cast)
test_mutation 670 "prompts: per episode, not per series" \
    "api/cast_routes.py" \
    "tests/test_editor_prompt_isolation.py::test_the_shots_leave_another_episode_s_prompts_and_qc_results_out_for_its_universe_editors" \
    sed -i 's/^    return await _may_see_prompts(_episode_id(episode_id), user_id, is_admin)$/    return await _may_see(await _library(_episode_id(episode_id)), user_id, is_admin)  # MUTATED/'

# 671: the Universe's owner reads the prompts of every episode in it
test_mutation 671 "prompts: the Universe owner reads them" \
    "api/cast_routes.py" \
    "tests/test_editor_prompt_isolation.py::test_the_cast_gives_the_editor_of_another_episode_its_shots_without_their_prompts" \
    sed -i 's/^    return library\[0\] == "series" and _owns_series(await _call(cast_store\.get_series, library\[1\]), user_id)$/    return False  # MUTATED/'

# 672: whoever may change the episode reads its prompts
test_mutation 672 "prompts: whoever may change the episode reads them" \
    "api/cast_routes.py" \
    "tests/test_editor_prompt_isolation.py::test_the_cast_gives_the_editor_of_another_episode_its_shots_without_their_prompts" \
    sed -i 's/^    if is_admin or await _may_change_one_of(\[episode_id\], user_id):$/    if is_admin:  # MUTATED/'

# 673: admins read every episode's prompts
test_mutation 673 "prompts: admins read them" \
    "api/cast_routes.py" \
    "tests/test_editor_prompt_isolation.py::test_the_cast_gives_the_editor_of_another_episode_its_shots_without_their_prompts" \
    sed -i 's/^    if is_admin or await _may_change_one_of(\[episode_id\], user_id):$/    if await _may_change_one_of([episode_id], user_id):  # MUTATED/'

# 674: the cast leaves each shot's prompt out for who may not read it
test_mutation 674 "cast: no shot prompt for who may not read it" \
    "api/cast_routes.py" \
    "tests/test_editor_prompt_isolation.py::test_the_cast_gives_the_editor_of_another_episode_its_shots_without_their_prompts" \
    sed -i 's/^        shots\.append({"shot_id": sid, "prompt": None if hide_prompts else str(item\.get("prompt") or "")\[:240\],$/        shots.append({"shot_id": sid, "prompt": str(item.get("prompt") or "")[:240],  # MUTATED/'

# 675: ... decided by the prompt rule
test_mutation 675 "cast: prompts_hidden from the prompt rule" \
    "api/cast_routes.py" \
    "tests/test_editor_prompt_isolation.py::test_the_cast_gives_the_editor_of_another_episode_its_shots_without_their_prompts" \
    sed -i 's/^    prompts_hidden = not await _may_see_prompts(episode_id, user_id, is_admin)$/    prompts_hidden = False  # MUTATED/'

# 676: ... and handed to the shots view
test_mutation 676 "cast: the shots view gets prompts_hidden" \
    "api/cast_routes.py" \
    "tests/test_editor_prompt_isolation.py::test_the_cast_gives_the_editor_of_another_episode_its_shots_without_their_prompts" \
    sed -i 's/^        "shots": await asyncio\.to_thread(_shots_view, episode_id, prompts_hidden),$/        "shots": await asyncio.to_thread(_shots_view, episode_id),  # MUTATED/'

# 677: the cast does not quote a shots.json that cannot be read to who may not read its prompts
test_mutation 677 "cast: no detail of an unreadable shots.json" \
    "api/cast_routes.py" \
    "tests/test_editor_prompt_isolation.py::test_the_cast_does_not_quote_another_episode_s_shots_json_that_cannot_be_read" \
    sed -i 's/^                "error": "shots\.json cannot be read" if hide_prompts else f"shots\.json cannot be read: {e}"}$/                "error": f"shots.json cannot be read: {e}"}  # MUTATED/'

# 678: the shot plan's prompts_hidden comes from the prompt rule
test_mutation 678 "shot plan: prompts_hidden from the prompt rule" \
    "api/shot_plan_routes.py" \
    "tests/test_editor_prompt_isolation.py::test_the_shot_plan_gives_the_editor_of_another_episode_no_prompts_prompt_edits_or_notes" \
    sed -i 's/^    prompts_hidden = not await cast_api\._may_see_prompts(episode_id, user_id, is_admin)$/    prompts_hidden = False  # MUTATED/'

# 679: ... and reaches the plan
test_mutation 679 "shot plan: the plan gets prompts_hidden" \
    "api/shot_plan_routes.py" \
    "tests/test_editor_prompt_isolation.py::test_the_shot_plan_gives_the_editor_of_another_episode_no_prompts_prompt_edits_or_notes" \
    sed -i 's/^    plan = await asyncio\.to_thread(_plan, episode_id, history, prompts_hidden)$/    plan = await asyncio.to_thread(_plan, episode_id, history)  # MUTATED/'

# 680: the plan leaves the still, end and clip prompts out
test_mutation 680 "shot plan: no prompts for who may not read them" \
    "api/shot_plan_routes.py" \
    "tests/test_editor_prompt_isolation.py::test_the_shot_plan_gives_the_editor_of_another_episode_no_prompts_prompt_edits_or_notes" \
    sed -i 's/^        prompts = ({"prompt": None, "end_prompt": None, "clip_prompt": None} if hide_prompts else$/        prompts = ({"prompt": None, "end_prompt": None, "clip_prompt": None} if False else  # MUTATED/'

# 681: ... and the edit history without its text
test_mutation 681 "shot plan: the history without its text" \
    "api/shot_plan_routes.py" \
    "tests/test_editor_prompt_isolation.py::test_the_shot_plan_gives_the_editor_of_another_episode_no_prompts_prompt_edits_or_notes" \
    sed -i 's/^        history = \[_without_text(row) for row in history\]$/        history = list(history)  # MUTATED/'

# 682: a prompt edit keeps no old or new text
test_mutation 682 "shot plan: a prompt edit without its old and new text" \
    "api/shot_plan_routes.py" \
    "tests/test_editor_prompt_isolation.py::test_the_shot_plan_gives_the_editor_of_another_episode_no_prompts_prompt_edits_or_notes" \
    sed -i 's/^    text = row\["field"\] in shot_plan_edits\.TEXT_FIELDS$/    text = False  # MUTATED/'

# 683: an edit keeps no note
test_mutation 683 "shot plan: an edit without its note" \
    "api/shot_plan_routes.py" \
    "tests/test_editor_prompt_isolation.py::test_the_shot_plan_gives_the_editor_of_another_episode_no_prompts_prompt_edits_or_notes" \
    sed -i 's/^    return {\*\*row, "old": None if text else row\["old"\], "new": None if text else row\["new"\], "note": None}$/    return {**row, "old": None if text else row["old"], "new": None if text else row["new"]}  # MUTATED/'

# 684: the shot plan does not quote a shots.json that cannot be planned to who may not read its prompts
test_mutation 684 "shot plan: no detail of a shots.json that cannot be planned" \
    "api/shot_plan_routes.py" \
    "tests/test_editor_prompt_isolation.py::test_the_shot_plan_does_not_quote_another_episode_s_shots_json_that_cannot_be_planned" \
    sed -i 's/^        error = "shots\.json cannot be planned" if hide_prompts else f"shots\.json cannot be planned: {e}"$/        error = f"shots.json cannot be planned: {e}"  # MUTATED/'

# 685: the preflight does not say why an uploaded shots.json cannot be read to who may not read its prompts
test_mutation 685 "preflight: no detail of an unreadable shots.json" \
    "api/main.py" \
    "tests/test_editor_prompt_isolation.py::test_the_preflight_does_not_quote_another_episode_s_shots_json_that_cannot_be_read" \
    sed -i '/^async def preflight_episode(/,/^preflight_episode\.allow_members = True$/ s/^            if not await cast_routes\.may_see_episode_cast(episode_id, authorization, studio_admin_token):$/            if False:  # MUTATED/'

# ---- Creation flow fixes (docs/CREATION-FLOW-FIXES.md, docs/CONCEPT-FRAMES.md): a shot's first frames
# pass the estimate, the balance gate and the job ledger, and a pick never replaces what it must not;
# small reference pictures are kept and upscaled; a Universe's story and its reference list stay the
# owner's. Ids 686-709

# 686: the worker pays for no first frame above the price the owner approved
test_mutation 686 "first frames: the provider's estimate within the approval" \
    "hfvg/activities/concept_frame.py" \
    "tests/test_concept_frames_activity.py::test_live_estimate_above_the_approved_share_spends_nothing" \
    sed -i 's/^            if estimated_usd > job\["approved_usd_micros"\]:$/            if False:  # MUTATED/'

# 687: ... nor past the balance gate
test_mutation 687 "first frames: the balance gate before each picture" \
    "hfvg/activities/concept_frame.py" \
    "tests/test_concept_frames_activity.py::test_live_balance_gate_spends_nothing" \
    sed -i 's/^            if not passed:$/            if False:  # MUTATED/'

# 688: a paid first frame's job ledger row belongs to the episode's owner
test_mutation 688 "first frames: the ledger row names the episode's owner" \
    "hfvg/activities/concept_frame.py" \
    "tests/test_concept_frames_activity.py::test_live_success_reserves_submits_commits_records_the_ledger_and_keeps_the_picture" \
    sed -i 's/^                                            estimated_usd, user_id=await get_episode_user_id(db_path, episode_id))$/                                            estimated_usd, user_id=None)  # MUTATED/'

# 689: the reconciler settles a first frame option's holds with its own activity
test_mutation 689 "first frames: the reconciler knows cframe- jobs" \
    "hfvg/activities/reconcile.py" \
    "tests/test_concept_frames_activity.py::test_the_reconcile_workflow_settles_first_frame_options" \
    sed -i '/^    if job_id\.startswith("cframe-"):$/{n;s/^        return "concept_frame"$/        return "universe_board"  # MUTATED/}'

# 690: the API starts no live round above the total the owner approved
test_mutation 690 "first frames: the round within the approved total" \
    "api/concept_frame_routes.py" \
    "tests/test_concept_frames_api.py::test_live_first_frames_above_the_approved_total_make_nothing" \
    sed -i '/^async def _start_live(/,/^    return {"round": made/ s/^    if total > approved:$/    if False:  # MUTATED/'

# 691: ... nor past the draft pictures budget line
test_mutation 691 "first frames: the draft budget line before the round" \
    "api/concept_frame_routes.py" \
    "tests/test_concept_frames_api.py::test_live_first_frames_stop_at_the_draft_budget_line" \
    sed -i 's/^    if total > budget\["available_usd_micros"\]:$/    if False:  # MUTATED/'

# 692: ... nor on a stale recorded balance (GC.01)
test_mutation 692 "first frames: a fresh recorded balance (GC.01)" \
    "api/concept_frame_routes.py" \
    "tests/test_concept_frames_api.py::test_live_first_frames_need_a_fresh_balance_and_pass_the_balance_gate" \
    sed -i 's/^    if not fresh\.get("ok"):$/    if False:  # MUTATED/'

# 693: ... nor past the balance gate
test_mutation 693 "first frames: the balance gate before the round" \
    "api/concept_frame_routes.py" \
    "tests/test_concept_frames_api.py::test_live_first_frames_need_a_fresh_balance_and_pass_the_balance_gate" \
    sed -i '/^async def _start_live(/,/^    return {"round": made/ s/^    if not passed:$/    if False:  # MUTATED/'

# 694: ... nor while no worker polls the first frames queue
test_mutation 694 "first frames: a worker polls the first frames queue" \
    "api/concept_frame_routes.py" \
    "tests/test_concept_frames_api.py::test_live_first_frames_need_a_worker_that_makes_them" \
    sed -i 's/^    if problem:$/    if False:  # MUTATED/'

# 695: ... nor for an episode that is not in live mode
test_mutation 695 "first frames: live rounds need live mode" \
    "api/concept_frame_routes.py" \
    "tests/test_concept_frames_api.py::test_live_first_frames_need_live_mode" \
    sed -i 's/^    if not await cast_api\._live_mode(episode_id):$/    if False:  # MUTATED/'

# 696: an option made from an earlier version of the shot is not picked
test_mutation 696 "first frames: no pick of an option the shot changed since" \
    "hfvg/concept_frames.py" \
    "tests/test_concept_frames_api.py::test_a_pick_from_an_earlier_version_of_the_shot_or_over_a_hand_set_frame_is_refused" \
    sed -i 's/^    if shot_brief(ctx, shot_id, live=live)\.sha() != row\["brief_sha"\]:$/    if False:  # MUTATED/'

# 697: a start frame set in the shot list by hand is never replaced by a pick
test_mutation 697 "first frames: a hand-set start frame stays" \
    "hfvg/concept_frames.py" \
    "tests/test_concept_frames_api.py::test_a_pick_from_an_earlier_version_of_the_shot_or_over_a_hand_set_frame_is_refused" \
    sed -i '/^def pick(/,/^    return shot_view/ s/^    if current is not None and not picked_here(current):$/    if False:  # MUTATED/'

# 698: a live studio never picks a dry-run stand-in
test_mutation 698 "first frames: no dry-run stand-in picked live" \
    "hfvg/concept_frames.py" \
    "tests/test_concept_frames_api.py::test_live_never_picks_a_dry_run_stand_in" \
    sed -i 's/^    if live and row\["placeholder"\]:$/    if False:  # MUTATED/'

# 699: the page turns the make and pick buttons off while a round is being made
test_mutation 699 "first frames page: nothing new while a round is made" \
    "web/lib/frames.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[frames.test.mjs]" \
    sed -i "s/^  if (shot?\.making) return 'Turns on once the options being made are ready\.';\$/  \/\/ MUTATED/"

# 700: ... and checks again until it is ready
test_mutation 700 "first frames page: polls while a round is made" \
    "web/lib/frames.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[frames.test.mjs]" \
    sed -i "s/^  return (view?\.shots ?? \[\])\.some((s) => s\.making);\$/  return false;  \/\/ MUTATED/"

# 701: a picture under the floor (128 px on its short side) is still refused
test_mutation 701 "small references: the floor stays" \
    "hfvg/cast_store.py" \
    "tests/test_cast_api.py::test_bad_uploads_are_refused[data3-small.png-image/png-The image is 100x900 px; each side must be at least 128 px]" \
    sed -i 's/^    if min(width, height) < min_px:$/    if False:  # MUTATED/'

# 702: a small picture is kept with the plain note
test_mutation 702 "small references: the plain note" \
    "hfvg/cast_store.py" \
    "tests/test_cast_api.py::test_small_pictures_from_the_web_are_kept_with_a_plain_note" \
    sed -i 's/^    if short <= 0 or short >= sharpen_below_px():$/    if True:  # MUTATED/'

# 703: ... and upscaled before a model sees it
test_mutation 703 "small references: upscaled for the models" \
    "hfvg/image_normalize.py" \
    "tests/test_small_references.py::test_a_small_reference_is_upscaled_for_the_models_and_the_original_is_kept[size0-expected0]" \
    sed -i 's/^        upscale = min(probe\.size) < REF_MIN_SHORT_SIDE$/        upscale = False  # MUTATED/'

# 704: only the Universe's owner (or an admin) writes its story
test_mutation 704 "story first: the story is the owner's" \
    "api/world_routes.py" \
    "tests/test_world_api.py::test_only_the_owner_and_admins_see_and_change_the_story_and_its_list" \
    sed -i '/^async def save_world_story(/,/^save_world_story\.allow_members = True$/ s/^    who = await _editor(series_id, authorization, studio_admin_token)$/    who = {"actor": None}  # MUTATED/'

# 705: ... makes its reference list
test_mutation 705 "story first: the reference list is the owner's" \
    "api/world_routes.py" \
    "tests/test_world_api.py::test_only_the_owner_and_admins_see_and_change_the_story_and_its_list" \
    sed -i '/^async def make_world_checklist(/,/^make_world_checklist\.allow_members = True$/ s/^    who = await _editor(series_id, authorization, studio_admin_token)$/    who = {"actor": None, "user_id": None}  # MUTATED/'

# 706: ... and adds items to it
test_mutation 706 "story first: list items are the owner's" \
    "api/world_routes.py" \
    "tests/test_world_api.py::test_only_the_owner_and_admins_see_and_change_the_story_and_its_list" \
    sed -i '/^async def add_world_checklist_item(/,/^add_world_checklist_item\.allow_members = True$/ s/^    who = await _editor(series_id, authorization, studio_admin_token)$/    who = {"actor": None}  # MUTATED/'

# 707: an item the content policy refuses never reaches the list
test_mutation 707 "story first: the list follows the content policy" \
    "api/world_routes.py" \
    "tests/test_world_api.py::test_the_reference_list_is_read_by_the_story_model_and_leaves_out_what_the_studio_cannot_make" \
    sed -i 's/^        (items if _policy_ok(item\["name"\], item\["why"\], item\["show"\]) else dropped)\.append(item)$/        items.append(item)  # MUTATED/'

# 708: the list is ready only when every required item has its photos
test_mutation 708 "story first page: the list is ready when every item is" \
    "web/lib/checklist.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[checklist.test.mjs]" \
    sed -i "s/^  return (progress?\.required ?? 0) > 0 \&\& (progress\.ready ?? 0) >= progress\.required;\$/  return (progress?.required ?? 0) > 0;  \/\/ MUTATED/"

# 709: a written story opens the mood board
test_mutation 709 "story first page: the story opens the mood board" \
    "web/lib/journey.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[journey.test.mjs]" \
    sed -i "s/^  return Boolean(story) || (notes ?? 0) >= 1 || (photos ?? 0) >= BOARD_MIN_PHOTOS;\$/  return (notes ?? 0) >= 1 || (photos ?? 0) >= BOARD_MIN_PHOTOS;  \/\/ MUTATED/"

# 710: a kept start is shown only to whoever may start the episode
test_mutation 710 "kept start: only the owner and admins see it" \
    "api/world_routes.py" \
    "tests/test_kept_starts.py::test_only_the_owner_or_an_admin_keeps_or_sees_a_start" \
    sed -i 's/^    kept = await _call(kept_starts\.get, episode_id) if can_act else None$/    kept = await _call(kept_starts.get, episode_id)  # MUTATED/'

# 711: the start uses the kept start up
test_mutation 711 "kept start: the start clears it" \
    "api/main.py" \
    "tests/test_kept_starts.py::test_the_owner_keeps_the_start_and_finds_it_on_another_device_until_it_starts" \
    sed -i 's/^    await _forget_kept_start(request\.episode_id, authorization, studio_admin_token)$/    pass  # MUTATED/'

# 712: no start is kept while a run is going
test_mutation 712 "kept start: never while a run is going" \
    "api/main.py" \
    "tests/test_kept_starts.py::test_a_start_that_cannot_be_kept_keeps_nothing" \
    sed -i '/^async def keep_episode_start(/,/^    return {"kept_start": kept}$/ s/^    if run:$/    if False:  # MUTATED/'

# 713: a price above the approved one is written so the two differ
test_mutation 713 "prices: the new price and the approved one read differently" \
    "api/cast_routes.py" \
    "tests/test_cast_api.py::test_a_new_price_and_the_approved_one_are_written_so_they_differ[three-decimals]" \
    sed -i 's/^    for places in (2, 3, 4):$/    for places in (2,):  # MUTATED/'

# 714: the reference list is made at most REFERENCE_LISTS_PER_HOUR times an hour
test_mutation 714 "story first: the reference list has an hourly limit" \
    "api/world_routes.py" \
    "tests/test_world_api.py::test_each_person_makes_the_reference_list_at_most_ten_times_an_hour" \
    sed -i 's/^    if len(recent) >= limit:$/    if False:  # MUTATED/'

# 715: the limit is each person's own
test_mutation 715 "story first: the hourly limit is per person" \
    "api/world_routes.py" \
    "tests/test_world_api.py::test_each_person_makes_the_reference_list_at_most_ten_times_an_hour" \
    sed -i 's/^    wait = _reference_list_wait(who\["user_id"\] or who\["actor"\])$/    wait = _reference_list_wait("everyone")  # MUTATED/'

# 716: First frames shows the moment in plain words, never the picture prompt
test_mutation 716 "first frames: the prompt stays on the server" \
    "hfvg/concept_frames.py" \
    "tests/test_concept_frames_api.py::test_the_owner_prices_makes_tweaks_and_picks_a_first_frame" \
    sed -i 's/^            "beat": plain_moment(brief\.beat) if with_words else None,$/            "beat": brief.scene if with_words else None,  # MUTATED/'

# 717: who has no reference photo is named once, not again in a note
test_mutation 717 "first frames: missing photos are named once" \
    "hfvg/concept_frames.py" \
    "tests/test_concept_frames.py::test_a_picture_with_no_reference_photo_is_named_once_not_in_a_note" \
    sed -i 's/^    no_photos, notes = _photo_notes(brief\.notes)$/    no_photos, notes = _photo_notes(brief.notes)[0], brief.notes  # MUTATED/'

# 718: the page sends a kept start only for its own episode
test_mutation 718 "kept start page: a start for another episode is not sent" \
    "web/lib/world.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[world.test.mjs]" \
    sed -i "s/^  if (!body || typeof body !== 'object' || body\.episode_id !== episodeId) return null;\$/  if (!body || typeof body !== 'object') return null;  \/\/ MUTATED/"

# 719: two callers uploading the same reference at once upload it once
test_mutation 719 "uploads: a reference uploaded twice at once goes up once" \
    "hfvg/providers/higgsfield_still.py" \
    "tests/test_harness_canary_bugs.py::test_concurrent_uploads_deduplicated" \
    sed -i 's/^        if not claimed:$/        if False:  # MUTATED/'

test_mutation 720 "prices: four decimals at most" \
    "api/cast_routes.py" \
    "tests/test_cast_api.py::test_a_new_price_and_the_approved_one_are_written_so_they_differ[just-over]" \
    sed -i 's/^    for places in (2, 3, 4):$/    for places in (2, 3, 4, 5, 6):  # MUTATED/'

test_mutation 721 "prices: when four decimals read the same, the words say it is just over" \
    "api/cast_routes.py" \
    "tests/test_cast_api.py::test_a_new_price_and_the_approved_one_are_written_so_they_differ[just-over]" \
    sed -i 's/^    return f"{now}, just over what you approved ({then})"$/    return f"{now} (you approved {then})"  # MUTATED/'

# 722: every make-it button (mood board, character sheet, first frames, picture redo) sends its request
# through approvedRequest(), whose approved total is quote().approve: the price on screen, never another number
test_mutation 722 "easy checkout: every make-it button sends the price shown" \
    "web/lib/checkout.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[checkout.test.mjs]" \
    sed -i 's/, approve: estimate\.total_usd_micros };$/, approve: estimate.total_usd_micros + 1 };  \/\/ MUTATED/'

# 723: only an estimate that says it is a test run is free
test_mutation 723 "easy checkout: only a test run is free" \
    "web/lib/checkout.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[checkout.test.mjs]" \
    sed -i 's/^  const free = estimate\.dry_run === true;$/  const free = estimate.dry_run !== false;  \/\/ MUTATED/'

# 724: a price that went up asks again with the new price (a picture redo says "now costs")
test_mutation 724 "easy checkout: the price going up asks again" \
    "web/lib/checkout.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[checkout.test.mjs]" \
    sed -i 's/(?:estimate is now|now costs) (/(?:estimate is now) (/'

# 725: the estimates override never reaches the screen, even alone in a refusal
test_mutation 725 "easy checkout: the estimates override is never shown" \
    "web/lib/checkout.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[checkout.test.mjs]" \
    sed -i 's/^const NO_PRICE = \/override_unavailable_estimates|/const NO_PRICE = \//'

# 726: "we ask you first" only where the server checks the approved total again: the wizard, the start
# card and the shot plan send none, so they pass kept: false and show their own line
test_mutation 726 "easy checkout: the promise only where the server keeps it" \
    "web/lib/checkout.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[checkout.test.mjs]" \
    sed -i 's/^  if (!kept) return otherwise;$/  if (false) return otherwise;  \/\/ MUTATED/'

# 727: a clip without a price makes a video's price "at least", never a smaller "about"
test_mutation 727 "easy checkout: an unpriced clip makes the price at least" \
    "web/lib/checkout.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[checkout.test.mjs]" \
    sed -i "s/^  const live = \`\${unpriced > 0 ? 'at least' : 'about'} \${priceText(total)}\`;\$/  const live = \`about \${priceText(total)}\`;  \/\/ MUTATED/"

# 728: "override" stays a ledger word, kept off the face of a money screen
test_mutation 728 "easy checkout: override is a ledger word" \
    "web/lib/checkout.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[checkout.test.mjs]" \
    sed -i "s/ 'GC\.01', 'override',\$/ 'GC.01',  \/\/ MUTATED/"

# 729: a shot plan save that breaks a limit tells a member which shots to change; the checks' own words
# (model names, where a limit comes from) are only for admins
test_mutation 729 "shot plan: a member's save line names the shots, not the models" \
    "web/lib/props.mjs" \
    "tests/test_web_episode_views.py::test_episode_view_node_tests[props.test.mjs]" \
    sed -i 's/^  if (errors\.length && detail) {$/  if (errors.length) {  \/\/ MUTATED/'

# ---------------------------------------------------------------------------------------------------
# Automated QC judges (docs/QC-JUDGES.md): every judge that is unsure, refused, broken or missing gives
# NEEDS_REVIEW (a person decides), never PASS; the money rules hold around every paid call.

# 730: a still verdict below the confidence threshold is NEEDS_REVIEW, even when it says pass
test_mutation 730 "qc judges: a low-confidence still verdict never passes" \
    "hfvg/qc/still_review.py" \
    "tests/test_qc_still_review.py::test_low_confidence_or_unsure_needs_review[low-confidence-pass]" \
    sed -i 's/^    if conf < threshold:$/    if False:  # MUTATED/'

# 731: a still reviewer that answers "unsure" sends the still to a person
test_mutation 731 "qc judges: an unsure still verdict never passes" \
    "hfvg/qc/still_review.py" \
    "tests/test_qc_still_review.py::test_low_confidence_or_unsure_needs_review[unsure]" \
    sed -i 's/^    if answer\["verdict"\] == "unsure":$/    if False:  # MUTATED/'

# 732: a still reviewer whose judge is unavailable (error, refusal, timeout) is NEEDS_REVIEW
test_mutation 732 "qc judges: an unavailable still judge is needs review" \
    "hfvg/qc/still_review.py" \
    "tests/test_qc_still_review.py::test_a_judge_error_needs_review" \
    sed -i 's/^            return _needs_review(str(e))$/            return {"status": PASS, "issues": [], "reason": str(e), "confidence": None}  # MUTATED/'

# 733: the still review never turns the reviewer's NEEDS_REVIEW into a pass
test_mutation 733 "qc judges: a reviewer that needs review never passes the still" \
    "hfvg/qc/still_review.py" \
    "tests/test_qc_still_review.py::test_a_judge_timeout_needs_review" \
    sed -i 's/^            if verdict\["status"\] != PASS:$/            if False:  # MUTATED/'

# 734: an identity check that cannot decide keeps a passed still from passing
test_mutation 734 "qc judges: an unsure identity check needs review" \
    "hfvg/qc/still_review.py" \
    "tests/test_qc_still_review.py::test_an_unsure_identity_check_needs_review" \
    sed -i 's/^            if check\["status"\] != PASS:$/            if False:  # MUTATED/'

# 735: NEEDS_REVIEW escalates to a person (only a judged FAIL is a plain failed still)
test_mutation 735 "qc judges: a still that needs review escalates" \
    "hfvg/qc/still_review.py" \
    "tests/test_qc_still_review.py::test_review_still_returns_the_judges_verdict[unsure]" \
    sed -i 's/^    return {"passed": False, "issues": issues, "escalate": status != FAIL, "qc_judges": judges}$/    return {"passed": False, "issues": issues, "escalate": False, "qc_judges": judges}  # MUTATED/'

# 736: in dry run the judges make no model call (and pay nothing)
test_mutation 736 "qc judges: dry run makes no judge call" \
    "hfvg/qc/judges.py" \
    "tests/test_qc_still_review.py::test_dry_run_reviewer_needs_review_without_a_call" \
    sed -i 's/^        if dry_run():$/        if False:  # MUTATED/'

# 737: a judge call the qc_judges line (or the episode stop) refuses is never made
test_mutation 737 "qc judges: a budget refusal makes no call" \
    "hfvg/qc/judges.py" \
    "tests/test_qc_still_review.py::test_a_budget_refusal_needs_review_without_a_call" \
    sed -i 's/^        if not reserved:$/        if False:  # MUTATED/'

# 738: a judge call the balance gate refuses is never made
test_mutation 738 "qc judges: a balance gate refusal makes no call" \
    "hfvg/qc/judges.py" \
    "tests/test_qc_judges.py::test_the_balance_gate_is_asked_for_openai_and_its_refusal_holds_nothing" \
    sed -i 's/^        if not passed:$/        if False:  # MUTATED/'

# 739: no judge call without a real price (a free price would hold nothing on the line)
test_mutation 739 "qc judges: an unpriced call is never made" \
    "hfvg/qc/judges.py" \
    "tests/test_qc_judges.py::test_an_unpriced_or_unbounded_call_is_never_made[free-output]" \
    sed -i 's/^    if price <= 0:$/    if price < 0:  # MUTATED/'

# 740: HFVG_QC_JUDGES_ENABLED is off unless set
test_mutation 740 "qc judges: the flag is off by default" \
    "hfvg/qc/judges.py" \
    "tests/test_qc_judges.py::test_flag_is_off_by_default_and_registers_nothing" \
    sed -i 's/^    return os\.getenv(FLAG_ENV, "false")\.strip()\.lower() in _TRUE$/    return os.getenv(FLAG_ENV, "true").strip().lower() in _TRUE  # MUTATED/'

# 741: with the flag off nothing is registered, so every check behaves as before
test_mutation 741 "qc judges: the flag off registers nothing" \
    "hfvg/qc/judges.py" \
    "tests/test_qc_judges.py::test_flag_is_off_by_default_and_registers_nothing" \
    sed -i 's/^    if not judges_enabled():$/    if False:  # MUTATED/'

# 742: a verdict already paid for (same media and inputs) is read from the cache, not bought again
test_mutation 742 "qc judges: a cached verdict is not paid again" \
    "hfvg/qc/judges.py" \
    "tests/test_qc_still_review.py::test_the_same_still_and_inputs_are_not_paid_twice" \
    sed -i 's/^            if answer is not None:$/            if False:  # MUTATED/'

# 743: a call that just failed is not paid again at once (the other counts of the still reuse the failure)
test_mutation 743 "qc judges: a failed call is not retried at once" \
    "hfvg/qc/judges.py" \
    "tests/test_qc_vision_counter.py::test_a_counter_that_cannot_answer_is_needs_review_and_asked_once[upstream-error]" \
    sed -i 's/^            if recent_error is not None:$/            if False:  # MUTATED/'

# 744: the headcount cache is keyed by the still's content: a re-rolled still with the same name is counted again
test_mutation 744 "qc judges: the counter cache follows the still's content" \
    "hfvg/qc/vision_counter.py" \
    "tests/test_qc_vision_counter.py::test_a_reload_of_the_g2_page_does_not_pay_again" \
    sed -i 's/^            key_parts = {"media": file_sha256(media), "times": times, "figures": listed,$/            key_parts = {"media": media.name, "times": times, "figures": listed,  # MUTATED/'

# 745: a counter that cannot answer at G2 is NEEDS_REVIEW for that shot
test_mutation 745 "qc judges: a G2 counter error is needs review" \
    "hfvg/qc/headcount.py" \
    "tests/test_qc_vision_counter.py::test_a_counter_that_cannot_answer_is_needs_review_and_asked_once[upstream-error]" \
    sed -i 's/^        rows = \[_row(None, "headcount", NEEDS_REVIEW, _unanswered(e))\]$/        rows = [_row(None, "headcount", PASS, _unanswered(e))]  # MUTATED/'

# 746: an unsure G2 count is NEEDS_REVIEW, never a pass or a fail
test_mutation 746 "qc judges: a low-confidence G2 count is needs review" \
    "hfvg/qc/headcount.py" \
    "tests/test_qc_vision_counter.py::test_low_confidence_is_needs_review" \
    sed -i 's/^    if conf < confidence_threshold:$/    if False:  # MUTATED/'

# 747: a counter error in the assembly QC is NEEDS_REVIEW for the shot (not a crash and an assembly retry)
test_mutation 747 "qc judges: an assembly counter error is needs review" \
    "hfvg/activities/qc.py" \
    "tests/test_qc_vision_counter.py::test_a_counter_error_in_the_assembly_is_needs_review_not_a_retry" \
    sed -i 's/^            reviews\.append(line)$/            pass  # MUTATED/'

# 748: an unsure count in the assembly QC is NEEDS_REVIEW
test_mutation 748 "qc judges: a low-confidence assembly count is needs review" \
    "hfvg/compat/species_counter.py" \
    "tests/test_picture_assembly_round3.py::TestAnimalChecks::test_deterministic_counter" \
    sed -i 's/^        if confidence < self\.confidence_threshold:$/        if False:  # MUTATED/'

# 749: the judge model's name never reaches a screen (the counter reports its method, not the model)
test_mutation 749 "qc judges: no model name in a headcount" \
    "hfvg/qc/vision_counter.py" \
    "tests/test_qc_vision_counter.py::test_the_g2_headcount_route_with_a_working_counter_and_no_model_name" \
    sed -i 's/^                "method": "vision_judge"}$/                "method": self.service.model}  # MUTATED/'

# 750: an unsure "fail if" answer is NEEDS_REVIEW even when it says not violated
test_mutation 750 "qc judges: a low-confidence clip condition never passes" \
    "hfvg/qc/clip_constraints.py" \
    "tests/test_qc_vision_constraints.py::test_an_unsure_answer_is_needs_review_even_when_it_says_violated" \
    sed -i 's/^        if conf < confidence_threshold:$/        if False:  # MUTATED/'

# 751: a "violated" that is not true/false is a malformed answer (NEEDS_REVIEW), not a verdict
test_mutation 751 "qc judges: a clip answer that is not true or false needs review" \
    "hfvg/qc/vision_constraints.py" \
    "tests/test_qc_vision_constraints.py::test_a_judge_that_cannot_answer_is_needs_review_for_every_condition_and_asked_once[violated-not-bool]" \
    sed -i 's/^            by_n\[n\] = {"violated": bool_of(row\.get("violated"), f"condition {n} violated"),$/            by_n[n] = {"violated": bool(row.get("violated")),  # MUTATED/'

# 752: the always-pass identity fakes never pass a live check
test_mutation 752 "qc judges: the identity fakes never pass live" \
    "hfvg/qc/identity.py" \
    "tests/test_qc_identity.py::test_the_always_pass_fakes_escalate_live_and_pass_in_dry_run" \
    sed -i 's/^            if not judges\.dry_run():$/            if False:  # MUTATED/'

# 753: an unsure detection escalates the identity check (no composite, no judge call)
test_mutation 753 "qc judges: an unsure character detection escalates" \
    "hfvg/qc/identity.py" \
    "tests/test_qc_identity.py::test_an_unsure_judge_or_detector_escalates" \
    sed -i 's/^        if found_conf is not None and found_conf < LOW_CONFIDENCE:$/        if False:  # MUTATED/'

# 754: an unsure identity judge escalates, whatever its scores say
test_mutation 754 "qc judges: a low-confidence identity verdict escalates" \
    "hfvg/qc/identity.py" \
    "tests/test_qc_identity.py::test_an_unsure_judge_or_detector_escalates" \
    sed -i 's/^        if confidence is None or confidence < LOW_CONFIDENCE:$/        if confidence is None:  # MUTATED/'

# 755: a locked character whose lock cannot be used (changed on disk, missing) escalates
test_mutation 755 "qc judges: an unusable character lock escalates" \
    "hfvg/qc/identity.py" \
    "tests/test_qc_identity.py::test_a_lock_that_changed_escalates_without_a_call" \
    sed -i 's/^    rows = \[{"character": p\["character"\], "name": p\["name"\], "version": None, "verdict": ESCALATE,$/    rows = [{"character": p["character"], "name": p["name"], "version": None, "verdict": PASS,  # MUTATED/'

# 756: a detector box outside the frame is a broken answer, never cropped and judged
test_mutation 756 "qc judges: a detection box outside the frame is refused" \
    "hfvg/qc/identity.py" \
    "tests/test_qc_identity.py::test_a_broken_or_malformed_detection_escalates[box-outside]" \
    sed -i 's/^                    if box\["x"\] + box\["w"\] > 1\.001 or box\["y"\] + box\["h"\] > 1\.001:$/                    if False:  # MUTATED/'

# 757: a clip whose identity check cannot decide escalates (only identity drift is a plain clip failure)
test_mutation 757 "qc judges: an unsure clip identity escalates" \
    "hfvg/activities/qc.py" \
    "tests/test_qc_identity.py::test_review_clip_fails_on_drift_and_escalates_an_unsure_identity" \
    sed -i 's/^        return dict(result, passed=False, escalate=True, identity=check,$/        return dict(result, passed=False, escalate=False, identity=check,  # MUTATED/'

# 758: the shot workflow hands the still review its rubric (behind workflow.patched)
test_mutation 758 "qc judges: the still review gets the judges' rubric" \
    "hfvg/workflows/shot.py" \
    "tests/test_qc_judges_workflow.py::test_a_judged_fail_is_rerolled_only_by_retry_shot_and_the_review_gets_the_rubric" \
    sed -i 's/^                if workflow\.patched("qc-still-rubric"):$/                if False:  # MUTATED/'

# 759: MAX_SHOT_RETRIES is checked in the retry_shot validator, whose refusal leaves no history
test_mutation 759 "retry_shot: the validator refuses a retry over MAX_SHOT_RETRIES" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_shot_retry_limit.py::test_limit_1_accepts_one_retry_and_refuses_the_next_outside_the_history" \
    sed -i 's/^    @retry_shot\.validator$/    # MUTATED: no validator/'

# 760: a retry recorded before the validator replays against LEGACY_MAX_SHOT_RETRIES, not the live limit
test_mutation 760 "retry_shot: a recorded refusal replays against the old workers' limit" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_shot_retry_limit_replay.py::test_the_parked_run_replays_with_the_raised_limit[2]" \
    sed -i 's/config\.LEGACY_MAX_SHOT_RETRIES if recorded_before_validator else None)$/config.MAX_SHOT_RETRIES if recorded_before_validator else None)  # MUTATED/'

# 761: one patch marker per retry_shot update: patched() is memoized per run, so one fixed id would
#      answer False for every retry after one recorded without it (GAP-69)
test_mutation 761 "retry_shot: the limit patch is keyed by update id" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_shot_retry_limit_replay.py::test_the_whole_run_with_the_retry_after_the_deploy_replays[2]" \
    sed -i 's/^            f"{RETRY_SHOT_LIMIT_PATCH}:{workflow\.current_update_info()\.id}")$/            RETRY_SHOT_LIMIT_PATCH)  # MUTATED/'

# 762: an owner retry (r, c, rc) does not count the shot's moderation resubmits (m{n}) as paid retries
test_mutation 762 "round ledger: a moderation resubmit does not use the owner's paid retry" \
    "hfvg/budget.py" \
    "tests/test_moderation_recovery.py::TestLadderDecisions::test_a_moderation_resubmit_does_not_use_the_owners_paid_retry" \
    sed -i 's/(episode_id, round_id, shot_id, retry_key, is_moderation_retry_key(retry_key))) as cur:$/(episode_id, round_id, shot_id, retry_key, True)) as cur:  # MUTATED/'

# 763: a moderation resubmit (and the ladder's pre-check) still counts every other paid retry of the shot
test_mutation 763 "round ledger: a moderation resubmit counts the earlier resubmits" \
    "hfvg/budget.py" \
    "tests/test_moderation_recovery.py::TestLadderDecisions::test_a_moderation_resubmit_does_not_use_the_owners_paid_retry" \
    sed -i 's/^    return bool(retry_key) and retry_key\[0\] == "m" and retry_key\[1:\]\.isdigit()$/    return False  # MUTATED/'

# 764: a figure counted under a character's id that may not be that character goes to a person
test_mutation 764 "headcount: a figure that may not be the declared character needs review" \
    "hfvg/qc/headcount.py" \
    "tests/test_qc_any_show.py::test_a_figure_that_may_not_be_the_declared_character_goes_to_a_person" \
    sed -i 's/^    if matches is False:$/    if False:  # MUTATED/'

# 765: a figure nobody declared that stands out in the shot fails the headcount
test_mutation 765 "headcount: an unexpected figure fails" \
    "hfvg/qc/headcount.py" \
    "tests/test_qc_any_show.py::test_a_second_robot_a_missing_person_or_a_stranger_fails[a-stranger-in-the-shot]" \
    sed -i 's/^\(    rows\.append(_row(None, "unexpected figures", \)FAIL if unexpected else PASS,$/\1PASS,  # MUTATED/'

# 766: a declared figure the counter did not count is a person's call, never a pass
test_mutation 766 "headcount: a declared figure left uncounted needs review" \
    "hfvg/qc/headcount.py" \
    "tests/test_g2_headcount.py::test_a_reviewer_counts_each_cast_id_and_the_figures_nobody_declared" \
    sed -i 's/^\(            rows\.append(_row(fig\.id, fig\.name, \)NEEDS_REVIEW\(, f"{fig\.name}: not counted", expected=fig\.expected,\)$/\1PASS\2  # MUTATED/'

# 767: background figures nobody declared go to a person
test_mutation 767 "headcount: background figures need review" \
    "hfvg/qc/headcount.py" \
    "tests/test_qc_any_show.py::test_people_in_the_background_go_to_a_person" \
    sed -i 's/^    if answer\["background"\]:$/    if False:  # MUTATED/'

# 768: a shot whose cast lists more characters than its count goes to a person
test_mutation 768 "headcount: a cast list longer than the count needs review" \
    "hfvg/qc/headcount.py" \
    "tests/test_qc_any_show.py::test_a_shot_listing_more_characters_than_it_shows_goes_to_a_person" \
    sed -i 's/^    if roster\.note:$/    if False:  # MUTATED/'

# 769: the main characters in frame without a cast entry are one group, counted together
test_mutation 769 "headcount: main characters without a cast entry are counted together" \
    "hfvg/qc/headcount.py" \
    "tests/test_qc_any_show.py::test_a_shot_listing_more_characters_than_it_shows_goes_to_a_person" \
    sed -i 's/^    if count is not None and count > main:$/    if False:  # MUTATED/'

# 770: a judge model other than the default is never called without its own prices
test_mutation 770 "qc judges: an unpriced judge model is never called" \
    "hfvg/qc/judges.py" \
    "tests/test_qc_judges.py::test_a_model_without_its_own_prices_is_never_called" \
    sed -i 's/^    if model_parts(model) != (DEFAULT_PROVIDER, DEFAULT_MODEL):$/    if False:  # MUTATED/'

# 771: the judge model's provider names the budget line and the balance gate
test_mutation 771 "qc judges: the provider comes from the model setting" \
    "hfvg/qc/judges.py" \
    "tests/test_qc_judges.py::test_the_provider_comes_from_the_model_setting" \
    sed -i 's/^    return provider\.strip()\.lower(), model_id\.strip()$/    return DEFAULT_PROVIDER, model_id.strip()  # MUTATED/'

# 772: a check refused because the judge budget is used up says so, and is flagged for the reviewer
test_mutation 772 "qc judges: a used-up judge budget says so" \
    "hfvg/qc/judges.py" \
    "tests/test_qc_vision_counter.py::test_a_budget_refusal_is_needs_review_without_a_call" \
    sed -i 's/^            raise JudgeBudgetExhausted(f"{BUDGET_USED_UP}: budget refused the judge call: the {QC_LINE} line or "$/            raise JudgeUnavailable(f"budget refused the judge call: the {QC_LINE} line or "  # MUTATED/'

# 773: the G2 headcount report names the shots a person counts because the judge budget ran out
test_mutation 773 "qc judges: the G2 report names the shots out of judge budget" \
    "hfvg/qc/g2_headcount.py" \
    "tests/test_qc_vision_counter.py::test_the_g2_report_names_the_shots_a_person_counts_because_the_judge_budget_ran_out" \
    sed -i 's/^    used_up = sorted(s for s, r in shots\.items() if r\.get("judge_budget_used_up"))$/    used_up = []  # MUTATED/'

# 774: assembly QC names the shots a person counts because the judge budget ran out
test_mutation 774 "qc judges: assembly QC names the shots out of judge budget" \
    "hfvg/activities/qc.py" \
    "tests/test_qc_vision_counter.py::test_the_assembly_names_the_shots_a_person_counts_because_the_judge_budget_ran_out" \
    sed -i 's/^            "judge_budget_used_up": sorted(a\["shot_id"\] for a in headcounts if a\.get("judge_budget_used_up")),$/            "judge_budget_used_up": [],  # MUTATED/'

# 775: HFVG_QC_LINE_CAP_USD=auto sizes a new qc_judges line from the episode's shot plan
test_mutation 775 "qc judges: an auto line is sized from the shot plan" \
    "hfvg/qc/judges.py" \
    "tests/test_qc_any_show.py::test_an_auto_line_is_sized_from_the_shots_and_their_locked_characters" \
    sed -i 's/^        return sized$/        return default  # MUTATED/'

# 776: one take of a shot with N locked characters can ask 8 + 4N judge calls
test_mutation 776 "judge budget: every locked character is judged on every identity frame" \
    "hfvg/qc/judge_budget.py" \
    "tests/test_qc_any_show.py::test_a_take_with_n_locked_characters_can_ask_8_plus_4n_judge_calls[2]" \
    sed -i 's/^            calls += \[("identity: judge one character", 1)\] \* shot\.locked$/            calls += [("identity: judge one character", 1)]  # MUTATED/'

# 777: the line's stop holds two takes of every shot
test_mutation 777 "judge budget: the line holds two takes of every shot" \
    "hfvg/qc/judge_budget.py" \
    "tests/test_qc_any_show.py::test_more_locked_characters_cost_more_and_the_line_grows_with_the_shots" \
    sed -i 's/^    need = TAKES_PER_SHOT \* sum(take_usd_micros(s, model) for s in shots)$/    need = sum(take_usd_micros(s, model) for s in shots)  # MUTATED/'

# 778: a sized line is never smaller than the fixed default cap
test_mutation 778 "judge budget: a sized line is never below the default cap" \
    "hfvg/qc/judge_budget.py" \
    "tests/test_qc_any_show.py::test_more_locked_characters_cost_more_and_the_line_grows_with_the_shots" \
    sed -i 's/^    return max(-(-need \* 100 \/\/ percent), usd_to_micros(DEFAULT_LINE_CAP_USD))$/    return -(-need * 100 \/\/ percent)  # MUTATED/'

# 779: the locked characters of each shot come from its plan
test_mutation 779 "judge budget: the locked characters come from the shot plan" \
    "hfvg/qc/judge_budget.py" \
    "tests/test_qc_any_show.py::test_an_auto_line_is_sized_from_the_shots_and_their_locked_characters" \
    sed -i 's/^    return ShotJudging(locked=len(locked_entries(meta)), cast=len(cast_entries(meta)),$/    return ShotJudging(locked=0, cast=len(cast_entries(meta)),  # MUTATED/'

# 780: a reviewer count for an id the shot does not declare is an unexpected figure, never dropped
test_mutation 780 "reviewer headcount: an undeclared id is an unexpected figure" \
    "hfvg/qc/g2_headcount.py" \
    "tests/test_g2_headcount.py::test_a_reviewer_counts_each_cast_id_and_the_figures_nobody_declared" \
    sed -i 's/^            unexpected += _count(row\["figures"\], fid)$/            pass  # MUTATED/'

# 781: the reviewer form takes per-figure counts or the first series' counts, not both
test_mutation 781 "reviewer headcount: the two count forms are not mixed" \
    "api/main.py" \
    "tests/test_g2_headcount.py::test_api_takes_a_count_per_cast_id_and_refuses_a_mixed_or_incomplete_form" \
    sed -i 's/^            if legacy:$/            if False:  # MUTATED/'

# 782: whether a counted figure looks like its description is read from the judge's answer
test_mutation 782 "headcount judge: a figure unlike its description is read from the answer" \
    "hfvg/qc/vision_counter.py" \
    "tests/test_qc_any_show.py::test_a_figure_that_may_not_be_the_declared_character_goes_to_a_person" \
    sed -i 's/^\(                               "matches": \)True if fig\.group else bool_of(row\.get("matches"), f"{fig\.id} matches")}$/\1True}  # MUTATED/'

# 783: the counter is told which props and places are not figures
test_mutation 783 "headcount judge: props and the place are named as not figures" \
    "hfvg/qc/vision_counter.py" \
    "tests/test_qc_any_show.py::test_a_person_with_a_lamp_is_counted_and_the_lamp_is_not_a_figure" \
    sed -i 's/^            lines\.append("Not figures (props and the setting): " + " "\.join(props))$/            pass  # MUTATED/'

# 784: every locked character of the shot gets its identity check
test_mutation 784 "identity: every locked character of the shot is judged" \
    "hfvg/qc/identity.py" \
    "tests/test_qc_any_show.py::test_two_people_and_a_robot_are_judged_with_one_set_of_rules" \
    sed -i 's/^    for crit in criteria:$/    for crit in criteria[:1]:  # MUTATED/'

# 785: no judge instruction assumes a kind of character or a look
test_mutation 785 "qc judges: no judge instruction names a species or a look" \
    "hfvg/qc/still_review.py" \
    "tests/test_qc_any_show.py::test_no_judge_instruction_names_a_species_or_a_look" \
    sed -i 's/^SYSTEM = """You are the quality-control reviewer of a short video episode\. /SYSTEM = """You are the quality-control reviewer of a short animated episode (MUTATED). /'

# 786: each reference sheet the counter sends is labelled with the figure id (and name) its listing uses
test_mutation 786 "headcount judge: each reference sheet is labelled with its figure id" \
    "hfvg/qc/vision_counter.py" \
    "tests/test_qc_any_show.py::test_each_sheet_is_labelled_with_the_id_and_name_of_its_figure" \
    sed -i 's/^    return figure_id if not name or name == figure_id else f"{figure_id} ({name})"$/    return name or figure_id  # MUTATED/'

# 787: a reviewer count naming a figure id the still does not declare is refused when recorded
test_mutation 787 "reviewer headcount: an undeclared figure id is refused when recorded" \
    "hfvg/qc/g2_headcount.py" \
    "tests/test_g2_headcount.py::test_api_refuses_a_figure_id_the_still_does_not_declare_when_it_is_recorded" \
    sed -i 's/^        if fid not in declared:$/        if False:  # MUTATED/'

# 788: a reviewer count that leaves a declared figure out is refused when recorded
test_mutation 788 "reviewer headcount: a declared figure left out is refused when recorded" \
    "hfvg/qc/g2_headcount.py" \
    "tests/test_g2_headcount.py::test_api_refuses_a_figure_id_the_still_does_not_declare_when_it_is_recorded" \
    sed -i 's/^    if missing:$/    if False:  # MUTATED/'

# 789: the headcount API checks a per-figure count against the still's plan before storing it
test_mutation 789 "reviewer headcount: the API checks the ids against the still's plan" \
    "api/main.py" \
    "tests/test_g2_headcount.py::test_api_refuses_a_figure_id_the_still_does_not_declare_when_it_is_recorded" \
    sed -i 's/^            check_declared(row\["figures"\], shot_meta, f"{shot_id} v{request\.version}", flag_figures)$/            pass  # MUTATED/'

# 790: a recompose still's count is checked against that recompose's plan, never another version's
test_mutation 790 "reviewer headcount: a count is checked against its own still's plan" \
    "api/main.py" \
    "tests/test_g2_headcount.py::test_api_refuses_a_figure_id_the_still_does_not_declare_when_it_is_recorded" \
    sed -i 's/^\(            plan = recompose if isinstance(recompose, dict)\) and recompose\.get("version") == version else None$/\1 else None  # MUTATED/'

# 791: a fixed judge line smaller than the episode's shot plan needs is logged when it is created
test_mutation 791 "judge budget: a fixed line too small for the shot plan is logged" \
    "hfvg/qc/judges.py" \
    "tests/test_qc_any_show.py::test_a_fixed_line_smaller_than_the_shot_plan_needs_is_kept_and_logged" \
    sed -i 's/^    if sized > fixed:$/    if False:  # MUTATED/'

# 792: a fixed judge line keeps its cap: the shot plan never raises it without a config change
test_mutation 792 "judge budget: a fixed line keeps its cap" \
    "hfvg/qc/judges.py" \
    "tests/test_qc_any_show.py::test_a_fixed_line_smaller_than_the_shot_plan_needs_is_kept_and_logged" \
    sed -i 's/^    return fixed$/    return max(fixed, sized)  # MUTATED/'

# 793: the figures a reviewer count must name include those of the episode's show, not the first series'
test_mutation 793 "reviewer headcount: the record-time check uses the episode's show profile" \
    "api/main.py" \
    "tests/test_g2_headcount.py::test_api_checks_a_count_against_the_figures_the_episodes_show_adds" \
    sed -i 's/^        flag_figures = await _still_flag_figures(episode_id, shot_id, request\.version)$/        flag_figures = None  # MUTATED/'

# 794: a show.json that does not load records no per-figure count (fails closed)
test_mutation 794 "reviewer headcount: an unreadable show profile records nothing" \
    "api/main.py" \
    "tests/test_g2_headcount.py::test_api_checks_a_count_against_the_figures_the_episodes_show_adds" \
    sed -i 's/^        raise HTTPException(status_code=409, detail=unreadable)$/        return ()  # MUTATED/'

# 795: the sheet planner plans a new sheet for a locked look whose sheet pictures an admin reopened
test_mutation 795 "reopened sheet: the planner does not refuse the reopened locked look" \
    "hfvg/cast_sheets.py" \
    "tests/test_cast_sheet_reopen.py::test_a_reopen_opens_the_sheet_steps_and_nothing_else" \
    sed -i 's/^    if version\.get("locked") and not version\.get("sheet_reopen"):$/    if version.get("locked"):  # MUTATED/'

# 796: storing a new sheet picture on a reopened locked look is a sheet step that opens
test_mutation 796 "reopened sheet: the store takes new sheet pictures on the locked look" \
    "hfvg/cast_store.py" \
    "tests/test_cast_sheet_reopen.py::test_a_reopen_opens_the_sheet_steps_and_nothing_else" \
    sed -i 's/^        if sheet and _reopen(conn, character_id, version)\["sheet_reopen"\]:$/        if False:  # MUTATED/'

# 797: the worker admits a sheet job of a reopened locked look (still refused when not reopened)
test_mutation 797 "reopened sheet: the worker admits the reopened look's sheet job" \
    "hfvg/activities/cast_sheet.py" \
    "tests/test_cast_sheet_reopen.py::test_a_reopen_opens_the_sheet_steps_and_nothing_else" \
    sed -i 's/^    if version\["locked"\] and not version\["sheet_reopen"\]:$/    if version["locked"]:  # MUTATED/'

# 798: reopening, relocking or restoring a locked look's sheet pictures checks the caller is an admin
test_mutation 798 "reopened sheet: a caller who is not an admin cannot reopen or relock" \
    "api/cast_routes.py" \
    "tests/test_cast_sheet_reopen_api.py::test_behind_the_app_wide_guard_the_routes_refuse_a_caller_that_is_not_an_admin" \
    sed -i '/^async def _sheet_admin(/,/^    return episode_id, actor$/ s/^    if not is_admin:$/    if False:  # MUTATED/'

# 799: new sheet pictures at G2 do not let a shot change its cast version (or anything in shot_meta)
test_mutation 799 "sheet refs resync: a cast version-number change stays structural" \
    "hfvg/plan_resync.py" \
    "tests/test_cast_sheet_refs_resync.py::test_a_version_number_change_is_still_refused" \
    sed -i 's/^            if f == "ref_keys" and refs_moved:$/            if f in ("ref_keys", "shot_meta") and refs_moved:  # MUTATED/'

# 800: taking new sheet pictures at G2 is behind its patch: a resync recorded before replays refused
test_mutation 800 "sheet refs resync: behind g2-resync-cast-sheet-refs-v1 (old histories replay refused)" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_cast_sheet_refs_resync_replay.py::test_on_replay_the_refused_resync_is_refused_again" \
    sed -i -e 's/^\(            if not swapped\["problems"\] and swapped\["sheet_ref_revisions"\] and \)workflow\.patched($/\1(True or workflow.patched(  # MUTATED/' \
        -e 's/^\(                    f"{SHEET_REF_RESYNC_PATCH}:{workflow\.current_update_info()\.id}"\)):$/\1)):/'

# 801: the run state leaves the cast's names out of the still flags for who may not see the cast
test_mutation 801 "episode state: still flags without the cast's names for who may not see the cast" \
    "api/main.py" \
    "tests/test_member_studio_reads.py::test_the_run_state_carries_the_still_flags_and_names_the_cast_only_to_who_may_see_it" \
    sed -i '/^def _still_flags_without_cast(/,/^    return out$/ s/^            row\["old_lock"\] = {\*\*row\["old_lock"\], "characters": None}$/            pass  # MUTATED/'

# 802: an archived sheet picture's file is never removed, also when its character is deleted
test_mutation 802 "reopened sheet: archived sheet files are kept" \
    "hfvg/cast_store.py" \
    "tests/test_cast_sheet_reopen.py::test_a_forced_delete_keeps_the_archived_files" \
    sed -i 's/^            if img\["status"\] != ARCHIVED:  # an archived sheet picture.s file is never removed$/            if True:  # MUTATED/'

# 803: while reopened, shots keep the archived sheet as their identity refs (not the new pictures)
test_mutation 803 "reopened sheet: identity refs stay the archived sheet until the relock" \
    "hfvg/cast_store.py" \
    "tests/test_cast_sheet_reopen.py::test_shots_plan_with_the_archived_sheet_until_the_new_one_is_locked" \
    sed -i '/^def locked_sheet(/,/^    return sorted(/ s/^    if version\.get("sheet_reopen"):$/    if False:  # MUTATED/'

# 804: while reopened, the lock is verified against the archived sheet it was made over
test_mutation 804 "reopened sheet: the lock still verifies against the archived sheet" \
    "hfvg/cast_store.py" \
    "tests/test_cast_sheet_reopen.py::test_a_reopen_archives_the_sheet_and_keeps_the_lock_words_and_uploads" \
    sed -i '/^def _locked_images(/,/^    return / s/^    if not reopen\["sheet_reopen"\]:$/    if True:  # MUTATED/'

# 805: a library holds at most MAX_REFERENCES_PER_KIND places (and as many outfits), apart from its characters
test_mutation 805 "places and outfits: each kind stops at its own limit" \
    "hfvg/cast_store.py" \
    "tests/test_reference_sheets_api.py::test_a_kind_at_its_limit_refuses_one_more" \
    sed -i 's/^    if asset_kind != CHARACTER_KIND and count >= MAX_REFERENCES_PER_KIND:$/    if False:  # MUTATED/'

# 806: an outfit is linked only to a character of its own cast (not a place, not another cast's character)
test_mutation 806 "places and outfits: an outfit's wearer is a character of the same cast" \
    "hfvg/cast_store.py" \
    "tests/test_reference_sheets_api.py::test_places_and_outfits_follow_the_cast_library_rules" \
    sed -i 's/^    if row\["kind"\] != CHARACTER_KIND or (row\["library_kind"\], row\["library_id"\]) != tuple(library):$/    if False:  # MUTATED/'

# 807: only an outfit is linked to a character
test_mutation 807 "places and outfits: a place has no wearer" \
    "hfvg/cast_store.py" \
    "tests/test_reference_sheets_api.py::test_places_and_outfits_follow_the_cast_library_rules" \
    sed -i '/^def _wearer(/,/^    return row/ s/^    if kind != "outfit":$/    if False:  # MUTATED/'

# 808: a shot cannot dress a character in an outfit linked to another character
test_mutation 808 "shot plan: an outfit linked to one character is not worn by another" \
    "hfvg/cast_plan.py" \
    "tests/test_reference_sheets.py::test_an_outfit_linked_to_one_character_is_not_worn_by_another" \
    sed -i 's/^    if outfit\.get("wearer_id") and outfit\["wearer_id"\] != character\["character_id"\]:$/    if False:  # MUTATED/'

# 809: what a character wears must be an outfit (a place named as an outfit is refused)
test_mutation 809 "shot plan: a place is not worn as an outfit" \
    "hfvg/cast_plan.py" \
    "tests/test_reference_sheets_api.py::test_the_shot_editor_picks_a_place_and_outfits" \
    sed -i 's/^    if outfit is None or outfit\["kind"\] != "outfit":$/    if outfit is None:  # MUTATED/'

# 810: a shot's place must be a place (an outfit named as the place is refused)
test_mutation 810 "shot plan: an outfit is not a shot's place" \
    "hfvg/cast_plan.py" \
    "tests/test_reference_sheets.py::test_an_outfit_linked_to_one_character_is_not_worn_by_another" \
    sed -i 's/^        if place_ref is not None and place_ref\["kind"\] != "place":$/        if False:  # MUTATED/'

# 811: ref priority over the provider limit: worn outfits' pictures come before the place's, then props
test_mutation 811 "shot plan: worn outfits, then the place, then props in the ref priority" \
    "hfvg/cast_plan.py" \
    "tests/test_reference_sheets.py::test_ref_priority_when_the_pictures_do_not_fit" \
    sed -i 's/^        things = worn_things + place_things + things$/        things = place_things + worn_things + things  # MUTATED/'

# 812: a place's or outfit's lock covers every one of its sheet views
test_mutation 812 "reference lock: the lock hash covers every view of the sheet" \
    "hfvg/cast_store.py" \
    "tests/test_reference_sheets.py::test_a_place_locks_like_a_character_and_its_lock_covers_every_view" \
    sed -i '/^def _lock_snapshot(/,/^    return snapshot$/ s/^        snapshot\["images"\] += .*is_view_role(r)\]$/        pass  # MUTATED/'

# 813: relocking a reopened place sheet needs every view the show lists, not only the main view
test_mutation 813 "reference relock: the new sheet needs every listed view" \
    "hfvg/cast_store.py" \
    "tests/test_reference_sheets_api.py::test_only_an_admin_reopens_and_relocks_a_place_sheet" \
    sed -i '/^def relock_sheets(/,/^    return get_version/ s/^        missing = \[r for r in (MASTER_ROLE, \*_further_roles(character, episode_id)) if r not in have\]$/        missing = [r for r in (MASTER_ROLE,) if r not in have]  # MUTATED/'

# 814: a show's own place and outfit sheet views replace the neutral ones
test_mutation 814 "show profile: a show's own sheet views for places and outfits" \
    "hfvg/show_profile.py" \
    "tests/test_reference_sheets.py::test_neutral_sheets_and_a_show_s_own_views" \
    sed -i 's/^        return self\.reference_sheets\.get(kind) or NEUTRAL_REFERENCE_SHEETS\[kind\]$/        return NEUTRAL_REFERENCE_SHEETS[kind]  # MUTATED/'

# 815: a place sheet shows no people or characters
test_mutation 815 "reference sheet: a place sheet asks for no people in view" \
    "hfvg/cast_sheets.py" \
    "tests/test_reference_sheets.py::test_a_place_sheet_is_planned_from_the_show_views_with_no_character_framing" \
    sed -i 's/^    "place": "No people and no characters in view\.",$/    "place": "",  # MUTATED/'

# 816: the shot editor drops the version of the old place when a shot's place changes
test_mutation 816 "shot editor: a new place drops the old place's version" \
    "api/shot_plan_routes.py" \
    "tests/test_reference_sheets_api.py::test_the_shot_editor_picks_a_place_and_outfits" \
    sed -i 's/^                    item\.pop("place_version", None)$/                    pass  # MUTATED/'

# 817: the identity judge is told which outfit the shot names for the character
test_mutation 817 "identity judge: told the outfit the shot names" \
    "hfvg/qc/identity.py" \
    "tests/test_show_profile_all_human.py::test_the_identity_judge_compares_the_clothes_with_the_outfit_the_shot_names" \
    sed -i 's/^        if criteria\.wardrobe:$/        if False:  # MUTATED/'

# 818: an identity answer is cached per outfit (the outfit is part of the cache key when a shot names one)
test_mutation 818 "identity judge: answers keyed by the outfit the shot names" \
    "hfvg/qc/identity.py" \
    "tests/test_show_profile_all_human.py::test_the_identity_judge_compares_the_clothes_with_the_outfit_the_shot_names" \
    sed -i '/^    def key(self)/,/^        return key$/ s/^        if self\.wardrobe:$/        if False:  # MUTATED/'

# 819: a series library's place or outfit is added only by the series owner (the app-wide guard checks
# only the episode owner)
test_mutation 819 "places and outfits: only the series owner adds one to a series library" \
    "api/cast_routes.py" \
    "tests/test_reference_sheets_api.py::test_a_series_library_s_places_need_the_series_owner" \
    sed -i '/^async def create_reference(/,/^create_reference\.allow_members/ s/^    await _require_library_writer(library, authorization, studio_admin_token)$/    pass  # MUTATED/'

# 820: a series library's place or outfit is edited only by the series owner
test_mutation 820 "places and outfits: only the series owner edits one of a series library" \
    "api/cast_routes.py" \
    "tests/test_reference_sheets_api.py::test_a_series_library_s_places_need_the_series_owner" \
    sed -i '/^async def update_reference(/,/^update_reference\.allow_members/ s/^    await _require_library_writer(library, authorization, studio_admin_token)$/    pass  # MUTATED/'

# 821: a series library's place or outfit is added from a photo only by the series owner
test_mutation 821 "places and outfits: only the series owner adds one from a photo to a series library" \
    "api/cast_routes.py" \
    "tests/test_reference_sheets_api.py::test_a_series_library_s_places_need_the_series_owner" \
    sed -i '/^async def create_reference_with_picture(/,/^create_reference_with_picture\.allow_members/ s/^    await _require_library_writer(library, authorization, studio_admin_token)$/    pass  # MUTATED/'

# 822: a cast entry keeps the outfit version it names
test_mutation 822 "cast entries: an outfit's version is kept" \
    "hfvg/cast_prompt.py" \
    "tests/test_reference_sheets.py::test_cast_entries_parse_an_outfit_only_with_its_keys" \
    sed -i '/^def _parse_wear(/,/^    return wear$/ s/^        wear\["outfit_version"\] = outfit_version$/        pass  # MUTATED/'

# 823: the smoke test's generation probe (smoke-...) has a job type the watchdog and reconciler settle
test_mutation 823 "reconciler: a smoke probe job has a type" \
    "hfvg/activities/reconcile.py" \
    "tests/test_reconciler.py::TestJobIdPrefixes::test_watchdog_routes_a_stalled_smoke_probe_and_skips_an_unknown_job" \
    sed -i 's/^    if job_id\.startswith("smoke-"):$/    if False:  # MUTATED/'

# 824: a job id with an unknown prefix is logged and skipped, never fails the whole watchdog pass
test_mutation 824 "stall watchdog: an unknown job id is skipped, the pass goes on" \
    "hfvg/activities/reconcile.py" \
    "tests/test_reconciler.py::TestJobIdPrefixes::test_watchdog_routes_a_stalled_smoke_probe_and_skips_an_unknown_job" \
    sed -i '/^def known_job_type(/,/^        return None$/ s/^        return None$/        raise  # MUTATED/'

# 825: the reconciler's work list skips a job id with an unknown prefix instead of failing
test_mutation 825 "reconciler: an unknown job id is skipped in the work list" \
    "hfvg/activities/reconcile.py" \
    "tests/test_reconciler.py::TestJobIdPrefixes::test_an_unknown_job_never_takes_a_place_in_the_work_list" \
    sed -i 's/^                job_type = known_job_type(job_id, "reconciler")$/                job_type = job_type_of(job_id)  # MUTATED/'

# 826: a skipped job never takes one of the work list's max_jobs places (no SQL LIMIT before the skip)
test_mutation 826 "reconciler: a skipped job takes no place in the work list" \
    "hfvg/activities/reconcile.py" \
    "tests/test_reconciler.py::TestJobIdPrefixes::test_an_unknown_job_never_takes_a_place_in_the_work_list" \
    sed -i "s/^            FROM job_ledger WHERE status = 'pending_reconcile' ORDER BY created_at, rowid\$/            FROM job_ledger WHERE status = 'pending_reconcile' ORDER BY created_at, rowid LIMIT 1  -- MUTATED/"

# 827: a reconciled smoke probe is committed but its picture is never landed on a shot
test_mutation 827 "reconciler: a smoke probe's picture is never landed" \
    "hfvg/workflows/reconcile.py" \
    "tests/test_reconciler.py::TestJobIdPrefixes::test_reconcile_settles_smoke_probes_without_landing_and_skips_an_unknown_job" \
    sed -i 's/^                    if not smoke:  # a smoke probe.s picture belongs to no shot$/                    if True:  # MUTATED/'

# 828: a smoke probe is polled as the Higgsfield still it is (not with the video provider)
test_mutation 828 "reconciler: a smoke probe is polled as a still" \
    "hfvg/workflows/reconcile.py" \
    "tests/test_reconciler.py::TestJobIdPrefixes::test_reconcile_settles_smoke_probes_without_landing_and_skips_an_unknown_job" \
    sed -i 's/args=\[job\["job_id"\], "still" if smoke else job\["job_type"\], job\["episode_id"\]\]/args=[job["job_id"], job["job_type"], job["episode_id"]]/'

# 829-858: per-episode budget and retry limits (docs/EPISODE-LIMITS.md)
test_mutation 829 "episode limits: a reservation is held to the episode's own cap and stop" \
    "hfvg/budget.py" \
    "tests/test_episode_limits.py::test_the_episode_cap_and_stop_are_the_episodes_own_when_reserving" \
    sed -i '/^    async def reserve(/,/^    async def commit(/ s/^                _limits, settings = await self\._limits_in(db, episode_id)$/                _limits, settings = None, get_budget_settings()  # MUTATED/'

test_mutation 830 "episode limits: a paid retry is checked against the episode's own round cap and per-shot limit" \
    "hfvg/budget.py" \
    "tests/test_episode_limits.py::test_round_caps_and_paid_retries_per_shot_are_the_episodes_own" \
    sed -i '/^    async def authorize_round_spend(/,/^    async def release_round_hold(/ s/^                _limits, settings = await self\._limits_in(db, episode_id)$/                _limits, settings = None, get_budget_settings()  # MUTATED/'

test_mutation 831 "episode limits: the episode's own limits replace the env defaults" \
    "hfvg/budget.py" \
    "tests/test_episode_limits.py::test_one_episodes_own_limits_leave_every_other_episode_on_the_defaults" \
    sed -i 's/^    return replace(settings, \*\*own)$/    return settings  # MUTATED/'

test_mutation 832 "episode limits: the episode's own line caps win over the gate policy and the defaults" \
    "hfvg/budget.py" \
    "tests/test_episode_limits.py::test_one_episodes_own_limits_leave_every_other_episode_on_the_defaults" \
    sed -i 's/^            caps\.update(limits\.line_caps_usd_micros)$/            pass  # MUTATED/'

test_mutation 833 "episode limits: line caps over the episode stop are refused before the lines exist" \
    "hfvg/budget.py" \
    "tests/test_episode_limits.py::test_an_episode_with_no_lines_yet_is_checked_but_has_nothing_to_move" \
    sed -i 's/^                self\._check_line_total(targets, settings)$/                pass  # MUTATED/'

test_mutation 834 "episode limits: new limits move the episode's existing lines" \
    "hfvg/budget.py" \
    "tests/test_episode_limits.py::test_setting_limits_moves_the_existing_lines_and_logs_the_change" \
    sed -i 's/^                if has_lines:$/                if False:  # MUTATED/'

test_mutation 835 "episode limits: a line holding more than its new stop refuses the whole setting" \
    "hfvg/budget.py" \
    "tests/test_episode_limits.py::test_limits_that_the_lines_cannot_take_are_refused_and_nothing_is_written" \
    sed -i 's/reason=f"episode limits: {reason}", strict=True, dry_run=dry_run)$/reason=f"episode limits: {reason}", strict=False, dry_run=dry_run)  # MUTATED/'

test_mutation 836 "episode limits: a dry run through the API writes nothing" \
    "api/main.py" \
    "tests/test_episode_limits.py::test_admins_set_and_everyone_reads_an_episodes_limits" \
    sed -i 's/^            set_by="admin", dry_run=request\.dry_run)$/            set_by="admin", dry_run=False)  # MUTATED/'

test_mutation 837 "episode limits: a dry run stores no setting" \
    "hfvg/budget.py" \
    "tests/test_episode_limits.py::test_dry_run_reports_and_writes_nothing" \
    sed -i -e 's/^                if not dry_run and changed:$/                if changed:  # MUTATED/' \
        -e '/^    async def set_episode_limits(/,/^    # ------/ s/^                if dry_run:$/                if False:  # MUTATED/'

test_mutation 838 "episode limits: clearing every limit puts the episode back on the defaults" \
    "hfvg/episode_limits.py" \
    "tests/test_episode_limits.py::test_clearing_puts_the_episode_back_on_the_defaults" \
    sed -i 's/^    if after\.is_empty():$/    if False:  # MUTATED/'

test_mutation 839 "episode limits: an unknown name (such as a server-wide balance rule) is refused" \
    "hfvg/episode_limits.py" \
    "tests/test_episode_limits.py::test_settings_are_validated_and_unknown_names_refused" \
    sed -i 's/^    if unknown:$/    if False:  # MUTATED/'

test_mutation 840 "episode limits: a stop percent of 0 is refused" \
    "hfvg/episode_limits.py" \
    "tests/test_episode_limits.py::test_settings_are_validated_and_unknown_names_refused" \
    sed -i 's/^        return _whole(name, value, 1, 100)$/        return _whole(name, value, 0, 100)  # MUTATED/'

test_mutation 841 "episode limits: the revision reserve is not an episode line cap" \
    "hfvg/episode_limits.py" \
    "tests/test_episode_limits.py::test_settings_are_validated_and_unknown_names_refused" \
    sed -i 's/ or not HIGGSFIELD_LINE_RE\.match(line) or line in reserved_lines:$/ or not HIGGSFIELD_LINE_RE.match(line):  # MUTATED/'

test_mutation 842 "episode limits: a granted recompose clip gets one slot over the episode's own limit" \
    "hfvg/activities/studio_generation.py" \
    "tests/test_episode_limits.py::test_a_granted_recompose_clip_gets_one_slot_over_the_episodes_own_limit" \
    sed -i 's/^        retry_limit = max(retry_limit, own + 1)$/        retry_limit = retry_limit  # MUTATED/'

test_mutation 843 "episode limits: moderation retries count against the episode's own paid retry limit" \
    "hfvg/activities/moderation_recovery.py" \
    "tests/test_episode_limits.py::test_moderation_retries_use_the_episodes_own_paid_retry_limit" \
    sed -i 's/^    settings = await BudgetLedger(request\["db_path"\])\.episode_settings(request\["episode_id"\])$/    settings = __import__("hfvg.budget", fromlist=["get_budget_settings"]).get_budget_settings()  # MUTATED/'

test_mutation 844 "episode limits: preflight checks the line caps against the episode's own cap and stop" \
    "hfvg/activities/preflight.py" \
    "tests/test_episode_limits.py::test_preflight_checks_the_episodes_own_line_caps_against_its_own_stop" \
    sed -i 's/^    settings = await ledger\.episode_settings(episode_id)$/    settings = __import__("hfvg.budget", fromlist=["get_budget_settings"]).get_budget_settings()  # MUTATED/'

test_mutation 845 "episode limits: preflight checks the episode's own line caps" \
    "hfvg/activities/preflight.py" \
    "tests/test_episode_limits.py::test_preflight_checks_the_episodes_own_line_caps_against_its_own_stop" \
    sed -i 's/^    caps\.update(limits\.line_caps_usd_micros if limits else {})$/    pass  # MUTATED/'

test_mutation 846 "run report: the paid retry limit is the episode's (ledger), not the worker's" \
    "hfvg/activities/run_report.py" \
    "tests/test_episode_limits.py::test_the_run_report_shows_the_limits_and_where_each_comes_from" \
    sed -i -e 's/^    rounds = {k: v for k, v in (round_stats or {})\.items() if k != "max_paid_retries_per_shot_per_round"}$/    rounds = dict(figures["rounds"] or {})  # MUTATED/' \
        -e 's/^    rounds\.update(figures\["rounds"\] or {})$/    rounds.update(round_stats or {})  # MUTATED/'

test_mutation 847 "run report: the limits the episode ran under are in the report" \
    "hfvg/activities/run_report.py" \
    "tests/test_episode_limits.py::test_the_run_report_shows_the_limits_and_where_each_comes_from" \
    sed -i 's/^        limits=figures\["limits"\],$/        limits=None,  # MUTATED/'

test_mutation 848 "run report: an episode's own limit shows the server default next to it" \
    "hfvg/run_report.py" \
    "tests/test_episode_limits.py::test_the_run_report_shows_the_limits_and_where_each_comes_from" \
    sed -i 's/^        if limit\.get("source") == "episode":$/        if False:  # MUTATED/'

test_mutation 849 "retry_shot: the validator applies the episode's own limit sent with the update" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_episode_limits_workflow.py::test_retry_shot_runs_under_the_limit_sent_with_it_and_replays_under_any_server_limit" \
    sed -i 's/^            shot_id, prompt_append, config\.MAX_SHOT_RETRIES if max_retries is None else max_retries)$/            shot_id, prompt_append, config.MAX_SHOT_RETRIES)  # MUTATED/'

test_mutation 850 "retry_shot: a sent limit that is not a whole number from 0 to 20 is refused" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_episode_limits_workflow.py::test_retry_shot_runs_under_the_limit_sent_with_it_and_replays_under_any_server_limit" \
    sed -i 's/^        problem = retry_limit_problem(max_retries)$/        problem = None  # MUTATED/'

test_mutation 851 "retry_clip: the validator applies the episode's own limit sent with the update" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_episode_limits_workflow.py::test_retry_clip_runs_under_the_limit_sent_with_it_and_replays_under_any_server_limit" \
    sed -i 's/^            config\.MAX_PAID_RETRIES_PER_SHOT_PER_ROUND if max_paid_retries is None else max_paid_retries)$/            config.MAX_PAID_RETRIES_PER_SHOT_PER_ROUND)  # MUTATED/'

test_mutation 852 "retry_clip: a recorded clip retry replays whatever the server limit is later" \
    "hfvg/workflows/episode_v2.py" \
    "tests/test_episode_limits_workflow.py::test_retry_clip_runs_under_the_limit_sent_with_it_and_replays_under_any_server_limit" \
    sed -i 's/^        problem = self\._clip_retry_problem(shot_id, reason, duration_s, clip_route)$/        problem = self._clip_retry_problem(shot_id, reason, duration_s, clip_route, config.MAX_PAID_RETRIES_PER_SHOT_PER_ROUND if max_paid_retries is None else max_paid_retries)  # MUTATED/'

test_mutation 853 "API: retry-clip sends the episode's own paid retry limit" \
    "api/main.py" \
    "tests/test_episode_limits.py::test_retry_routes_send_the_episodes_own_retry_limit_only_when_it_has_one" \
    sed -i 's/^    own_limit = await _episode_retry_limit(episode_id, "max_paid_retries_per_shot_per_round")$/    own_limit = None  # MUTATED/'

test_mutation 854 "API: a still retry sends the episode's own shot retry limit" \
    "api/main.py" \
    "tests/test_episode_limits.py::test_retry_routes_send_the_episodes_own_retry_limit_only_when_it_has_one" \
    sed -i 's/^            own_limit = await _episode_retry_limit(episode_id, "max_shot_retries")$/            own_limit = None  # MUTATED/'

test_mutation 855 "CLI: retry-shot sends the episode's own shot retry limit" \
    "hfvg/cli.py" \
    "tests/test_episode_limits.py::test_the_cli_retry_sends_the_episodes_own_shot_retry_limit" \
    sed -i 's/^        own_limit = limits\.max_shot_retries if limits else None$/        own_limit = None  # MUTATED/'

test_mutation 856 "episode limits: round status reports the episode's own round cap and paid retry limit" \
    "hfvg/budget.py" \
    "tests/test_episode_limits.py::test_round_caps_and_paid_retries_per_shot_are_the_episodes_own" \
    sed -i 's/^        settings = await self\.episode_settings(episode_id)$/        settings = get_budget_settings()  # MUTATED/'

test_mutation 857 "episode limits: the budget summary reports the episode's own cap, stop and round cap" \
    "hfvg/budget.py" \
    "tests/test_episode_limits.py::test_one_episodes_own_limits_leave_every_other_episode_on_the_defaults" \
    sed -i '/^    async def get_episode_summary(/,$ s/^            limits, settings = await self\._limits_in(db, episode_id)$/            limits, settings = None, get_budget_settings()  # MUTATED/'

test_mutation 858 "QC judge line: sized with the episode's own stop percent" \
    "hfvg/qc/judges.py" \
    "tests/test_episode_limits.py::test_the_qc_judge_line_is_sized_with_the_episodes_stop_percent" \
    sed -i 's/^        percent = (await ledger\.episode_settings(episode_id))\.stop_percent$/        percent = 80  # MUTATED/'

# 859-882: an episode without a show.json gets the neutral default profile; a pin keeps an episode that
# started under the legacy adapter on it (docs/SHOW-PROFILE.md)
test_mutation 859 "show profile: an episode with a prompt kit falls back to the legacy adapter again" \
    "hfvg/show_profile.py" \
    "tests/test_show_profile_neutral_fallback.py::test_an_episode_with_only_a_prompt_kit_and_shots_gets_the_neutral_default" \
    sed -i 's|^    if folder is not None and read_pin(folder) is not None:$|    if folder is not None and (read_pin(folder) is not None or (folder / "prompt_kit.json").is_file()):  # MUTATED|'

test_mutation 860 "show profile: a pin is ignored" \
    "hfvg/show_profile.py" \
    "tests/test_show_profile_neutral_fallback.py::test_a_pin_puts_the_episode_on_the_legacy_adapter" \
    sed -i 's/^    if folder is not None and read_pin(folder) is not None:$/    if False:  # MUTATED/'

test_mutation 861 "show profile: a pin naming another profile is accepted" \
    "hfvg/show_profile.py" \
    "tests/test_show_profile_neutral_fallback.py::test_a_pin_that_does_not_validate_raises_never_falls_back[other-profile]" \
    sed -i 's/^    if data\.get("profile") not in PINNABLE:$/    if False:  # MUTATED/'

test_mutation 862 "show profile: a pin is written next to the episode's own show.json" \
    "hfvg/show_profile.py" \
    "tests/test_show_profile_neutral_fallback.py::test_write_pin_refuses_what_it_cannot_pin" \
    sed -i 's|^    if (folder / PROFILE_FILE)\.is_file():$|    if False:  # MUTATED|'

test_mutation 863 "show profile: a pin without a reason is written" \
    "hfvg/show_profile.py" \
    "tests/test_show_profile_neutral_fallback.py::test_write_pin_refuses_what_it_cannot_pin" \
    sed -i 's/^    if not reason\.strip():$/    if False:  # MUTATED/'

test_mutation 864 "pins migration: episodes that read the env profile are pinned to the adapter" \
    "hfvg/show_profile.py" \
    "tests/test_show_profile_neutral_fallback.py::test_the_migration_pins_nothing_when_the_env_profile_was_the_fallback" \
    sed -i 's/^    return not os\.getenv(PROFILE_PATH_ENV, "")\.strip() and legacy_show\.has_legacy_inputs(folder)$/    return legacy_show.has_legacy_inputs(folder)  # MUTATED/'

test_mutation 865 "pins migration: an episode with its own show.json or a pin is pinned again" \
    "hfvg/show_profile.py" \
    "tests/test_show_profile_neutral_fallback.py::test_the_migration_pins_the_episodes_that_started_under_the_adapter_once" \
    sed -i 's|^    if not folder\.is_dir() or (folder / PROFILE_FILE)\.is_file() or (folder / PIN_FILE)\.is_file():$|    if not folder.is_dir():  # MUTATED|'

test_mutation 866 "pins migration: runs again at every start" \
    "hfvg/migrations.py" \
    "tests/test_show_profile_neutral_fallback.py::test_the_migration_pins_the_episodes_that_started_under_the_adapter_once" \
    sed -i 's/^    if conn\.execute("SELECT 1 FROM schema_migrations WHERE version = ?", (SHOW_PROFILE_PINS_MIGRATION,))\.fetchone():$/    if False:  # MUTATED/'

test_mutation 867 "pins migration: a pin that cannot be written is skipped and the migration recorded" \
    "hfvg/migrations.py" \
    "tests/test_show_profile_neutral_fallback.py::test_a_pin_that_cannot_be_written_leaves_the_migration_to_run_again" \
    sed -i 's/^        \(write_pin(episode_id, reason=SHOW_PROFILE_PIN_REASON, .*\)$/        with __import__("contextlib").suppress(OSError): \1  # MUTATED/'

test_mutation 868 "API start: the pins migration is not run" \
    "hfvg/migrations.py" \
    "tests/test_show_profile_neutral_fallback.py::test_the_api_start_migrations_pin_the_started_episodes" \
    sed -i 's/^    await migrate_show_profile_pins(db_path)$/    pass  # MUTATED/'

test_mutation 869 "worker: the pins migration is not run before it connects" \
    "hfvg/worker.py" \
    "tests/test_show_profile_neutral_fallback.py::test_the_worker_pins_the_started_episodes_before_it_connects" \
    sed -i 's/^    await migrate_show_profile_pins(config\.database_path())$/    pass  # MUTATED/'

test_mutation 870 "prompt lint: an episode without a show profile or pin compiles its kit as before" \
    "hfvg/prompt_lint.py" \
    "tests/test_default_prompt_lint.py::test_explicit_default_profile" \
    sed -i 's/^    if not pinned and not override:$/    if False:  # MUTATED/'

test_mutation 871 "prompt lint: a kit's own lint object is dropped, not refused, without a show profile" \
    "hfvg/prompt_lint.py" \
    "tests/test_default_prompt_lint.py::test_a_lint_object_is_refused_for_an_episode_without_a_show_profile[rules]" \
    sed -i -e 's/^    if isinstance(data\.get("lint"), dict):$/    if False:  # MUTATED/' \
        -e 's/^    if data\.get("lint", DEFAULT_LINT_PROFILE) != DEFAULT_LINT_PROFILE:$/    if isinstance(data.get("lint"), str) and data["lint"] != DEFAULT_LINT_PROFILE:  # MUTATED/'

test_mutation 872 "prompt lint: any lint value gets the neutral lint without a show profile" \
    "hfvg/prompt_lint.py" \
    "tests/test_default_prompt_lint.py::test_any_other_lint_value_fails_closed_without_a_show_profile[strict]" \
    sed -i 's/^    if data\.get("lint", DEFAULT_LINT_PROFILE) != DEFAULT_LINT_PROFILE:$/    if False:  # MUTATED/'

test_mutation 873 "prompt lint: the neutral lint drops the kit's continuity locks" \
    "hfvg/prompt_lint.py" \
    "tests/test_default_prompt_lint.py::test_default_profile_applies_the_kits_top_level_continuity_locks" \
    sed -i 's/^    return neutral_lint_kit(data\.get("continuity_locks")), notice$/    return neutral_lint_kit(), notice  # MUTATED/'

test_mutation 874 "shot data: shots read without a profile carry the first series' flags again" \
    "hfvg/shot_data.py" \
    "tests/test_show_profile_neutral_fallback.py::test_the_readers_without_a_profile_get_the_neutral_default" \
    sed -i 's/^    profile = profile if profile is not None else neutral_profile()$/    profile = profile if profile is not None else __import__("hfvg.compat.legacy_show", fromlist=["series_profile"]).series_profile()  # MUTATED/'

test_mutation 875 "beatmap parser: rows read without a profile get the first series' codes again" \
    "hfvg/episode_parser.py" \
    "tests/test_show_profile_neutral_fallback.py::test_the_readers_without_a_profile_get_the_neutral_default" \
    sed -i 's/^        profile = neutral_profile()$/        return legacy_show.CHARACTER_CODES, legacy_show.ROLE_PREFIX  # MUTATED/'

test_mutation 876 "moderation lint: no episode means the first series' profile again" \
    "hfvg/moderation_lint.py" \
    "tests/test_show_profile_neutral_fallback.py::test_the_readers_without_a_profile_get_the_neutral_default" \
    sed -i 's/^    return neutral_profile()$/    return legacy_show.series_profile()  # MUTATED/'

test_mutation 877 "headcount: no episode registers the first series' flag figures again" \
    "hfvg/qc/headcount.py" \
    "tests/test_show_profile_neutral_fallback.py::test_the_readers_without_a_profile_get_the_neutral_default" \
    sed -i 's/ if episode_id else neutral_profile())$/ if episode_id else __import__("hfvg.compat.legacy_show", fromlist=["series_profile"]).series_profile())  # MUTATED/'

test_mutation 878 "prompt validation: ambient motion without a profile uses the first series' suggestions again" \
    "hfvg/qc/prompt_validation.py" \
    "tests/test_show_profile_neutral_fallback.py::test_the_readers_without_a_profile_get_the_neutral_default" \
    sed -i 's/^        profile = neutral_profile()$/        profile = __import__("hfvg.compat.legacy_show", fromlist=["series_profile"]).series_profile()  # MUTATED/'

test_mutation 879 "edit plan: reused clips without a profile carry the first series' flags again" \
    "hfvg/edit_plan.py" \
    "tests/test_show_profile_neutral_fallback.py::test_the_readers_without_a_profile_get_the_neutral_default" \
    sed -i 's/^    profile = profile if profile is not None else neutral_profile()$/    profile = profile if profile is not None else __import__("hfvg.compat.legacy_show", fromlist=["series_profile"]).series_profile()  # MUTATED/'

test_mutation 880 "CLI: pin-started writes the pins without --apply" \
    "hfvg/cli.py" \
    "tests/test_show_profile_neutral_fallback.py::test_the_cli_previews_the_pins_without_writing_then_applies_them" \
    sed -i 's/^    if apply_now:$/    if True:  # MUTATED/'

test_mutation 881 "API: the show profile leaves out the episode's pin" \
    "api/main.py" \
    "tests/test_show_profile_all_human.py::test_members_read_the_show_profile_an_episode_gets" \
    sed -i 's/ \*\*profile\.summary(), "pin": pin,$/ **profile.summary(), "pin": None,  # MUTATED/'

test_mutation 882 "parse_beatmap_activity: a pinned episode's beatmap is parsed with the neutral default" \
    "hfvg/activities/workflow_support.py" \
    "tests/test_show_profile_pin_replay.py::test_the_migration_pins_a_started_run_so_its_next_parse_matches_the_history[open_run_heartbeat_timeout.json]" \
    sed -i 's/^    profile = episode_profile(episode_id) if episode_id else None$/    profile = None  # MUTATED/'

# 883-885: the default gate policy project is the neutral one (docs/GATE-POLICY.md)
test_mutation 883 "gate policy: a policy the deployment names for the neutral project is reported as the neutral one" \
    "hfvg/show_profile.py" \
    "tests/test_gate_policy_neutral.py::test_a_policy_the_deployment_names_for_the_default_project_is_reported_as_the_deployments" \
    sed -i 's/^        origin = "deployment"  # the deployment names the policy of the neutral project, the active one$/        pass  # MUTATED/'

test_mutation 884 "gate policy: the default project is the first series' demo again" \
    "hfvg/gates.py" \
    "tests/test_gate_policy_neutral.py::test_the_default_project_is_the_neutral_one" \
    sed -i 's/^    active = os\.getenv("HFVG_PROJECT", NEUTRAL_PROJECT)$/    active = os.getenv("HFVG_PROJECT", "demo")  # MUTATED/'

test_mutation 885 "gate policy: the budget getters read the first series' episode when none is named" \
    "hfvg/gates.py" \
    "tests/test_gate_policy_neutral.py::test_the_budget_getters_name_no_default_episode" \
    sed -i 's/^    def get_budget(self, episode: str) -> dict\[str, Any\]:$/    def get_budget(self, episode: str = "ep04") -> dict[str, Any]:  # MUTATED/'

# 886: the replay an operator runs before a worker deploy (docs/SHOW-PROFILE.md, Pins)
test_mutation 886 "replay_histories: a history that does not replay still exits 0" \
    "scripts/replay_histories.py" \
    "tests/test_replay_histories_script.py::test_a_history_that_does_not_replay_fails_the_check" \
    sed -i 's/^    return 1 if failed else 0$/    return 0  # MUTATED/'

# Print final summary (no `set -e` exit here: the results file and the clean-tree check must run)
if print_summary; then exit_code=0; else exit_code=1; fi

# Per-id results for scripts/redgreen_coverage.py (CI uploads this file as an artifact).
mkdir -p "$(dirname "$RESULTS_FILE")"
{
    printf '# shard\t%s\t%s\t%s\t%s\n' "$SHARD_NUM" "$TOTAL_SHARDS" "$CURRENT_COMMIT" "$((DECL_ORDINAL + 1))"
    for i in "${!MUTATION_IDS[@]}"; do
        printf '%s\t%s\t%s\n' "${MUTATION_IDS[$i]}" "${MUTATION_RESULTS[$i]}" "${MUTATION_REASONS[$i]//$'\t'/ }"
    done
} > "$RESULTS_FILE"
echo "Per-mutation results written to $RESULTS_FILE (${#MUTATION_IDS[@]} entries, declared ordinals: $((DECL_ORDINAL + 1)))"

# Return to main workspace and verify it's clean
cd "$WORKSPACE_ROOT"

echo ""
log_header "VERIFYING MAIN WORKSPACE IS CLEAN"
if [ -n "$(git status --porcelain -- hfvg api)" ]; then
    echo -e "${RED}✗✗✗ CRITICAL: Main workspace has uncommitted changes in hfvg/ or api/${NC}"
    echo -e "${RED}Mutations leaked into the working tree!${NC}"
    git status --porcelain -- hfvg api
    exit 1
else
    echo -e "${GREEN}✓ Main workspace is clean (no mutations leaked)${NC}"
fi

exit $exit_code
