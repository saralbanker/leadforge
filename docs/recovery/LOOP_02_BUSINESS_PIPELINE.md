# Loop 2 business pipeline

Completed the three business-pipeline phases on top of Loop 1's offline-verified operational backend (`074444e5ac33e11954a0d4664058d85663300b43` on `recovery/v2-2026-12-09`) without altering Loop 1's schema v2 operational store, clearing STOP, modifying held historical databases, sending mail, or enabling production scheduling. CMP-34 remains open and globally blocking on the held production candidate.

## Architecture and reuse

- **Loop 1 operational authority** (`leadforge/operational/`) stays unchanged (`application_id=1279676240`, `user_version=2`). Control Room reads status, attempts, quarantines, reconciliations, mailbox events, suppressions and prior contacts from it, and delegates STOP, sandbox resume, permanent suppressions, prior-contact exclusions, and `prepare-batch` directly to it.
- **Workspace SQLite store** (`leadforge/pipeline/workspace.py`) holds non-authoritative workflow state: `prospects`, `prospect_evidence`, `email_templates`, `opportunities`, `email_drafts`, `settings` (schema-level `CHECK` rejects `smtp.*`, `*password*`, `*secret*`, `*token*`, `*api_key*`, `*credential*`, `*oauth*`), and `activity_log`. Its `opportunities` and `email_drafts` tables match `leadforge.operational.scheduler.prepare()` natively so Loop 1 reads approved, unsent drafts read-only with zero glue code.
- **Reused repository modules**: `leadforge.normalizer`, `leadforge.enrichment.aggregator`, `leadforge.enrichment.base`, `leadforge.enrichment.website`, `leadforge.outreach.cleaning`, `leadforge.outreach.content_classifier`, `leadforge.outreach.discovery`, `leadforge.outreach.quality`, and the existing React components (`MetricCard`, `ProgressBar`, `EmptyState`, `ErrorState`, `LoadingSpinner`) and CSS theme tokens in `frontend/src/index.css`.

## Implemented phases

### Phase 1 — Discovery and qualification (`leadforge/pipeline/discovery.py`)

- Read-only reuse of existing business records via `WorkspaceStore.import_from_existing_db()` (`?mode=ro`, never mutating source DBs; `/mnt/data/leadforge_data/db/leadforge.db` holds 196 businesses, 20 permanent suppressions, 95 prior contacts).
- Permitted public IndiaMART discovery (`discover_indiamart_public`) with verified TLS (`verify=True`), no fabricated ratings/reviews/emails, and explicit `blocked` return on HTTP 403/429/503 or anti-bot/CAPTCHA challenge pages without bypassing.
- Official website enrichment (`enrich_official_website`) with SSRF private/loopback blocking, platform/aggregator skipping, same-business redirect enforcement, `mailto` and body extraction, and SHA-256 `evidence_ref` provenance snippets.
- Freemail addresses retained for individual review with provider tagging (`gmail`, `yahoo`, `outlook`, `rediffmail`, `icloud`, `proton`, `aol`) and `email_review_required=True`.
- `domain_mx_status` strictly separated from `mailbox_status` (`DOMAIN_MX_VALID` never claims confirmed mailbox validity).
- Ahmedabad geography filtering (`380`/`382` PIN prefixes, Ahmedabad industrial areas, competing-city override), deduplication, and historical exclusions (`permanent_suppressions`, `prior_contacts`, `acceptances`).
- Discoveries stage as `PENDING_REVIEW` and never authorize outreach.

### Phase 2 — Lightweight LM adapter and validation (`leadforge/pipeline/drafting.py`)

- Compact sanitized evidence extraction (`extract_business_evidence`) treating all scraped text as untrusted data and stripping prompt-injection tokens/patterns before LM input.
- Single lightweight `LocalLMAdapter` supporting local Ollama (`/api/tags`, `/api/generate`) and OpenAI-compatible `llama-server` (`/v1/models`, `/v1/chat/completions`). Blocks paid remote API hosts and gives the model zero tool/command/send authority.
- **Local runtime status observed**: `ollama` service is active at `http://127.0.0.1:11434` with no models currently pulled (`{"models":[]}`); `llama-cli` and `llama-server` binaries are installed at `/usr/bin/`. No model was downloaded or paid API added.
- LM offline, HTTP error, timeout, malformed JSON, or ungrounded numeric/rating/tenure claims NEVER fabricate observations; drafting falls back explicitly to honest `template_only` copy citing only verified record fields and surfaces `lm_status`/`lm_error`.
- Editable Orvion website design & development templates with safe `{{placeholder}}` rendering (no `eval` or attribute traversal) and template validation requiring opt-out wording.
- Manual edits set `manual_edited=True`, reset status to `PENDING_REVIEW`, and re-run deterministic `validate_draft()` (recipient syntax, exclusions, subject bounds/no CRLF, body word count, unresolved placeholders, opt-out wording, injection leak, banned social-proof/workflow-diagnosis claims, and factual grounding). Approval is blocked on any failure.

### Phase 3 — Functional Control Room (`leadforge/control_room_api.py`, `frontend/`)

- FastAPI router mounted at `/api/control-room/*` on `leadforge.server` (existing quarantined legacy routes remain quarantined).
- Injectable `create_control_room_router(workspace_db=..., operational_db=..., source_db=...)` with zero credential exposure and `production_enabled: False`.
- Six React workflows reusing existing theme/components (and removing the misleading global "Send Approved" button):
  - **Overview**: quota (`daily_used / daily_cap`), scheduler readiness, STOP/CMP-34 banners, reconciliation, LM status, errors, and recent activity.
  - **Prospects**: search/filter, reuse existing DB, public IndiaMART discovery, website enrichment, evidence drawer with SHA-256 `evidence_ref`, and review actions (`APPROVED_FOR_DRAFT`, `HELD`, `EXCLUDED`).
  - **Email Studio**: editable templates, real recipient selector, LM status/generation, manual edit, deterministic validation checklist, and draft approval (never authorizes sending).
  - **Outreach**: Loop 1 SQLite status, window/caps/pacing, attempts history, reviewed batch preparation (`scheduler.prepare()`), and STOP / sandbox-resume with required operator decision text.
  - **Inbox**: replies, bounces, opt-outs, opportunities, quarantines, permanent suppressions, and sandbox suppression/prior-contact recording.
  - **Settings**: non-secret business filters, LM config, sender identity/compliance footer, and runtime DB summary.

## Defects caught and fixed during verification

1. **Ahmedabad geography precedence bug** (`leadforge/pipeline/discovery.py`): searching IndiaMART for `"Ahmedabad"` populated `city="Ahmedabad"` on returned records, which took precedence over explicit competing cities/PIN codes in `address`/`area` (e.g. `"Andheri, Mumbai 400053"`). Fixed so specific PIN codes and city names in `area`/`address` take precedence over the search-query `city`.
2. **React component prop mismatches** (`frontend/src/control-room/*.jsx`, `frontend/src/App.jsx`): existing `EmptyState` requires `icon`, `ProgressBar` requires `{ value, max, label }`, and `LoadingSpinner` uses `label` (not `message`). Fixed before Playwright verification.
3. **API base URL when served directly from FastAPI** (`frontend/src/App.jsx`): replaced hardcoded `http://127.0.0.1:8000/api` fallback with relative `/api` (still honoring `VITE_API_BASE`) so the built Control Room works on any local port as well as behind Vite's proxy.
4. **Unused imports** (`leadforge/pipeline/drafting.py`, `tests/test_loop2_business_pipeline.py`): removed for clean Ruff pass.

## Verification results

- **Loop 1 operational backend suite** (`run-loop01-verification.sh` on `ea309a7` under kernel-verified IPv4/IPv6 network namespace isolation): **245 passed, 1 existing Starlette warning** in 20.07s.
- **Loop 2 end-to-end suite** (`tests/test_loop2_business_pipeline.py`): **8 passed** (discovery/blocks/dedup/exclusions/read-only reuse, SSRF/MX distinction, prompt-injection sanitization, paid-host blocking, LM offline/malformed/hallucination refusal, template & draft deterministic validation, full Control Room API flow + Loop 1 `prepare-batch` + held-candidate 409 refusal + secret-setting 400 rejection).
- **Ruff**: `All checks passed!` across `leadforge/pipeline/`, `leadforge/control_room_api.py`, and `tests/test_loop2_business_pipeline.py`. (Pre-existing style warnings in legacy `leadforge/server.py` were left untouched.)
- **Frontend lint & build** (`frontend/`): `oxlint` passed with **0 errors** (0 warnings in new Control Room files; 12 pre-existing warnings in untouched `LocalLMControl.jsx`); `vite build` succeeded cleanly (`dist/assets/index-IObFd-v9.js`, 254.05 kB) in 209ms.
- **Playwright rendered UI E2E** (headless Chromium against real built `frontend/dist` served by FastAPI with isolated scratch DBs): exercised all 6 workflows — Reuse Existing DB → freemail/gmail visibility → Evidence drawer → Approve for Draft → Email Studio draft generation (`template_only` with offline LM) → Approve Draft → Outreach `prepare-batch` → Inbox → Settings — with **0 console errors, 0 page errors, and 0 4xx/5xx responses**.
- **Held-data integrity** (`sha256sum -c held-data.sha256` from Loop 1 checkpoint):
  - `/mnt/data/leadforge_data/candidates/sqlite_phase1_0ef8e35/operational_candidate.db`: **OK**
  - `/mnt/data/leadforge_data/db/leadforge.db`: **OK**
  - `/mnt/data/projects/leadforge/leadforge/leadforge.db`: **OK**

## Commits

- `51bcbe3` — `Implement Loop 2 discovery, LM drafting adapter and Control Room API`
- `ea309a7` — `Connect Control Room UI six workflows to Loop 1 and Loop 2 APIs`
- Plus this report commit (`docs/recovery/LOOP_02_BUSINESS_PIPELINE.md`).

Note: pre-existing untracked workspace files (`.agents/`, `AGENTS.md`, `docs/agent-workflows/`) were left untracked as before.

## Exact Loop 3 handoff

Start from this report commit on `recovery/v2-2026-12-09` in `/mnt/data/projects/leadforge/leadforge`.

1. **Pull one lightweight local model** (when online/authorized) such as `ollama pull qwen2.5:3b` (or point `lm.provider=openai_compat` to a local `llama-server`), then verify `/api/control-room/lm/status` reports `connected: true, model_available: true`.
2. **Launch Control Room locally on scratch/working DBs** (never pointing `LEADFORGE_OPERATIONAL_DB` writes at the held candidate):
   - `LEADFORGE_WORKSPACE_DB=output/leadforge_workspace.db`
   - `LEADFORGE_SOURCE_DB=/mnt/data/leadforge_data/db/leadforge.db` (opened strictly `?mode=ro`)
   - `LEADFORGE_OPERATIONAL_DB=<sandbox-or-held-ro.db>`
   - Serve via `uvicorn leadforge.server:app --host 127.0.0.1 --port 8000` (serves `frontend/dist` at `/` and API at `/api/control-room/*`).
3. **Reuse existing records first** using **Prospects → Reuse Existing DB** to stage the 196 existing businesses with historical exclusions applied before running permitted public IndiaMART discovery.
4. **Loop 1 / Founder prerequisites remain unchanged**: CMP-34 read-only mailbox inspection & disposition, credential rotation/OAuth setup, full street postal address verification in Settings, explicit review of freemail contacts, clean reconciliation, and separate authorization for any batch authorization or live dispatch (still CLI-only).
