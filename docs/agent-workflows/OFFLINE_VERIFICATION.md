# Offline LeadForge verification

Start with the relevant test file or node ID. The default pytest `testpaths` covers `tests/` only. Add `whatsapp_auto/tests` explicitly when that subsystem is in scope. Some WhatsApp tests inspect the packaged database and HTML snapshot, so run them on a disposable copy. Use the `uv.lock` environment and Python 3.12 or 3.13. In the recovery workspace, the existing interpreter is one directory above the Git root at `../.venv/bin/python`.

## Test entry points

| Change | Start here |
| --- | --- |
| Discovery, provenance, or draft grounding | `tests/test_pipeline.py`, `tests/test_enrichment_no_fabrication.py`, `tests/test_discovery_to_draft.py` |
| Dispatch and transport | `tests/e1_testkit.py`, `tests/test_dispatch_safety.py`, `tests/test_r2_dispatch_hardening.py` |
| Reconciliation and publication | `tests/test_reconcile_readonly.py`, `tests/test_reconcile_evidence_contract.py`, `tests/test_truth_publication_recovery.py` |
| Lean mirror and ETL | `tests/test_lean_schema_and_etl.py`, `tests/test_r3_etl_discovery_isolation.py` |
| HTTP or operator UI | `tests/test_runtime_api_verification.py`, `tests/test_outreach_api.py`, `tests/test_scheduled_automation_safety.py`; for React run `npm run build` from `frontend/` with its lockfile dependencies installed |
| WhatsApp queue or reporting | `whatsapp_auto/tests/test_queue_manager.py`, `tests/test_whatsapp_reporting.py` |

## Linux scratch recipe

Run from the engine Git root. Set `leadforge_python` to an absolute path to the existing environment's Python. This command tests `HEAD` by default. It keeps the scratch directory for inspecting artifacts and prints its path.

```bash
set -euo pipefail
leadforge_python="$(pwd)/../.venv/bin/python"
scratch=$(mktemp -d /tmp/leadforge-verify.XXXXXX)
mkdir "$scratch/engine" "$scratch/home" "$scratch/tmp"
git archive HEAD | tar -x -C "$scratch/engine"
printf 'Scratch directory %s\n' "$scratch"

# For uncommitted tracked changes, apply the diff before the run.
# git diff --binary HEAD | git -C "$scratch/engine" apply --binary
# Copy any required untracked source or regression test by its specific path.

unshare -Urn bash -s -- "$scratch" "$leadforge_python" tests/test_dispatch_safety.py <<'OFFLINE'
set -euo pipefail
scratch=$1
python_bin=$2
shift 2
ip link set lo up
test "$(ip -o link show | cut -d: -f2 | xargs)" = lo
cd "$scratch/engine"
env -i PATH=/usr/bin:/bin HOME="$scratch/home" XDG_CACHE_HOME="$scratch/home" \
  TMPDIR="$scratch/tmp" PYTHONDONTWRITEBYTECODE=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
  LEADFORGE_STRICT_OFFLINE=1 LEADFORGE_SKIP_BOOTSTRAP=1 \
  LEADFORGE_DB_PATH="$scratch/collect.db" E1_TRUTH_DIR="$scratch/no-truth" \
  GIT_CONFIG_NOSYSTEM=1 bash -c '
    set -e
    python_bin=$1
    test_tmp=$2
    shift 2
    if ! "$python_bin" -c "from leadforge.database import initialize_database; initialize_database()" >"$TMPDIR/bootstrap.log" 2>&1; then
      cat "$TMPDIR/bootstrap.log"
      exit 1
    fi
    timeout 90 "$python_bin" -m pytest -q -p no:cacheprovider -p anyio.pytest_plugin --tb=short \
      --basetemp="$test_tmp" "$@"
  ' leadforge-test "$python_bin" "$scratch/pytest" "$@"
OFFLINE
```

Pre-initialization creates `settings` before tests import `leadforge.server`. The per-test DB fixture runs after collection. The network namespace blocks subprocess egress that Python monkeypatches cannot cover. Keep external providers fake even when the namespace is available. If isolation setup fails, use an equivalent isolated environment for subprocess or provider tests and record the coverage gap. An offline test result establishes the behavior it exercises. Live authorization requires its own evidence.
