#!/bin/sh
set -eu

repo_root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)
python_path=${AGENT_DEV_BOOTSTRAP_PYTHON:-python3}
if ! command -v "$python_path" >/dev/null 2>&1; then
  printf '%s\n' "Python executable was not found: $python_path" >&2
  exit 69
fi
if ! "$python_path" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)'; then
  printf '%s\n' 'Python 3.12 or newer is required.' >&2
  exit 69
fi
exec env PYTHONPATH="$repo_root/src${PYTHONPATH:+:$PYTHONPATH}" \
  "$python_path" -m agent_dev_platform.deployment install --repo-root "$repo_root"
