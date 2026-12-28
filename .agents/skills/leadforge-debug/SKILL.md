---
name: leadforge-debug
description: Diagnose a LeadForge failure, flaky test, or regression with a minimal reproduction and evidence from the failing boundary. Covers CLI, API, dashboard, and E1 state or transport bugs.
---

1. Record the revision, entry point, expected result, and first failing assertion or state transition. Reproduce with the smallest existing test, redacted fixture, or scratch CLI case. Pin time explicitly for E1 window and reconciliation tests.
2. Trace one failing path from the caller to its provider or persistence boundary. Identify the first divergence, then change one input, fixture, or condition to test the cause. For API startup errors, check settings-table initialization during import before changing handler code.
3. Keep the real failing boundary in the test. Use synthetic truth and fake SMTP/IMAP for E1. A fake that replaces the whole deliverer cannot establish transport behavior. For concurrency, synchronize the relevant event directly. For crashes, inspect durable state and replay from that point.
4. Use the [offline verification recipe](../../../docs/agent-workflows/OFFLINE_VERIFICATION.md) for test isolation and fixture pointers. For a requested fix, rerun the original repro and the nearest affected contract test. Report the observed cause, evidence, and any remaining uncertainty.
