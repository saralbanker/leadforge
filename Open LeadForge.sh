#!/usr/bin/env bash
set -eu
# The desktop shortcut and the command in ~/.local/bin can be symlinks.
cd -- "$(dirname -- "$(realpath -- "${BASH_SOURCE[0]}")")"

python_bin="../.venv/bin/python"
if [[ ! -x "$python_bin" ]]; then python_bin=".venv/bin/python"; fi
if [[ ! -x "$python_bin" ]]; then
    printf 'LeadForge could not find its Python environment in %s or its parent.\n' "$PWD" >&2
    exit 1
fi

if [[ ! -f frontend/dist/index.html ]] || [[ -n "$(find frontend/src frontend/public frontend/index.html -newer frontend/dist/index.html -print -quit)" ]]; then
    (cd frontend && npm run build)
fi

export LEADFORGE_OWNER_DIR="${LEADFORGE_OWNER_DIR:-$HOME/.local/share/leadforge/spacemail}"
printf 'Opening LeadForge in your browser. Keep this terminal open. Press Ctrl+C to quit.\n'
exec "$python_bin" -m leadforge.owner_ui
