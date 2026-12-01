# Provider Authentication for Headless Production

Research and decisions for running Higgsfield (image/video generation) and ElevenLabs (audio) in a headless server-side worker without interactive OAuth.

**Date**: 2026-10-03  
**Status**: Headless auth via API keys SUPPORTED for both providers  
**Research Method**: Verified against actual SDK source code and official documentation

---

## Summary

Both Higgsfield Cloud API and ElevenLabs support headless server-side auth using API keys from environment variables. No interactive OAuth sign-in required for production workflows.

### Credentials Required

| Provider | Env Var(s) | How to Obtain | Verified Docs |
|----------|---------|---------------|------|
| **Higgsfield Cloud** | `HF_KEY` (as `"key-id:key-secret"`) **OR** `HF_API_KEY` + `HF_API_SECRET` | [Higgsfield Cloud Dashboard](https://cloud.higgsfield.ai) | [GitHub README](https://github.com/higgsfield-ai/higgsfield-client#authentication) |
| **ElevenLabs** | `ELEVENLABS_API_KEY` (SDK auto-detects) | [ElevenLabs Profile Settings → API Key](https://elevenlabs.io/app/settings/api-keys) | [API Docs](https://docs.elevenlabs.io/api-reference/authentication) |

---

## 1. Higgsfield Authentication

### ⚠️ Critical: MCP vs Cloud API Accounts

Higgsfield provides **two separate services** with **separate billing**:

1. **MCP Server** (`@higgsfield/mcp-server`)
   - Uses higgsfield.ai app credits (the MCP server you see in Cursor)
   - Browser-based OAuth flow
   - **NOT available as a headless API**
   - Credits purchased through higgsfield.ai

2. **Cloud API** ([cloud.higgsfield.ai](https://cloud.higgsfield.ai))
   - **Separate billing system** from MCP app
   - Headless API with key-based auth
   - Official SDK: [`higgsfield-client`](https://github.com/higgsfield-ai/higgsfield-client) (PyPI package name: `higgsfield-client`)
   - **Owner would need a separate Cloud API account**

**Decision**: Use Higgsfield Cloud API for headless generation. This requires Owner to:
1. Create account at cloud.higgsfield.ai
2. Purchase credits separately from app credits
3. Generate API key + secret pair

### Verified Implementation

**Installation:**
```bash
pip install higgsfield-client
```

**Authentication** (verified from [SDK README](https://raw.githubusercontent.com/higgsfield-ai/higgsfield-client/main/README.md)):

```python
import higgsfield_client
from higgsfield_client import AsyncClient

# Option 1: Single combined key (environment)
# export HF_KEY="your-key-id:your-key-secret"
result = await higgsfield_client.subscribe_async(
    'application-path',
    arguments={...}
)

# Option 2: Separate key and secret (environment)
# export HF_API_KEY="your-key-id"
# export HF_API_SECRET="your-key-secret"
client = AsyncClient()  # Auto-detects from env

# Option 3: Explicit in code (NOT recommended for production)
client = AsyncClient(api_key="key-id:key-secret")
```

### Available Models & Paths

**⚠️ UNVERIFIED**: The following model paths are based on the PIPELINE-LESSONS.md references and the README example (`bytedance/seedream/v4/text-to-image`). **The exact model paths for GPT Image 2, Seedance 2.5, and Kling 3.0 could not be verified** from public documentation.

Likely model paths (UNVERIFIED):
- Image generation: `bytedance/seedream/v4/text-to-image` or similar
- Video generation: Model path for Seedance 2.5 / Kling 3.0 not confirmed
- **Owner must verify available models** in Cloud API dashboard

**Verified API methods** (from SDK source):

```python
import higgsfield_client
from higgsfield_client import AsyncClient, Completed, Failed, NSFW, InProgress, Queued

client = AsyncClient()

# Submit and wait (blocks until complete)
result = await higgsfield_client.subscribe_async(
    'model-path',
    arguments={
        'prompt': 'A cozy mountain resort lobby',
        'resolution': '2K',  # Example from README
        # Other params depend on model
    }
)

# Submit and poll manually
controller = await higgsfield_client.submit_async(
    'model-path',
    arguments={...},
    webhook_url='https://example.com/webhook'  # Optional
)

# Poll for status
async for status in controller.poll_request_status():
    if isinstance(status, Queued):
        print("Queued")
    elif isinstance(status, InProgress):
        print("In progress")
    elif isinstance(status, Completed):
        print("Done!")
        break
    elif isinstance(status, (Failed, NSFW)):
        print("Error or blocked")
        break

# Get final result
result = await controller.get()

# File upload (for start images / references)
url = await higgsfield_client.upload_file_async('path/to/image.png')
```

### Credit Tracking & Costs

**⚠️ UNVERIFIED**: No balance check or cost estimation endpoint found in SDK documentation.

The SDK README shows:
- ✅ Submit jobs with `subscribe` or `submit`
- ✅ Poll job status with `status()` or `poll_request_status()`
- ✅ Cancel jobs with `cancel()`
- ❌ No `get_balance()` endpoint visible
- ❌ No `get_cost()` or `estimate_cost()` endpoint visible

**Implication**: Cost tracking must be done client-side using the model cost card from PIPELINE-LESSONS.md §5.1. Actual costs would come from Higgsfield Cloud dashboard after jobs complete.

### Moderation Handling (NSFW Status)

**Verified** from SDK:  
- `NSFW` is a **status type** returned by `poll_request_status()`, not an exception
- NSFW jobs have status `isinstance(status, higgsfield_client.NSFW)`
- Per PIPELINE-LESSONS.md: Seedance 2.5 false-flagged ~46% of Ep02 wet/mud shots
- Per PIPELINE-LESSONS.md: Refunds applied automatically (0 net credits, but time lost)

**Implementation**:  
Map `NSFW` status to `ContentBlockError` in our adapter, triggering recovery ladder:
1. Rephrase once with fresh media upload
2. Switch to Kling 3.0 (never blocked in Ep02)
3. Never fall back to Ken Burns or static holds

---

## 2. ElevenLabs Authentication

### API Key Authentication

**Verified** from [official docs](https://docs.elevenlabs.io/api-reference/authentication):

ElevenLabs uses simple API key authentication with `xi-api-key` header.

**Installation:**
```bash
pip install elevenlabs
```

**Authentication** (verified from [SDK](https://pypi.org/project/elevenlabs/)):

```python
from elevenlabs.client import ElevenLabs

# Auto-detects ELEVENLABS_API_KEY environment variable
client = ElevenLabs()

# Or explicit
client = ElevenLabs(api_key="your-api-key")

# Text-to-speech (verified endpoint exists)
audio_generator = client.text_to_speech.convert(
    voice_id="YOUR_VOICE_ID",  # any voice id from your ElevenLabs voice library
    text="This is a short synthetic test line.",
    model_id="eleven_multilingual_v2"
)

# Returns generator, iterate or stream
for chunk in audio_generator:
    # Process audio bytes
    pass

# Sound effects (verified endpoint: text_to_sound_effects)
audio = client.text_to_sound_effects.convert(
    text="Gentle hot spring water bubbling",
    duration_seconds=5.0
)

# Music generation (verified endpoint: music)
music = client.music.generate(
    prompt="Calm Japanese ambient music with koto",
    duration_seconds=30
)
```

### Available Endpoints (Verified)

From SDK introspection, ElevenLabs client has these verified attributes:
- `text_to_speech` ✅
- `text_to_sound_effects` ✅  
- `music` ✅
- `models` ✅
- `voices` ✅
- `user` ✅ (likely includes usage/subscription)
- `usage` ✅
- `history` ✅

**⚠️ PARTIALLY VERIFIED**: Cost estimation not directly documented. The `usage` endpoint likely provides quota info.

### Cost tracking (G-AUD-COST)

Every live ElevenLabs call (TTS, SFX, music) is wrapped by `hfvg/activities/audio.py`:

1. **Reserve** before the call (`reservation_usd_micros`): the larger of the official API price
   estimate (TTS $0.08 / 1k characters, Flash $0.04; SFX $0.12 / min; music $0.15 / min) and the
   documented **credit upper bound** x `ELEVENLABS_USD_PER_CREDIT`:
   TTS 1 credit per character (multilingual v2 / v3; Flash/Turbo bill 0.5-1), SFX 40 credits per
   second when the duration is set (200 per generation when automatic), music 900 credits per
   minute (https://elevenlabs.io/pricing and the sound effects docs, checked 2026-10-25).
2. **Commit the actual** from the `character-cost` response header (credits charged; a live
   eleven_v3 request with 71 characters returned `character-cost: 28`): credits x
   `ELEVENLABS_USD_PER_CREDIT`, rounded up to the micro-dollar. The unused part of the hold is
   released. Because the reservation is the documented upper bound, the commit is <= the
   reservation; if upstream ever bills more, the actual is still committed (never hidden), an
   `overage_warning` transaction is written and the result carries `over_reservation: true`.
3. **No header**: the API price estimate is committed and the job row is flagged
   `cost_source = "estimate"` (with the header: `"provider_header"`).

`job_ledger` stores `characters` (billed input characters, TTS), `credits` (the header value)
and `cost_source` per job; older databases are migrated in place by `BudgetLedger.init_db()`.

`ELEVENLABS_USD_PER_CREDIT` (default `0.0002`): USD per credit. The default is the highest
per-credit price of any paid plan (Starter $6 / 30,000 credits; Creator $22 / 121k = 0.000182,
Pro $99 / 600k, Scale $299 / 1.8M and Business $990 / 6M are cheaper), so the ledger never
under-states spend. Set it to your plan price / included credits for exact accounting. A
non-numeric, zero or negative value refuses the job (non-retryable `InvalidCostConfig`) before
anything is reserved.

A missing `ELEVENLABS_API_KEY` (or a missing / non `id:secret` `HIGGSFIELD_API_KEY`) refuses a
live job non-retryably before preflight, the smoke-gate override log, the round hold, the
reservation and the job row (G-AUD-KEY). Dry runs need no keys.

### Voice selection

Voice ids, voice settings and per-episode audio budgets are project data: keep them in the
project's own handbook / plan files (see `examples/demo/`), not in this document.

---

## 3. Configuration

### Environment Variables

Production workers must set:

```bash
# Higgsfield Cloud API (REQUIRED - separate from MCP app credits)
# Option 1: Combined key
export HF_KEY="your-key-id:your-key-secret"

# Option 2: Separate (both required)
export HF_API_KEY="your-key-id"
export HF_API_SECRET="your-key-secret"

# ElevenLabs (REQUIRED)
export ELEVENLABS_API_KEY="sk_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"

# Safety (harness default)
export DRY_RUN=true  # Must be explicitly false for real generation
```

### Dry-Run Safety

**HARD CONSTRAINT**: All generation code defaults to `DRY_RUN=true`.

Real API calls only when:
1. `DRY_RUN=false` is explicitly set in environment
2. API keys are present and valid
3. Human explicitly confirms via CLI (e.g., canary command)

Tests and CI **never** set `DRY_RUN=false` and never have real API keys.

### Local Development

For local testing without credits:

```bash
# .env.local (not committed)
DRY_RUN=true
HIGGSFIELD_API_KEY=mock_key_for_testing
ELEVENLABS_API_KEY=mock_key_for_testing
```

Dry-run mode:
- Returns mock responses with realistic job IDs
- Simulates delays (configurable, default ~0.1s)
- Records what would have been generated
- Logs credit estimates without spending

---

## 4. SDK Installation

```bash
# Verified package names
pip install higgsfield-client  # v0.2.0 as of 2026-10-03
pip install elevenlabs          # v2.70.0 as of 2026-10-03
```

**higgsfield-client** handles:
- Async/sync job submission and polling
- Webhook callbacks (optional)
- File uploads for references
- Status polling with backoff

**elevenlabs** handles:
- Streaming and batch audio generation
- Voice management
- Usage tracking

---

## 5. Job Polling & Idempotency

### Higgsfield Job Flow (Verified)

```python
import higgsfield_client
from higgsfield_client import Completed, Failed, NSFW, InProgress

# Submit job and get controller
controller = await higgsfield_client.submit_async(
    'model-path',
    arguments={...}
)

# Get request ID for ledger
request_id = controller.request_id

# Poll until terminal state
async for status in controller.poll_request_status():
    if isinstance(status, InProgress):
        # Send heartbeat with progress
        continue
    elif isinstance(status, Completed):
        result = await controller.get()
        asset_url = result['output_url']  # Structure depends on model
        break
    elif isinstance(status, Failed):
        raise Exception("Generation failed")
    elif isinstance(status, NSFW):
        raise ContentBlockError("Moderation block")
```

### Idempotency

Provider request IDs serve as idempotency anchors:
- Store `request_id` in ledger on first submit
- On activity retry, check ledger first
- Resume polling same request ID with `higgsfield_client.status_async(request_id=...)`
- Never double-submit the same generation

---

## 6. Testing Strategy

### Unit Tests (Zero Credits)

Mock both SDKs completely:
```python
@pytest.fixture
def mock_higgsfield(monkeypatch):
    mock_client = Mock(spec=Higgsfield)
    mock_client.images.generate.return_value = MockJob(
        id="job_mock_123",
        state="completed",
        output={"url": "https://mock.higgsfield.ai/image.png"},
        cost=6.5
    )
    monkeypatch.setattr("hfvg.providers.higgsfield.Higgsfield", lambda **kw: mock_client)
    return mock_client
```

### Integration Tests (Dry-Run)

Use real SDK imports but intercept at HTTP layer:
```python
@pytest.fixture
def vcr_cassette():
    # Record real API responses once, replay in tests
    with vcr.use_cassette("tests/fixtures/higgsfield_image_gen.yaml"):
        yield
```

### Canary Test (Real, Manual Only)

```bash
# Human runs once to verify setup
hfvg canary --model gpt_image_2 --resolution 1k --quality medium

# Prints:
# Estimated cost: 1.0 credits
# Current balance: 459.5 credits
# Confirm generation? [y/N]:
```

Never runs in CI. Only in production environment with human supervision.

---

## 7. Verified Sources

All claims in this document are verified against these sources:

**Higgsfield Cloud API:**
- ✅ SDK Repository & README: https://github.com/higgsfield-ai/higgsfield-client
- ✅ PyPI Package: https://pypi.org/project/higgsfield-client/ (v0.2.0)
- ✅ Homepage: https://cloud.higgsfield.ai
- ✅ SDK Source Code: Inspected via `import higgsfield_client; help(...)`

**ElevenLabs:**
- ✅ API Authentication Docs: https://docs.elevenlabs.io/api-reference/authentication
- ✅ PyPI Package: https://pypi.org/project/elevenlabs/ (v2.70.0)
- ✅ SDK Source Code: Inspected via `import elevenlabs.client; help(...)`

**MCP Server (NOT used for headless):**
- ✅ Higgsfield MCP: https://github.com/higgsfield-ai/mcp-server (OAuth-based, separate billing)

---

## Answers to Verification Questions

### (a) Model Availability on Higgsfield Cloud API

**Documented Model Paths** (from [docs.higgsfield.ai](https://docs.higgsfield.ai/docs/llms.txt)):

#### Video Generation (Defaults Configured)
- **Kling 3.0 Pro image-to-video**: `kling-video/v3.0/pro/image-to-video`
  - [Documentation](https://docs.higgsfield.ai/docs/models/kling-3/pro-image-to-video)
  - Native 1080p, 3-15 second duration
  - Required fields: `image_url`, `prompt`
  - Optional: `duration`, `sound`, `cfg_scale`, `last_image_url`

- **Seedance 2.5 image-to-video**: `bytedance/seedance-2.5/image-to-video`
  - [Documentation](https://docs.higgsfield.ai/docs/models/seedance-2-5/image-to-video)
  - Resolutions: 480p (draft), 720p (standard), 1080p (hero)
  - Duration: 4-30 seconds
  - Required fields: `image_url`
  - Optional: `prompt`, `duration`, `resolution`, `bitrate_mode`, `end_image_url`, `generate_audio`

#### Image Generation (Must Configure from Console)
- **GPT Image 2**: **Not found in public API model list**
  - Owner must select a still image model from the [cloud.higgsfield.ai](https://cloud.higgsfield.ai) console
  - Set `MODEL_PATH_GPT_IMAGE_2` environment variable to the verified model path
  - **Submission will fail fast** with clear error if not configured

#### Alternative Image Models (for reference)
- **Soul**: `/higgsfield-ai/soul/standard` ([OpenAPI spec](https://docs.higgsfield.ai/docs/openapi.json))
  - Note: Quickstart shows `/higgsfield-ai/soul/v2/standard` - OpenAPI version is canonical

**Configuration**:
```bash
# Video models (defaults configured, can override)
export MODEL_PATH_KLING="kling-video/v3.0/pro/image-to-video"      # Default
export MODEL_PATH_SEEDANCE="bytedance/seedance-2.5/image-to-video" # Default

# Image model (REQUIRED - no default)
export MODEL_PATH_GPT_IMAGE_2="/path/from/console"  # Must configure from cloud.higgsfield.ai
```

**Owner must**: Log into cloud.higgsfield.ai, select a still image model, and set `MODEL_PATH_GPT_IMAGE_2`.

### (b) Billing Separation: Cloud API vs MCP App

**VERIFIED**: Higgsfield Cloud API and MCP app use **separate billing systems**.

**Sources:**
- [Higgsfield Enterprise FAQ](https://higgsfield-enterprise-help.higgsfield.app/docs/faq): "web credits/packs don't apply to API usage, register at cloud.higgsfield.ai separately"
- [Higgsfield API Launch Blog](https://higgsfield.ai/blog/higgsfield-api): "separate product, USD pay-per-generation balance, MCP spends plan credits"
- [API FAQ](https://docs.higgsfield.ai/docs/help/faq): Failed and NSFW-flagged requests are NOT charged (auto-refunded)

**Billing models:**
- **MCP Server** (higgsfield.ai): Plan credits (monthly/annual subscription)
- **Cloud API** (cloud.higgsfield.ai): Pay-per-generation USD balance, top-up model

**Implication**: Owner can either:
1. Use Cloud API with a separate paid account (pay-per-generation)
2. Continue using MCP plan credits via an operator bridge (see §8 below)

### (c) Balance / Cost Endpoint

**API estimate endpoint exists** (verified in code and live canary):
- ✅ POST /estimate/{model_path} - Returns {"credits": "<str>", "usd": "<str>"}

**What exists:**
- ✅ Job submission: `submit()` / `subscribe()`
- ✅ Status polling: `status()` / `poll_request_status()`
- ✅ Result retrieval: `result()` / `get()`
- ✅ Cost estimation: `POST /estimate/{model_path}`
- ❌ No `get_balance()` method documented
- ❌ Job cancellation: not documented in public API docs (https://docs.higgsfield.ai/docs)

**Implication**: 
- Balance must be checked via cloud.higgsfield.ai dashboard
- Cost estimation is available via the estimate endpoint and is used before every generation
- Status response does NOT return actual costs; costs must be tracked client-side or checked in dashboard after completion
- **Job cancellation**: No cancel endpoint is documented in the public Higgsfield API documentation (https://docs.higgsfield.ai/docs). When a job exhausts the polling window (~30 min), the reservation remains held and manual intervention via the provider dashboard is required to confirm the job's final status.

### (d) NSFW / Moderation Status → ContentBlockError

**VERIFIED**: `NSFW` is a status type in the SDK.

**Implementation:**
```python
from higgsfield_client import NSFW
from hfvg.errors import ContentBlockError

async for status in controller.poll_request_status():
    if isinstance(status, NSFW):
        # Map to ContentBlockError to trigger recovery ladder
        raise ContentBlockError(
            f"Content moderation blocked request {controller.request_id}"
        )
```

**Recovery ladder** (from PIPELINE-LESSONS.md §3.2):
1. Detect `NSFW` status
2. Raise `ContentBlockError` (non-retryable)
3. Rephrase once with fresh media upload
4. Switch to Kling 3.0 (never blocked in Ep02)
5. Never fall back to Ken Burns or static holds

---

## Decision

✅ **APPROVED with caveats**: Use API key authentication for both providers.

**Owner must provide:**

1. **Higgsfield Cloud API** (NEW account, separate from MCP)
   - Sign up at https://cloud.higgsfield.ai
   - Generate API key + secret pair
   - Purchase credits (separate from app)
   - Set `HF_KEY="key:secret"` OR `HF_API_KEY` + `HF_API_SECRET`
   - ⚠️ **Verify available model paths in dashboard**

2. **ElevenLabs**
   - Get API key from https://elevenlabs.io/app/settings/api-keys
   - Set `ELEVENLABS_API_KEY="sk_..."`

**Known limitations:**
- No balance check endpoint (use dashboard)
- No cost estimation endpoint (use client-side model card)
- Model paths must be verified in Cloud API dashboard after signup

**Ready for headless workflows** with manual balance tracking.

---

## Seedance 2.5, Kling end frames, declined_preset_id, model routing (P2)

### Seedance 2.5 image-to-video
- Endpoint: `POST /bytedance/seedance-2.5/image-to-video`
  ([docs](https://docs.higgsfield.ai/docs/models/seedance-2-5/image-to-video)). Provider: `hfvg/providers/seedance_video.py`.
- Body (`additionalProperties: false`): `image_url` (required), `prompt`, `duration` (integer 4-30),
  `resolution` (`480p|720p|1080p`), `bitrate_mode` (`standard|high`), `end_image_url`, `generate_audio`.
  There is **no aspect-ratio parameter** (framing follows the image). We **always send `generate_audio: false`**.
- `duration < 4` is refused with a clear error before any request (the planner routes such shots to Kling).
- **Cost**: the Seedance estimate endpoint returns a pricing description, not USD, so the dollar ledger uses the
  configurable per-second rate table `MODEL_USD_PER_SECOND_MICROS["seedance-2.5"]` in `hfvg/config.py`
  (default 480p 0.2056, 720p 0.4622, 1080p 1.1372 USD/s, from Higgsfield's pricing text). These are
  **list prices before any discount**; override with `MODEL_USD_PER_SECOND_JSON`. Real billing may be lower.
- **Draft -> final**: finalizing from a `draft_job_id` is **UNVERIFIED on REST and is NOT implemented**.
  A Seedance *final* is a **fresh 1080p submit** (draft = 480p, final = 1080p).
- **Idempotency key** (`hf-sd-...`) covers model path, resolution, duration, image, end image and prompt hash.
  The Kling key now also covers model path, end image and prompt hash.

### Kling 3.0 Pro end frame
Higgsfield's public Kling 3.0 docs (docs.higgsfield.ai/docs/models/kling-3/pro-image-to-video) list the optional
final frame as **`last_image_url`** (there is no `end_image_url` on Kling). The Kling provider accepts
`end_image_url=` in Python and sends it as the documented `last_image_url` (estimate and submit). If Higgsfield
removes that field, set the end image to None; no other code path sends end frames to Kling.

### declined_preset_id (config-gated, unverified on REST)
`declined_preset_id` is documented for Higgsfield's MCP tools (`retry_literal_with`), **not in the REST model docs
reviewed**. It is therefore config-gated: set `HIGGSFIELD_DECLINED_PRESET_ID` (full UUID) and it is sent as a
top-level body field on **every job request of every model** (stills, Kling, Seedance). Default: unset (field
absent). If the REST API rejects the unknown field (422), unset the variable.

### Explicit per-shot routing (`hfvg/routing.py`)
Each shot carries `model: kling|seedance` and `tier: draft|final`. The planner refuses (fail closed,
`RoutingError`) when a field is missing/unknown, a Seedance shot is tagged `wet`, or its duration is under 4 s.
`submit_clip_job_enforced(..., model=, tags=, end_image_url=)` runs the planner in every mode.

## Prompt lint gate (P3)
`hfvg/prompt_lint.py::lint_prompt(prompt, shot_meta, kit)` runs before any estimate/reserve/provider call in
`submit_still_job_enforced`, `submit_clip_job_enforced` and the canary route. Live: any violation, missing kit or
missing `shot_meta` refuses (canary: HTTP 422). Dry: warning only. Rules: count clause with N == `shot_meta.count`;
locked-camera clause on exterior/water shots; real-time/no-slow-motion clause; forbidden phrases ("nothing else
moves", "realistic wild", bare "waves", carry/hold verbs with a moose, banned-decor words); antler clause when an
antler character is present; duck clause when the duck is present (the first series' rules: an episode
pinned to the legacy adapter, docs/SHOW-PROFILE.md "Pins"; a show sets its own in `show.json`). **Clause texts
and word lists are not in the repo**: they come from the `lint` section of the per-episode `prompt_kit.json` of
such an episode (or the file at `PROMPT_LINT_KIT_PATH`). Kit fields: `count_template` (with `{n}`), `realtime_pattern` (regex),
`locked_camera_clause`, `antler_clause`, `antler_characters`, `duck_clause`, `duck_characters`, `banned_decor`,
optional `forbidden_phrases`, `moose_names`, `carry_verbs`. `shot_meta`: `count`, `exterior`, `water`, `characters`.
A per-episode kit with no `lint` key, or `"lint": "default"` (draft-from-idea kits), gets the built-in default
profile (`default_lint_kit`: content-policy terms, "nothing else moves", the clip motion rules, the kit's
continuity locks; no series clauses; docs/CONTENT-POLICY.md "Built-in default profile"); any other `lint` value
refuses. An episode with no `show.json` and no pin gets the neutral default profile's lint (`neutral_lint_kit`);
a `lint` object in its kit is refused with the way out (a `show.json`, or a pin). A kit that cannot load refuses the live preflight and a live start (`lint_kit_problems`), and the G1
plan carries `prompt_lint` (`lint_summary`: profile, kit error, per-shot problems).
