# Architectural remediation execution plan

Status: in progress. The independent V1–V3 verification supersedes earlier PASS reports; STOP and the launch invalidation remain in force. Development uses temporary truth repositories and synthetic adapters only.

1. **Operational truth and reconciliation.** Implement recoverable publication under the shared lock, verify generations and stale scans, and explicitly classify reservations and attempts. Complete evidence correlation and make inspect, review, and apply separate operations bound to the reviewed snapshot. Implement UID mailbox coverage and bounded cancellation. Verify crash boundaries, idempotence, and read-only inspection before completing the phase.
2. **Dispatch and STOP.** Replace supported alternate transmission paths with one truth-bound primitive. Bind durable one-use reservations and exact message/envelope bytes; enforce authorization through the SMTP DATA boundary and document lock ordering, STOP linearization, ambiguity, pacing and limits. Verify races and crash boundaries with fake SMTP only.
3. **ETL and offline readiness.** Validate and pin all inputs before atomic database replacement. Resolve remaining engineering and test-infrastructure findings, exercise discovery-to-draft and business-quality criteria, and prepare the offline TASK-13 procedure and founder dossier.

After all three phases, run the requested full isolated verification and correction loop, update D01–D19 and gate matrices, create verified phase and recovery checkpoints, and produce the combined report. No phase or gate is complete solely because a targeted test passes.
