# LeadForge engineering analysis and agent skills

Reviewed the engine checkout `recovery/v2-2026-12-09` at `22fe3273da40` against its implementation, tests, and the December 11 SQLite consolidation checkpoint. The review uses `HEAD` as evidence of implemented behavior and the checkpoint as evidence of the intended architecture. All execution used isolated copies and synthetic providers.

## What LeadForge is optimizing for

1. **Actionable local B2B leads.** The MVP emphasizes businesses with weak digital presence. The current engine adds canonical business identity, enrichment, maturity and opportunity scoring, exports, and an operator dashboard. Preserve the connection between a business, its evidence, and the action available to the operator. [MVP](../../README.md), [Search orchestration](../../leadforge/control_plane.py#L186), [Discovery and export entry point](../../leadforge/main.py#L21).
2. **Traceable claims and contacts.** E1 candidate quality depends on evidence from an owned source. Contact ownership, address provenance, domain-level MX validation, and mailbox-level validation are separate questions. Draft observations need evidence the operator can inspect. A confident score, generated copy, or reachable domain alone supplies limited evidence. [Candidate building](../../scripts/e1_build_list.py#L309), [Validation models](../../leadforge/enrichment/aggregator.py#L134), [Grounding tests](../../tests/test_discovery_to_draft.py).
3. **Operator control with durable evidence.** Draft approval is an editorial decision. E1 launch authorization binds a frozen cohort to a specific operation and remains subject to STOP, suppression, history, pacing, and reconciliation. Unknown SMTP outcomes require a hold and evidence review before any retry. Permanent suppression and prior-contact exclusion have distinct meanings and lifecycles. [Dispatch gate](../../leadforge/outreach/dispatch_gate.py), [E1 send](../../scripts/e1_send.py), [Delivery outcomes](../../leadforge/outreach/deliverer.py#L134).
4. **Measure qualified responses.** The reconciliation metrics distinguish eligibility, SMTP acceptance, observed hard bounces, human replies, and qualified positive outcomes. The existing `unbounced_delivered` field measures accepted T1 businesses without an observed hard bounce. Inbox placement remains unverified. Retain the denominator and evidence source when changing reporting. [BQ-6 calculations](../../scripts/e1_reconcile.py#L847).

## Subsystem map

| Task | Read first | Follow the affected boundary |
| --- | --- | --- |
| Discovery, scoring, and export | [`run_pipeline`](../../leadforge/main.py#L21), [`SearchOrchestrator`](../../leadforge/control_plane.py#L186) | `leadforge/sil/`, `leadforge/enrichment/`, `leadforge/repositories/`, `leadforge/exporter.py` |
| Dashboard or API contract | [`App.jsx`](../../frontend/src/App.jsx), [`server.py`](../../leadforge/server.py) | Search the exact UI request path and FastAPI decorator, then the repository or service implementing it |
| Evidence to frozen outreach | [`e1_build_list.py`](../../scripts/e1_build_list.py), [`e1_lib.py`](../../scripts/e1_lib.py) | Source selection and grounding, then cohort validation, authorization, and exclusion checks |
| E1 dispatch | [`e1_send.py`](../../scripts/e1_send.py), [`dispatch_gate.py`](../../leadforge/outreach/dispatch_gate.py), [`deliverer.py`](../../leadforge/outreach/deliverer.py) | CLI preflight and reservation, then gate and fake SMTP protocol evidence |
| Reconciliation and publication | [`e1_reconcile.py`](../../scripts/e1_reconcile.py), [`e1_lib.py`](../../scripts/e1_lib.py#L345) | Mailbox coverage and correlation, attempted and confirmed outcomes, local ledger publication and recovery |
| SQLite schema or import | [`database.py`](../../leadforge/database.py), [`migrations/`](../../leadforge/migrations/), [`migrations_v2/`](../../leadforge/migrations_v2/) | Legacy app connection versus lean V2 mirror, [`reconstruct_db_from_truth.py`](../../scripts/reconstruct_db_from_truth.py#L350) |
| WhatsApp status and queue | [`queue_manager.py`](../../whatsapp_auto/foundation/queue_manager.py), [`whatsapp_reporting.py`](../../leadforge/repositories/whatsapp_reporting.py) | Operator-reviewed deep links and separate queue DB. LeadForge reporting opens that database read-only |

For test targets and a copy-paste Linux isolation recipe, see [offline verification](OFFLINE_VERIFICATION.md). For broad searches, the local graph report is an index. It predates `HEAD` and misses subsequent recovery commits, so confirm sensitive call paths with the source.

## Authority and recovery

| Store | Authority in the reviewed code | Design implication |
| --- | --- | --- |
| Legacy application SQLite | Businesses, search and enrichment records, settings, drafts, and legacy projections | Existing FastAPI and repository contracts depend on its schema. Review consumers and migrations before redirecting them. |
| E1 truth files | The dispatch path reads these for STOP, authorization, reservations, attempts, sends, reconciliation state, and suppression | The journal in `e1_lib.py` supports roll-forward of interrupted file replacement under the canonical lock. The contract still calls out incomplete generation, stale-scan, and writer coordination guarantees. |
| Lean V2 SQLite | Operational records projected from truth by ETL. Some business and discovery data is local to the lean database | The SQLite consolidation decision sets the target. A future cutover must prove that its authority and provenance are complete, preserve uncertainty, and move readers and writers coherently. |
| WhatsApp SQLite | Queue, dispatch records, and channel-specific settings | Its reporting contract is read-only from LeadForge. Treat changes to queue state as a separate operator workflow. |

The latest checkpoint records an incomplete consolidation and an active operational hold. Earlier reports cover narrower revisions or acceptance subsets. The code confirms E1 still reads filesystem truth and that the lean schema describes dispatch history as a mirror. [SQLite consolidation checkpoint](../../../LEADFORGE_V2_SQLITE_CONSOLIDATION_REPORT.md), [Lean schema](../../leadforge/migrations_v2/v2_001_lean_operational.sql), [Publication contract](../TRUTH_PUBLICATION_CONTRACT.md).

### Changes with the greatest architectural leverage

1. **Make the final dispatch boundary explicit.** The current check runs after login and before `sendmail`, which still performs the envelope exchange first. The independent fake-SMTP regression observed DATA after a synthetic STOP arrived after RCPT. A design for this area needs a precise point at which STOP takes effect, explicit coordination among writers, and tests for cancellation, accepted-but-unrecorded delivery, and safe replay. [Delivery adapter](../../leadforge/outreach/deliverer.py#L164), [Independent regression](../../../independent_safety_audit/tests/test_v1_v3_targeted.py#L19).
2. **Design authority migration around provenance and writer ownership.** Inventory the normal E1 readers and writers, use a consistent snapshot for hashing and importing, and verify that incomplete scans and unknown outcomes remain blocking after import. Before changing application defaults, prove the candidate's operational rows match the pinned inputs and document how readers and writers move during cutover and recovery. [Mirror construction](../../scripts/reconstruct_db_from_truth.py#L350), [Reconcile publication](../../scripts/e1_reconcile.py#L1135), [SQLite consolidation checkpoint](../../../LEADFORGE_V2_SQLITE_CONSOLIDATION_REPORT.md).
3. **Align legacy UI and tests with supported behavior.** The React dashboard still has delivery and scheduling calls to quarantined FastAPI routes. Preserve the hold when improving those UI states. Separate old expectations of legacy behavior from assertions about supported user workflows. The API eagerly loads settings before its lifespan migration hook, which also explains why a clean test checkout can fail during collection. [Delivery call](../../frontend/src/App.jsx#L883), [API quarantine](../../leadforge/server.py#L1774), [API initialization](../../leadforge/server.py#L20).

## Skills selected for LeadForge

| Need | Project skill | Upstream approach evaluated |
| --- | --- | --- |
| Implement a known change | [`$leadforge-code`](../../.agents/skills/leadforge-code/SKILL.md), 285 entry tokens | Matt Pocock's TDD uses observable interfaces and thin implementation slices. The local workflow adds caller compatibility, provenance, and real quarantine boundaries. [TDD](https://github.com/mattpocock/skills/blob/665a2d04a818b88e57e5f535f958794134857c25/skills/engineering/tdd/SKILL.md) |
| Change a module boundary or data authority | [`$leadforge-architecture`](../../.agents/skills/leadforge-architecture/SKILL.md), 299 entry tokens | The upstream architecture skill looks for strong interfaces and locality. Its report and companion vocabulary suit broader refactor workshops. The local version centers readers, writers, and explicit migration evidence. [Improve codebase architecture](https://github.com/mattpocock/skills/blob/665a2d04a818b88e57e5f535f958794134857c25/skills/engineering/improve-codebase-architecture/SKILL.md) |
| Diagnose an observed failure | [`$leadforge-debug`](../../.agents/skills/leadforge-debug/SKILL.md), 262 entry tokens | Matt Pocock's diagnosing skill prioritizes a fast, decisive reproduction. Superpowers adds a structured root-cause process and invokes companion skills. The local version starts at LeadForge's real failure boundary with deterministic time and isolated data. [Diagnosing bugs](https://github.com/mattpocock/skills/blob/665a2d04a818b88e57e5f535f958794134857c25/skills/engineering/diagnosing-bugs/SKILL.md), [Systematic debugging](https://github.com/obra/superpowers/blob/522986dabe61efd8bee711a6ffe30df679cf6195/skills/systematic-debugging/SKILL.md) |

The original project skills are the default for this checkout. The upstream references are available for broader design workshops or prolonged investigations. The local skills load one short entry point per primary task. Read the relevant subsystem row or test recipe only when needed. Codex discovers names and descriptions before reading a selected skill's full instructions. [Codex skill discovery](https://learn.chatgpt.com/docs/build-skills#where-codex-loads-local-skills), [Agent Skills specification](https://agentskills.io/specification).

Using `o200k_base` as a consistent tokenizer, the three names and descriptions total 117 tokens and `AGENTS.md` is 150 tokens. The upstream entry files above measure 833 for TDD, 1,343 for architecture, 2,034 for diagnosing bugs, and 2,205 for systematic debugging, before any companion references. The local entry files are about 66–88% shorter than the respective upstream files. These are static text measurements. Overall task consumption and code quality require matched runs on real tasks.

## Verification and use

- The three skills passed the skill-creator validator. Codex CLI 0.177.4 reported all three as enabled repository skills with zero load errors from the recovery workspace root, engine checkout, and `scripts/`. A symlink in the outer workspace exposes the checked-in skill directory without duplicating it.
- The [offline verification recipe](OFFLINE_VERIFICATION.md) ran eight focused dispatch, reconciliation, ETL, and discovery files in a fresh network namespace. **51 tests passed.** Seven independent regressions on the same engine revision had **6 passes and 1 failure**, the STOP timing case above.
- The broad offline run of `tests` and `whatsapp_auto/tests` recorded **1,063 passes, 59 failures, and 8 setup errors** with the AnyIO pytest plugin loaded explicitly. Most failures and setup errors raised the recovery quarantine exception. The suite also reports other issues, including campaign routing expectations. Ruff reported 229 existing findings across Python source and tests. Use affected tests and their observed baseline when evaluating agent changes.

| Example request | Expected first skill | Acceptance evidence |
| --- | --- | --- |
| Add discovery provenance to a business API response | `$leadforge-code` | Route and UI consumer checked, provenance asserted through the API |
| Design SQLite authority for E1 attempts and suppression | `$leadforge-architecture` | Current and proposed owners, pinned inputs, cutover, and replay invariants |
| A STOP appeared and the fake SMTP recorder still reached DATA | `$leadforge-debug` | Deterministic boundary reproduction and an assertion on the fake transport |
