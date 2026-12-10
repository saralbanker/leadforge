#!/usr/bin/env python3
"""Deterministic source extractor and chronological replayer for LeadForge V2 Phase A/B.

Reads baseline Claude and Codex session archives safely (rejecting unsafe paths,
path traversal, unexpected symlinks, and writing strictly inside the designated
staging directory outside tracked Git source).
"""

from __future__ import annotations

import argparse
import ast
import difflib
import hashlib
import json
import posixpath
import re
import subprocess
import tarfile
from collections import defaultdict
from pathlib import Path, PurePosixPath
from typing import Any

DEFAULT_CLAUDE_ARCHIVE = Path(
    "/mnt/data/leadforge_backups/snapshots/baseline_20261209/claude_logs_rj_email_auto.tar.gz"
)
DEFAULT_CODEX_ARCHIVE = Path(
    "/mnt/data/leadforge_backups/snapshots/baseline_20261209/codex_sessions_2026_10.tar.gz"
)
DEFAULT_GIT_REPO = Path("/mnt/data/projects/leadforge/leadforge")
DEFAULT_BASELINE_COMMIT = "0f449345ec0842e3b043ef408dde83aabf00277f"
DEFAULT_STAGING_DIR = Path("/mnt/data/leadforge_data/reconstructed_staging")

WORKTREE_PREFIXES = [
    ("/mnt/data/rj/email_auto/leadforge-cr/", "leadforge-cr"),
    ("/mnt/data/rj/email_auto/leadforge-uiux/", "leadforge-uiux"),
    ("/mnt/data/rj/email_auto/leadforge-wt/", "leadforge-wt"),
    ("/mnt/data/rj/email_auto/leadforge/", "leadforge"),
    ("/mnt/data/rj/email_auto/docs/", "docs"),
    ("/mnt/data/rj/email_auto/orvion_project_knowledge/", "orvion_project_knowledge"),
    ("/home/virus/leadforge_truth/", "leadforge_truth"),
]

SENSITIVE_KEY_PATTERNS = [
    re.compile(r"smtp\.password", re.IGNORECASE),
    re.compile(r"LEADFORGE_SMTP_PASSWORD\s*=\s*\S+", re.IGNORECASE),
]

CRITICAL_MTS_FILES = [
    "scripts/e1_lib.py",
    "scripts/e1_send.py",
    "scripts/e1_day.py",
    "scripts/e1_reconcile.py",
    "scripts/e1_build_list.py",
    "scripts/e1_seed_dnc.py",
    "scripts/e1_reply_classifier.py",
    "leadforge/outreach/deliverer.py",
    "tests/conftest.py",
    "tests/e1_testkit.py",
    "tests/test_e1_lib.py",
    "tests/test_e1_send.py",
    "tests/test_e1_day.py",
    "tests/test_e1_reconcile.py",
    "tests/test_e1_build_list.py",
    "tests/test_e1_reply_classifier.py",
    "tests/test_e1_reply_suppression.py",
    "tests/test_e1_end_to_end.py",
    "tests/test_outreach_deliverer.py",
]


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def validate_tar_member(member: tarfile.TarInfo) -> None:
    """Reject unsafe archive paths, unexpected symlinks/hardlinks, and special files."""
    name = member.name
    if name.startswith("/") or name.startswith("\\"):
        raise ValueError(f"Unsafe absolute archive path rejected: {name!r}")
    parts = PurePosixPath(name).parts
    if ".." in parts:
        raise ValueError(f"Unsafe parent-traversal archive path rejected: {name!r}")
    if member.issym() or member.islnk():
        raise ValueError(f"Unexpected link in archive rejected: {name!r} -> {member.linkname!r}")
    if not (member.isfile() or member.isdir()):
        raise ValueError(f"Unexpected non-regular archive entry rejected: {name!r}")


def normalize_target_path(raw_path: str, cwd: str | None = None) -> tuple[str, str] | None:
    """Map an archive-recorded file path to (worktree, safe_rel_path), or None if out of scope."""
    if not raw_path or "\x00" in raw_path:
        return None
    p = raw_path.strip()
    if not p.startswith("/"):
        if not cwd:
            return None
        p = posixpath.normpath(posixpath.join(cwd, p))
    else:
        p = posixpath.normpath(p)

    # Ignore tmp/claude-memory/unrelated paths
    if p.startswith("/tmp/") or "/.claude/" in p:
        return None

    for prefix, wt in WORKTREE_PREFIXES:
        if p.startswith(prefix):
            rel = p[len(prefix) :]
            if not rel or rel.startswith("/") or ".." in PurePosixPath(rel).parts:
                raise ValueError(f"Unsafe normalized relative path: {raw_path!r} -> {rel!r}")
            return wt, rel
    if p.startswith("/mnt/data/rj/email_auto/"):
        rel = p[len("/mnt/data/rj/email_auto/") :]
        if not rel or ".." in PurePosixPath(rel).parts:
            raise ValueError(f"Unsafe normalized relative path: {raw_path!r} -> {rel!r}")
        return "email_auto_root", rel
    return None


def safe_staging_path(root: Path, *parts: str) -> Path:
    """Resolve a path strictly inside `root`, rejecting traversal or symlinks."""
    resolved_root = root.resolve()
    target = resolved_root.joinpath(*parts)
    resolved_target = target.resolve(strict=False)
    if resolved_root not in resolved_target.parents and resolved_target != resolved_root:
        raise ValueError(f"Refusing write outside staging root: {target}")
    cur = resolved_root
    for part in Path(*parts).parts:
        cur = cur / part
        if cur.exists() and cur.is_symlink():
            raise ValueError(f"Unexpected symlink inside staging dir: {cur}")
    return target


def parse_codex_patch(patch_text: str) -> list[dict[str, Any]]:
    """Parse Codex `*** Begin Patch` ... `*** End Patch` blocks into file operations."""
    lines = patch_text.splitlines()
    ops: list[dict[str, Any]] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("*** Add File: "):
            path = line[len("*** Add File: ") :].strip()
            i += 1
            added_lines: list[str] = []
            while i < len(lines) and not lines[i].startswith("*** "):
                ln = lines[i]
                if ln.startswith("+"):
                    added_lines.append(ln[1:])
                elif ln == "\\ No newline at end of file":
                    pass
                else:
                    added_lines.append(ln)
                i += 1
            ops.append({"kind": "codex_add", "path": path, "content": "\n".join(added_lines) + "\n"})
            continue
        if line.startswith("*** Delete File: "):
            path = line[len("*** Delete File: ") :].strip()
            ops.append({"kind": "codex_delete", "path": path})
            i += 1
            continue
        if line.startswith("*** Update File: "):
            path = line[len("*** Update File: ") :].strip()
            i += 1
            move_to: str | None = None
            if i < len(lines) and lines[i].startswith("*** Move to: "):
                move_to = lines[i][len("*** Move to: ") :].strip()
                i += 1
            hunks: list[dict[str, Any]] = []
            cur_hunk: dict[str, Any] | None = None
            while i < len(lines) and not lines[i].startswith("*** "):
                ln = lines[i]
                if ln.startswith("@@"):
                    cur_hunk = {"header": ln, "lines": []}
                    hunks.append(cur_hunk)
                elif ln == "\\ No newline at end of file":
                    if cur_hunk is not None:
                        cur_hunk["no_eof_newline"] = True
                elif cur_hunk is not None and (ln.startswith(" ") or ln.startswith("-") or ln.startswith("+") or ln == ""):
                    # Empty line in patch context treated as blank context line
                    if ln == "":
                        cur_hunk["lines"].append((" ", ""))
                    else:
                        cur_hunk["lines"].append((ln[0], ln[1:]))
                i += 1
            ops.append({"kind": "codex_update", "path": path, "move_to": move_to, "hunks": hunks})
            continue
        i += 1
    return ops


def apply_codex_hunks(content: str, hunks: list[dict[str, Any]]) -> tuple[bool, str, str]:
    """Deterministically apply Codex @@ hunks to `content` without fuzzy guessing."""
    had_trailing_nl = content.endswith("\n")
    buf_lines = content.splitlines()
    search_start = 0

    for h_idx, hunk in enumerate(hunks):
        old_seq: list[str] = []
        new_seq: list[str] = []
        for tag, text in hunk["lines"]:
            if tag in (" ", "-"):
                old_seq.append(text)
            if tag in (" ", "+"):
                new_seq.append(text)

        if not old_seq:
            # Pure insertion at search_start (rare, e.g., empty file)
            buf_lines = buf_lines[:search_start] + new_seq + buf_lines[search_start:]
            search_start += len(new_seq)
            continue

        matches: list[int] = []
        n = len(old_seq)
        # First search from search_start forward, then anywhere if needed
        for pos in range(search_start, len(buf_lines) - n + 1):
            if buf_lines[pos : pos + n] == old_seq:
                matches.append(pos)
                break
        if not matches:
            for pos in range(0, len(buf_lines) - n + 1):
                if buf_lines[pos : pos + n] == old_seq:
                    matches.append(pos)
                    break

        if not matches:
            # Fallback: try matching trailing whitespace-stripped lines if exact failed?
            # No — keep strict exact matching so conflicts are honestly reported!
            return False, content, f"hunk_{h_idx}_old_lines_not_found"

        pos = matches[0]
        buf_lines = buf_lines[:pos] + new_seq + buf_lines[pos + n :]
        search_start = pos + len(new_seq)

    out = "\n".join(buf_lines)
    if buf_lines and (had_trailing_nl or not hunks[-1].get("no_eof_newline", False)):
        out += "\n"
    elif not buf_lines:
        out = ""
    return True, out, "ok"


def extract_claude_events(archive_path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract Write, Edit, and full-file Read operations from Claude JSONL archive."""
    ops: list[dict[str, Any]] = []
    snapshots: list[dict[str, Any]] = []
    error_by_tool_id: dict[str, bool] = {}
    raw_tool_uses: list[dict[str, Any]] = []

    with tarfile.open(archive_path, "r:gz") as tf:
        members = sorted(tf.getmembers(), key=lambda m: m.name)
        for m in members:
            validate_tar_member(m)
            if not m.isfile() or not m.name.endswith(".jsonl"):
                continue
            session_id = PurePosixPath(m.name).stem
            f = tf.extractfile(m)
            assert f is not None
            for line_idx, raw_line in enumerate(f, start=1):
                try:
                    obj = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                ts = obj.get("timestamp") or ""
                cwd = obj.get("cwd") or ""
                otype = obj.get("type")
                if otype == "user":
                    msg = obj.get("message", {})
                    content = msg.get("content", [])
                    if isinstance(content, list):
                        for c in content:
                            if isinstance(c, dict) and c.get("type") == "tool_result":
                                tid = c.get("tool_use_id")
                                if tid:
                                    error_by_tool_id[tid] = bool(c.get("is_error"))
                    tr = obj.get("toolUseResult")
                    if isinstance(tr, dict) and isinstance(tr.get("file"), dict):
                        finfo = tr["file"]
                        fp = finfo.get("filePath", "")
                        norm = normalize_target_path(fp, cwd=cwd)
                        if norm is not None:
                            wt, rel = norm
                            txt = finfo.get("content", "")
                            snapshots.append(
                                {
                                    "source": "claude_read",
                                    "archive_member": m.name,
                                    "session_id": session_id,
                                    "line_idx": line_idx,
                                    "timestamp_utc": ts,
                                    "worktree": wt,
                                    "rel_path": rel,
                                    "raw_path": fp,
                                    "start_line": finfo.get("startLine"),
                                    "num_lines": finfo.get("numLines"),
                                    "total_lines": finfo.get("totalLines"),
                                    "is_complete_file": (
                                        finfo.get("startLine") == 1
                                        and finfo.get("numLines") == finfo.get("totalLines")
                                    ),
                                    "content": txt,
                                    "sha256": sha256_text(txt),
                                }
                            )
                elif otype == "assistant":
                    msg = obj.get("message", {})
                    for sub_idx, c in enumerate(msg.get("content", [])):
                        if not isinstance(c, dict) or c.get("type") != "tool_use":
                            continue
                        name = c.get("name")
                        if name not in ("Write", "Edit"):
                            continue
                        inp = c.get("input", {})
                        fp = inp.get("file_path", "")
                        norm = normalize_target_path(fp, cwd=cwd)
                        if norm is None:
                            continue
                        wt, rel = norm
                        raw_tool_uses.append(
                            {
                                "tool_use_id": c.get("id", ""),
                                "source": "claude",
                                "op_kind": "write" if name == "Write" else "edit",
                                "archive_member": m.name,
                                "session_id": session_id,
                                "line_idx": line_idx,
                                "sub_idx": sub_idx,
                                "timestamp_utc": ts,
                                "cwd": cwd,
                                "worktree": wt,
                                "rel_path": rel,
                                "raw_path": fp,
                                "input": inp,
                            }
                        )

    for item in raw_tool_uses:
        tid = item["tool_use_id"]
        item["original_errored"] = error_by_tool_id.get(tid, False)
        ops.append(item)
    return ops, snapshots


def extract_codex_events(archive_path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract Codex `*** Begin Patch` operations and file read outputs from `.jsonl.zst` sessions."""
    ops: list[dict[str, Any]] = []
    codex_reads: list[dict[str, Any]] = []

    with tarfile.open(archive_path, "r:gz") as tf:
        members = sorted(tf.getmembers(), key=lambda m: m.name)
        for m in members:
            validate_tar_member(m)
            if not m.isfile() or not m.name.endswith(".jsonl.zst"):
                continue
            f = tf.extractfile(m)
            assert f is not None
            decompressed = subprocess.check_output(["zstd", "-dc"], input=f.read())
            lines = decompressed.splitlines()
            if not lines:
                continue
            session_cwd = ""
            session_id = PurePosixPath(m.name).name
            try:
                first_obj = json.loads(lines[0])
                if first_obj.get("type") == "session_meta":
                    session_cwd = first_obj.get("payload", {}).get("cwd", "")
                    session_id = first_obj.get("payload", {}).get("id", session_id)
            except Exception:
                pass

            # Only parse sessions rooted in or touching email_auto/leadforge
            if "email_auto" not in session_cwd and b"email_auto" not in decompressed:
                continue

            call_outputs: dict[str, str] = {}
            raw_calls: list[dict[str, Any]] = []
            read_calls: list[dict[str, Any]] = []
            cur_cwd = session_cwd

            for line_idx, raw_line in enumerate(lines, start=1):
                try:
                    obj = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                ts = obj.get("timestamp") or ""
                otype = obj.get("type")
                payload = obj.get("payload")
                if not isinstance(payload, dict):
                    continue
                if otype == "turn_context" and payload.get("cwd"):
                    cur_cwd = payload["cwd"]
                elif otype == "response_item":
                    ptype = payload.get("type")
                    if ptype == "custom_tool_call_output":
                        cid = payload.get("call_id", "")
                        if cid:
                            call_outputs[cid] = str(payload.get("output", ""))
                    elif ptype == "custom_tool_call" and payload.get("name") == "exec":
                        inp = payload.get("input", "")
                        if "*** Begin Patch" not in inp:
                            if any(
                                k in inp
                                for k in (
                                    "e1_lib.py",
                                    "e1_send.py",
                                    "e1_reconcile.py",
                                    "e1_build_list.py",
                                    "e1_day.py",
                                    "e1_reply_classifier.py",
                                    "e1_seed_dnc.py",
                                    "deliverer.py",
                                    "test_e1_",
                                    "test_outreach_deliverer.py",
                                )
                            ) and any(r in inp for r in ("sed -n", "nl -ba", "cat ", "head ")):
                                read_calls.append(
                                    {
                                        "call_id": payload.get("call_id", ""),
                                        "timestamp_utc": ts,
                                        "archive_member": m.name,
                                        "session_id": session_id,
                                        "line_idx": line_idx,
                                        "cwd": cur_cwd,
                                        "command_preview": inp[:400],
                                    }
                                )
                            continue
                        prefix = "const patch = "
                        idx = inp.find(prefix)
                        if idx == -1:
                            continue
                        try:
                            patch_text, _ = json.JSONDecoder().raw_decode(inp[idx + len(prefix) :])
                        except json.JSONDecodeError:
                            continue
                        parsed_ops = parse_codex_patch(patch_text)
                        for sub_idx, pop in enumerate(parsed_ops):
                            raw_path = pop["path"]
                            norm = normalize_target_path(raw_path, cwd=cur_cwd)
                            if norm is None:
                                continue
                            wt, rel = norm
                            move_norm = (
                                normalize_target_path(pop["move_to"], cwd=cur_cwd)
                                if pop.get("move_to")
                                else None
                            )
                            raw_calls.append(
                                {
                                    "call_id": payload.get("call_id", ""),
                                    "source": "codex",
                                    "op_kind": pop["kind"],
                                    "archive_member": m.name,
                                    "session_id": session_id,
                                    "line_idx": line_idx,
                                    "sub_idx": sub_idx,
                                    "timestamp_utc": ts,
                                    "cwd": cur_cwd,
                                    "worktree": wt,
                                    "rel_path": rel,
                                    "raw_path": raw_path,
                                    "move_to_worktree": move_norm[0] if move_norm else None,
                                    "move_to_rel_path": move_norm[1] if move_norm else None,
                                    "patch_op": pop,
                                }
                            )

            for item in raw_calls:
                out_str = call_outputs.get(item["call_id"], "")
                errored = (
                    "Script failed" in out_str
                    or "apply_patch verification failed" in out_str
                    or "Script error:" in out_str
                )
                item["original_errored"] = errored
                ops.append(item)
            for rc in read_calls:
                out_str = call_outputs.get(rc["call_id"], "")
                if out_str:
                    rc["output"] = out_str
                    codex_reads.append(rc)
    return ops, codex_reads


def load_git_baseline(git_repo: Path, commit: str) -> dict[str, str]:
    """Load file contents at `commit` via git ls-tree / git cat-file."""
    out = subprocess.check_output(
        ["git", "-C", str(git_repo), "ls-tree", "-r", "-z", commit],
        text=False,
    )
    files: dict[str, str] = {}
    for entry in out.split(b"\x00"):
        if not entry:
            continue
        meta, path_b = entry.split(b"\t", 1)
        rel_path = path_b.decode("utf-8", errors="replace")
        # Only decode text files we might patch or compare
        obj_hash = meta.split()[2].decode("ascii")
        blob = subprocess.check_output(["git", "-C", str(git_repo), "cat-file", "blob", obj_hash])
        try:
            files[rel_path] = blob.decode("utf-8")
        except UnicodeDecodeError:
            # Binary file — store sha256 marker only if needed
            pass
    return files


def check_python_syntax(rel_path: str, content: str) -> tuple[bool | None, str | None]:
    if not rel_path.endswith(".py"):
        return None, None
    try:
        ast.parse(content)
        return True, None
    except SyntaxError as exc:
        return False, f"SyntaxError: line {exc.lineno}: {exc.msg}"


def main() -> int:
    parser = argparse.ArgumentParser(description="Deterministic LeadForge source extractor & replayer")
    parser.add_argument("--claude-archive", type=Path, default=DEFAULT_CLAUDE_ARCHIVE)
    parser.add_argument("--codex-archive", type=Path, default=DEFAULT_CODEX_ARCHIVE)
    parser.add_argument("--git-repo", type=Path, default=DEFAULT_GIT_REPO)
    parser.add_argument("--baseline-commit", default=DEFAULT_BASELINE_COMMIT)
    parser.add_argument("--staging-dir", type=Path, default=DEFAULT_STAGING_DIR)
    args = parser.parse_args()

    staging_dir: Path = args.staging_dir
    staging_dir.mkdir(parents=True, exist_ok=True)

    claude_ops, claude_snapshots = extract_claude_events(args.claude_archive)
    codex_ops, codex_reads = extract_codex_events(args.codex_archive)
    git_baseline = load_git_baseline(args.git_repo, args.baseline_commit)

    # Interleave complete-file Read snapshots into chronological timeline as verified checkpoints
    snapshot_ops: list[dict[str, Any]] = []
    for snap in claude_snapshots:
        if snap["is_complete_file"]:
            snapshot_ops.append(
                {
                    "source": "claude_read_snapshot",
                    "op_kind": "read_checkpoint",
                    "archive_member": snap["archive_member"],
                    "session_id": snap["session_id"],
                    "line_idx": snap["line_idx"],
                    "sub_idx": 0,
                    "timestamp_utc": snap["timestamp_utc"],
                    "cwd": "",
                    "worktree": snap["worktree"],
                    "rel_path": snap["rel_path"],
                    "raw_path": snap["raw_path"],
                    "original_errored": False,
                    "content": snap["content"],
                }
            )

    all_ops = claude_ops + codex_ops + snapshot_ops
    all_ops.sort(
        key=lambda o: (
            o["timestamp_utc"],
            o["source"],
            o["archive_member"],
            o["line_idx"],
            o["sub_idx"],
        )
    )

    for idx, op in enumerate(all_ops, start=1):
        op["op_id"] = f"OP-{idx:05d}"

    # Write searchable extraction index (JSONL + summary)
    index_jsonl_path = safe_staging_path(staging_dir, "extraction_index.jsonl")
    index_records: list[dict[str, Any]] = []
    for op in all_ops:
        rec = {
            "op_id": op["op_id"],
            "timestamp_utc": op["timestamp_utc"],
            "source": op["source"],
            "op_kind": op["op_kind"],
            "session_id": op["session_id"],
            "archive_member": op["archive_member"],
            "line_idx": op["line_idx"],
            "worktree": op["worktree"],
            "rel_path": op["rel_path"],
            "raw_path": op["raw_path"],
            "original_errored": op["original_errored"],
        }
        if op["op_kind"] == "write":
            rec["payload_sha256"] = sha256_text(op["input"].get("content", ""))
        elif op["op_kind"] == "codex_add":
            rec["payload_sha256"] = sha256_text(op["patch_op"].get("content", ""))
        elif op["op_kind"] == "read_checkpoint":
            rec["payload_sha256"] = sha256_text(op.get("content", ""))
        elif op.get("move_to_rel_path"):
            rec["move_to_worktree"] = op["move_to_worktree"]
            rec["move_to_rel_path"] = op["move_to_rel_path"]
        index_records.append(rec)

    index_jsonl_path.write_text(
        "\n".join(json.dumps(r, sort_keys=True) for r in index_records) + ("\n" if index_records else ""),
        encoding="utf-8",
    )

    # Save observed complete-file Read snapshots outside repo
    snap_index: list[dict[str, Any]] = []
    claude_snapshots.sort(
        key=lambda s: (s["timestamp_utc"], s["archive_member"], s["line_idx"], s["worktree"], s["rel_path"])
    )
    for s_idx, snap in enumerate(claude_snapshots, start=1):
        snap_id = f"SNAP-{s_idx:05d}"
        snap_entry = {k: v for k, v in snap.items() if k != "content"}
        snap_entry["snap_id"] = snap_id
        if snap["is_complete_file"]:
            out_snap = safe_staging_path(
                staging_dir, "snapshots_observed", snap["worktree"], f"{snap['rel_path']}__{snap_id}.txt"
            )
            out_snap.parent.mkdir(parents=True, exist_ok=True)
            out_snap.write_text(snap["content"], encoding="utf-8")
            snap_entry["staged_path"] = str(out_snap)
        snap_index.append(snap_entry)

    snap_index_path = safe_staging_path(staging_dir, "observed_snapshots_index.json")
    snap_index_path.write_text(json.dumps(snap_index, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    # Save Codex read slices for manual/cross-check provenance
    codex_reads.sort(key=lambda r: (r["timestamp_utc"], r["archive_member"], r["line_idx"]))
    codex_reads_dir = safe_staging_path(staging_dir, "codex_read_slices")
    codex_reads_dir.mkdir(parents=True, exist_ok=True)
    codex_reads_meta = []
    for idx, rc in enumerate(codex_reads, start=1):
        rid = f"CREAD-{idx:04d}"
        out_f = safe_staging_path(staging_dir, "codex_read_slices", f"{rid}.txt")
        out_f.write_text(
            f"# {rid} {rc['timestamp_utc']} cwd={rc['cwd']} session={rc['session_id']}\n"
            f"# cmd: {rc['command_preview']}\n\n{rc['output']}\n",
            encoding="utf-8",
        )
        codex_reads_meta.append({k: v for k, v in rc.items() if k != "output"} | {"read_id": rid, "staged_path": str(out_f)})
    safe_staging_path(staging_dir, "codex_read_slices", "index.json").write_text(
        json.dumps(codex_reads_meta, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    # Deterministic chronological replay per (worktree, rel_path)
    buffers: dict[tuple[str, str], str] = {}
    deleted_files: set[tuple[str, str]] = set()
    file_history: dict[tuple[str, str], dict[str, Any]] = defaultdict(
        lambda: {
            "baseline_source": None,
            "operations_applied": [],
            "operations_skipped_errored": [],
            "conflicts": [],
            "renames": [],
        }
    )

    def ensure_buffer(wt: str, rel: str) -> tuple[bool, str]:
        key = (wt, rel)
        if key in buffers:
            return True, buffers[key]
        # Seed from git 0f44934 if present
        if wt in ("leadforge", "leadforge-cr", "leadforge-uiux", "leadforge-wt") and rel in git_baseline:
            buffers[key] = git_baseline[rel]
            file_history[key]["baseline_source"] = f"git:{args.baseline_commit[:7]}"
            return True, buffers[key]
        return False, ""

    for op in all_ops:
        wt = op["worktree"]
        rel = op["rel_path"]
        key = (wt, rel)
        hist = file_history[key]

        if op["original_errored"]:
            hist["operations_skipped_errored"].append(
                {
                    "op_id": op["op_id"],
                    "timestamp_utc": op["timestamp_utc"],
                    "op_kind": op["op_kind"],
                    "session_id": op["session_id"],
                }
            )
            continue

        kind = op["op_kind"]
        if kind == "read_checkpoint":
            content = op["content"]
            prev = buffers.get(key)
            if prev != content:
                buffers[key] = content
                deleted_files.discard(key)
                if hist["baseline_source"] is None:
                    hist["baseline_source"] = f"log_read_checkpoint:{op['op_id']}"
                else:
                    hist["baseline_source"] = f"reanchored_read_checkpoint:{op['op_id']}"
                hist["operations_applied"].append(
                    {
                        "op_id": op["op_id"],
                        "timestamp_utc": op["timestamp_utc"],
                        "op_kind": "read_checkpoint",
                        "session_id": op["session_id"],
                        "sha256_after": sha256_text(content),
                    }
                )
        elif kind == "write":
            content = op["input"].get("content", "")
            buffers[key] = content
            deleted_files.discard(key)
            if hist["baseline_source"] is None:
                hist["baseline_source"] = f"log_write:{op['op_id']}"
            hist["operations_applied"].append(
                {
                    "op_id": op["op_id"],
                    "timestamp_utc": op["timestamp_utc"],
                    "op_kind": "write",
                    "session_id": op["session_id"],
                    "sha256_after": sha256_text(content),
                }
            )
        elif kind == "edit":
            exists, cur = ensure_buffer(wt, rel)
            if not exists:
                # Check if we have an earlier complete Read snapshot before this edit
                prior_snaps = [
                    s
                    for s in claude_snapshots
                    if s["worktree"] == wt
                    and s["rel_path"] == rel
                    and s["is_complete_file"]
                    and s["timestamp_utc"] <= op["timestamp_utc"]
                ]
                if prior_snaps:
                    cur = prior_snaps[-1]["content"]
                    buffers[key] = cur
                    hist["baseline_source"] = f"log_read_snapshot:{prior_snaps[-1]['timestamp_utc']}"
                    exists = True
            if not exists:
                hist["baseline_source"] = "missing_base"
                hist["conflicts"].append(
                    {
                        "op_id": op["op_id"],
                        "timestamp_utc": op["timestamp_utc"],
                        "op_kind": "edit",
                        "reason": "missing_base_file_before_edit",
                        "session_id": op["session_id"],
                    }
                )
                continue
            inp = op["input"]
            old_str = inp.get("old_string", "")
            new_str = inp.get("new_string", "")
            replace_all = bool(inp.get("replace_all", False))
            count = cur.count(old_str)
            if count == 0:
                hist["conflicts"].append(
                    {
                        "op_id": op["op_id"],
                        "timestamp_utc": op["timestamp_utc"],
                        "op_kind": "edit",
                        "reason": "old_string_not_found",
                        "session_id": op["session_id"],
                        "old_string_preview": old_str[:160],
                    }
                )
                continue
            if count > 1 and not replace_all:
                hist["conflicts"].append(
                    {
                        "op_id": op["op_id"],
                        "timestamp_utc": op["timestamp_utc"],
                        "op_kind": "edit",
                        "reason": f"old_string_ambiguous_count_{count}",
                        "session_id": op["session_id"],
                    }
                )
                continue
            updated = cur.replace(old_str, new_str) if replace_all else cur.replace(old_str, new_str, 1)
            buffers[key] = updated
            hist["operations_applied"].append(
                {
                    "op_id": op["op_id"],
                    "timestamp_utc": op["timestamp_utc"],
                    "op_kind": "edit",
                    "session_id": op["session_id"],
                    "sha256_after": sha256_text(updated),
                }
            )
        elif kind == "codex_add":
            content = op["patch_op"]["content"]
            buffers[key] = content
            deleted_files.discard(key)
            if hist["baseline_source"] is None:
                hist["baseline_source"] = f"log_codex_add:{op['op_id']}"
            hist["operations_applied"].append(
                {
                    "op_id": op["op_id"],
                    "timestamp_utc": op["timestamp_utc"],
                    "op_kind": "codex_add",
                    "session_id": op["session_id"],
                    "sha256_after": sha256_text(content),
                }
            )
        elif kind == "codex_delete":
            deleted_files.add(key)
            buffers.pop(key, None)
            hist["operations_applied"].append(
                {
                    "op_id": op["op_id"],
                    "timestamp_utc": op["timestamp_utc"],
                    "op_kind": "codex_delete",
                    "session_id": op["session_id"],
                }
            )
        elif kind == "codex_update":
            exists, cur = ensure_buffer(wt, rel)
            if not exists:
                prior_snaps = [
                    s
                    for s in claude_snapshots
                    if s["worktree"] == wt
                    and s["rel_path"] == rel
                    and s["is_complete_file"]
                    and s["timestamp_utc"] <= op["timestamp_utc"]
                ]
                if prior_snaps:
                    cur = prior_snaps[-1]["content"]
                    buffers[key] = cur
                    hist["baseline_source"] = f"log_read_snapshot:{prior_snaps[-1]['timestamp_utc']}"
                    exists = True
            if not exists:
                hist["baseline_source"] = "missing_base"
                hist["conflicts"].append(
                    {
                        "op_id": op["op_id"],
                        "timestamp_utc": op["timestamp_utc"],
                        "op_kind": "codex_update",
                        "reason": "missing_base_file_before_patch",
                        "session_id": op["session_id"],
                    }
                )
                continue
            ok, updated, reason = apply_codex_hunks(cur, op["patch_op"]["hunks"])
            if not ok:
                hist["conflicts"].append(
                    {
                        "op_id": op["op_id"],
                        "timestamp_utc": op["timestamp_utc"],
                        "op_kind": "codex_update",
                        "reason": reason,
                        "session_id": op["session_id"],
                    }
                )
                continue
            buffers[key] = updated
            hist["operations_applied"].append(
                {
                    "op_id": op["op_id"],
                    "timestamp_utc": op["timestamp_utc"],
                    "op_kind": "codex_update",
                    "session_id": op["session_id"],
                    "sha256_after": sha256_text(updated),
                }
            )
            if op.get("move_to_rel_path"):
                dst_key = (op["move_to_worktree"], op["move_to_rel_path"])
                buffers[dst_key] = buffers.pop(key)
                deleted_files.add(key)
                hist["renames"].append({"op_id": op["op_id"], "to": f"{dst_key[0]}/{dst_key[1]}"})
                file_history[dst_key]["baseline_source"] = f"renamed_from:{wt}/{rel}"

    # Write reconstructed files to worktrees/<wt>/<rel> and diffs vs git 0f44934
    manifest_files: list[dict[str, Any]] = []
    duplicate_hashes: dict[str, list[str]] = defaultdict(list)

    all_keys = sorted(set(buffers.keys()) | set(file_history.keys()))
    for wt, rel in all_keys:
        key = (wt, rel)
        hist = file_history[key]
        content = buffers.get(key)
        staged_file_path: str | None = None
        reconstructed_sha: str | None = None
        syntax_ok: bool | None = None
        syntax_err: str | None = None
        diff_path_str: str | None = None
        git_sha: str | None = sha256_text(git_baseline[rel]) if rel in git_baseline else None

        if content is not None:
            out_path = safe_staging_path(staging_dir, "worktrees", wt, rel)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(content, encoding="utf-8")
            staged_file_path = str(out_path)
            reconstructed_sha = sha256_text(content)
            duplicate_hashes[reconstructed_sha].append(f"{wt}/{rel}")
            syntax_ok, syntax_err = check_python_syntax(rel, content)

            if rel in git_baseline and git_baseline[rel] != content:
                diff_lines = list(
                    difflib.unified_diff(
                        git_baseline[rel].splitlines(keepends=True),
                        content.splitlines(keepends=True),
                        fromfile=f"a/{rel} ({args.baseline_commit[:7]})",
                        tofile=f"b/{rel} ({wt}/reconstructed)",
                    )
                )
                dp = safe_staging_path(staging_dir, "diffs_vs_baseline", wt, f"{rel}.patch")
                dp.parent.mkdir(parents=True, exist_ok=True)
                dp.write_text("".join(diff_lines), encoding="utf-8")
                diff_path_str = str(dp)

        # Completeness classification
        conflicts = hist["conflicts"]
        applied = hist["operations_applied"]
        base_src = hist["baseline_source"]
        if key in deleted_files and content is None:
            recon_status = "DELETED"
            phase_b_class = "COMPLETE"
            confidence = "HIGH"
        elif content is None:
            recon_status = "MISSING"
            phase_b_class = "MISSING"
            confidence = "LOW"
        elif base_src == "missing_base" or (base_src is None and not applied):
            recon_status = "PARTIAL_EDIT_ONLY"
            phase_b_class = "PARTIAL"
            confidence = "LOW"
        elif conflicts:
            recon_status = "CONFLICT_MANUAL_REVIEW"
            phase_b_class = "CONFLICTED"
            confidence = "MEDIUM"
        elif any(op["op_kind"] in ("edit", "codex_update") for op in applied):
            recon_status = "COMPLETE_WITH_PATCHES"
            phase_b_class = "COMPLETE"
            confidence = "HIGH"
        else:
            recon_status = "COMPLETE_EXACT"
            phase_b_class = "COMPLETE"
            confidence = "HIGH"

        if syntax_ok is False:
            recon_status = "CONFLICT_MANUAL_REVIEW"
            phase_b_class = "CONFLICTED"
            confidence = "LOW"

        # Secret marker scan (do not copy secrets into report, just flag)
        secret_flag = any(pat.search(content) for pat in SENSITIVE_KEY_PATTERNS) if content else False

        manifest_files.append(
            {
                "worktree": wt,
                "rel_path": rel,
                "staged_path": staged_file_path,
                "baseline_source": base_src,
                "reconstructed_sha256": reconstructed_sha,
                "git_baseline_sha256": git_sha,
                "matches_git_baseline": (reconstructed_sha == git_sha) if (reconstructed_sha and git_sha) else None,
                "diff_vs_baseline_path": diff_path_str,
                "operations_applied_count": len(applied),
                "operations_applied": applied,
                "operations_skipped_errored_count": len(hist["operations_skipped_errored"]),
                "conflicts": conflicts,
                "renames": hist["renames"],
                "python_syntax_ok": syntax_ok,
                "python_syntax_error": syntax_err,
                "recon_status": recon_status,
                "phase_b_classification": phase_b_class,
                "confidence": confidence,
                "sensitive_marker_detected": secret_flag,
            }
        )

    duplicates = {h: paths for h, paths in duplicate_hashes.items() if len(paths) > 1}
    manifest = {
        "schema_version": "1.0",
        "claude_archive": str(args.claude_archive),
        "codex_archive": str(args.codex_archive),
        "git_baseline_commit": args.baseline_commit,
        "total_extracted_operations": len(all_ops),
        "total_observed_snapshots": len(snap_index),
        "total_reconstructed_files": len(manifest_files),
        "duplicate_content_groups": duplicates,
        "files": manifest_files,
    }
    manifest_path = safe_staging_path(staging_dir, "reconstruction_manifest.json")
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    # Also produce critical MTS summary
    critical_summary = {}
    by_wt_rel = {(f["worktree"], f["rel_path"]): f for f in manifest_files}
    for rel in CRITICAL_MTS_FILES:
        matches = {wt: by_wt_rel[(wt, rel)] for wt, r in by_wt_rel if r == rel}
        if not matches and rel in git_baseline:
            critical_summary[rel] = {"status": "GIT_BASELINE_ONLY", "phase_b_classification": "COMPLETE"}
        elif not matches:
            critical_summary[rel] = {"status": "MISSING", "phase_b_classification": "MISSING"}
        else:
            critical_summary[rel] = {
                wt: {
                    "recon_status": info["recon_status"],
                    "phase_b_classification": info["phase_b_classification"],
                    "reconstructed_sha256": info["reconstructed_sha256"],
                    "applied": info["operations_applied_count"],
                    "conflicts": len(info["conflicts"]),
                    "python_syntax_ok": info["python_syntax_ok"],
                }
                for wt, info in sorted(matches.items())
            }
    crit_path = safe_staging_path(staging_dir, "critical_mts_summary.json")
    crit_path.write_text(json.dumps(critical_summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    print(
        json.dumps(
            {
                "total_ops": len(all_ops),
                "total_snapshots": len(snap_index),
                "total_files": len(manifest_files),
                "manifest_sha256": sha256_bytes(manifest_path.read_bytes()),
                "index_sha256": sha256_bytes(index_jsonl_path.read_bytes()),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
