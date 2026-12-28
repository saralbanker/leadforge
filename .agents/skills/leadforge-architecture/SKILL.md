---
name: leadforge-architecture
description: Design or review a LeadForge boundary change involving state ownership, schemas, migration, or coordination between discovery, dispatch, reconciliation, and reporting.
---

1. Map affected readers and writers from real entry points. Use the [subsystem map](../../../docs/agent-workflows/LEADFORGE_ENGINEERING_AND_SKILLS.md#subsystem-map), then verify the relevant calls and tests. Name the current owner and proposed owner for each affected state.
2. For outreach, separate three stores. The app uses legacy SQLite. E1 currently derives authority from file-backed truth. Lean V2 SQLite mirrors E1 operational data. The recorded consolidation decision targets SQLite authority after migration and cutover. Check the [authority and recovery findings](../../../docs/agent-workflows/LEADFORGE_ENGINEERING_AND_SKILLS.md#authority-and-recovery).
3. Define the interface and its invariants before moving code. For state changes, identify the transaction boundary, the external side effect, what qualifies as evidence, and how competing writers, interruption, and replay behave. Keep one authoritative writer across cutover. Spell out how uncertainty blocks dispatch and how an earlier operational state can be restored without erasing later evidence.
4. Deliver a decision with source evidence, the smallest viable implementation sequence, and acceptance tests for the affected boundaries. For an authority migration, account for input provenance, reader cutover, and rollback. Keep design verification separate from live readiness.
