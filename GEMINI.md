# Workspace Rules for LeadForge & Automation Workspaces

## Documentation & Planning Output Policy (CLI Mode)

- Whenever writing an audit, plan, architecture review, technical specification, or any analytical/planning output that exceeds **3,000 characters**, DO NOT dump the full verbose content directly into the chat/terminal response.
- **Always write the full content into a Markdown (`.md`) file** inside an appropriately named folder under `docs/` (e.g., `docs/<task_topic>/<DOCUMENT_NAME>.md`).
- In the conversation output, provide:
  1. A clickable GitHub-style file link to the generated Markdown file.
  2. A concise, executive-level summary highlighting key findings, blockers, and next actions.
- This rule applies specifically when operating in CLI mode.

## graphify

This project has a knowledge graph at `graphify-out/` with god nodes, community structure, and cross-file relationships.

Rules:
- When `graphify-out/graph.json` exists, check `graphify-out/GRAPH_REPORT.md` for broad orientation or run `graphify query "<question>"` before doing broad file searches/greps or raw source-file reads, and include this rule in every subagent prompt that explores code.
- For precise structural lookups, prefer terse `file:line` commands: `graphify def NAME`, `graphify callers NAME` / `graphify callees NAME` (`--depth 3` for transitive callers), `graphify chain FROM TO`, `graphify importers FILE`, `graphify tests NAME`, or `graphify outline FILE` (`callers` already cross-checks with `rg`).
- Use `graphify path "<A>" "<B>"` for relationships, `graphify explain "<concept>"` for focused concepts, and `graphify section "<heading>"` for Markdown headings.
- If `graphify-out/wiki/index.md` exists, use it for broad navigation instead of raw source browsing.
- After modifying code files in a session, run `graphify update .` to keep the graph current (AST-only, no API cost).
