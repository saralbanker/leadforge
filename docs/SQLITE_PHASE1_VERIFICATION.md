# SQLite consolidation Phase 1 execution journal and handoff

**PASS on 2026-12-15.** The held candidate is `/mnt/data/leadforge_data/candidates/sqlite_phase1_0ef8e35/operational_candidate.db`. Its private directory contains the migration manifest, SQLite backup, verification logs and checksums. SQLite schema version is 2. Candidate STOP is active at revision 1, launch epoch 1, with the original UTC invalidation boundary and zero active authorizations or reservations.

## Execution

1. Verified the starting engine at `22fe3273da40c826604458b90927814f49bc1d33`, clean historical truth at `0ef8e35c89f895eca0f0fa27e3f2a13ae2526130`, and the `sqlite_start_22fe327` recovery bundle. The graph report dates to `76caf584`; the operational trace used current source. The existing database and truth checkout were readable, and the candidate and checkpoint directories were writable.
2. Added versioned schema, transaction interfaces, pinned Git-blob migration and targeted regressions. The importer encountered a percent-encoded DNC alias with identical facts. It keeps both raw rows and rejects conflicting duplicates. The first broader test run had 38 passes and one assertion failure. The expected distinct prior-contact count reflected the old projection. The new assertion derives the exact set independently from sends and every historical `PRIOR_SENT` claim, including compound reasons.
3. Re-ran the full Phase 1 set with explicit test selection. **38 passed** in 37.43 seconds, including the existing lean-mirror, deterministic ETL, bad-freeze-hash and subprocess egress regressions. Ruff and Git whitespace validation passed. Network isolation was verified before pytest. The Linux user/network namespace had only loopback and empty IPv4 and IPv6 route tables, and external TCP probes returned kernel `ENETUNREACH` for both address families.
4. Committed implementation and verification fixtures at `86ede4aa00739b9a2e5535025d38f7ec57490d87`, then verified the incremental Git bundle in `/mnt/data/leadforge_backups/snapshots/sqlite_phase1_store_86ede4a/`. The existing Git hook reported graphify unavailable, so the graph index was left at its earlier revision.
5. Created two candidates from the same commit and audit bytes and compared their full database bytes and manifests. Re-running against the actual destination preserved its identity and manifest. Verified all 53 embedded pins, foreign keys and integrity. Restored the SQLite backup into a new scratch file, matched its logical dump to the candidate, and verified that it also refused to resume. The candidate artifact checksums passed.

## Recovered evidence

| Evidence | Result |
| --- | --- |
| Sends and attempt history | 32 historical sends and confirmed acceptances, 10 original attempt transition rows for 5 accepted attempts |
| Cohorts and events | 3 frozen cohorts, 30 members, 15 original mailbox events |
| Contact exclusions | 20 permanent suppressions and 112 prior-contact claims covering 98 distinct addresses |
| Unresolved evidence | CMP-34 open and blocking. The pinned attempt ledger contains zero unresolved attempt identities and no historical reservation ledger. Fixtures preserve unresolved outcomes and orphan reservations without enabling retries. |
| Jiya Enterprise | Named recipient, exact source event correlation, original `5.7.1` and `HARD_BOUNCE_5XX`; cause remains unattributed |
| Provenance | 50 truth Git blobs, two schema files and the pinned independent audit. Input-set SHA-256 `39645c7ccedadcbbdabe79197ce55c7c53c49fd033e4630b66af4ff45a1de738`. |

Rollback covered injected failure after attempt insert and partial reconciliation apply. Independent processes contended for the same reservation, and exactly one succeeded. Killing the process inside the writer fence preserved the committed armed state and rolled back the pending handoff event. Tests also covered one-use consumption, blocking ambiguity, transitions, STOP revocation, expiry, changed envelope and bytes, cap usage, restart pacing, scope supersession, and SQLite lock timeout.

Truth remained clean at the pinned commit. The deployed lean mirror SHA-256 stayed `63ca1243a05c2386e351a2e50c615a6437a970f49dcd63548f091e6facbdacf6`. The repository-local legacy DB hash also matched baseline. The available user and system systemd queries showed zero LeadForge units. No mailbox access, sends, service changes, or remote writes occurred.

## Next-session handoff

GATE-RECON and TASK-13 engineering readiness remain **VERIFIED_FAIL**. GATE-MVO remains **PENDING**. STOP-after-RCPT remains the known dispatch integration defect. The next eligible task is offline Phase 2 integration using the [SQLite operational contract](SQLITE_OPERATIONAL_AUTHORITY.md). Build immutable reconciliation inspect/review/apply around the scan revision and digest. Wire the sole dispatch path through reservation, envelope negotiation, durable arm, and the final payload fence before recording outcomes. Prove the STOP-after-RCPT and crash cases with synthetic providers under verified OS isolation.

Founder dependencies remain credential revocation and restricted rotated DRY_RUN configuration, sender/DNS/forwarding checks, copy and freemail approval, separately approved read-only mailbox access and CMP-34 disposition, and explicit approvals for cutover, publication and fresh launch. Final secret scan and a private off-machine backup destination remain external. Provider evidence may be incomplete due to purge or forwarding gaps.
