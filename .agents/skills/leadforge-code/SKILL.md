---
name: leadforge-code
description: Implement a scoped LeadForge feature or refactor in the Python engine, FastAPI API, React dashboard, or WhatsApp queue. Use leadforge-debug when the requested work starts with a failure.
---

1. Find the public CLI, route, or UI action and its nearest test with `rg`. Use the [subsystem map](../../../docs/agent-workflows/LEADFORGE_ENGINEERING_AND_SKILLS.md#subsystem-map) when the entry point is unclear.
2. Make the change at the layer that owns the behavior. Reuse the existing search, normalization, repository, or rendering path. Check API status and payloads against their UI callers. For writes, check how existing data, retries, and partial failure behave.
3. Keep discovery provenance attached to contact data and personalization. Domain MX is evidence about the domain, distinct from mailbox validation. Keep draft approval distinct from E1 launch authority, and preserve quarantine on legacy delivery and scheduler paths.
4. Start with the closest behavioral test and widen along affected callers. Mock providers at their boundary. Add a focused regression when current tests miss the changed contract. Use the [offline verification recipe](../../../docs/agent-workflows/OFFLINE_VERIFICATION.md) for API setup, data writes, or outbound integrations. Run Ruff on touched Python files and use the frontend build for React changes when dependencies are available.
