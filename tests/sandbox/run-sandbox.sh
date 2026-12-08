#!/usr/bin/env bash
# One-command sandbox run: setup, all sandbox tests, teardown (always).
# Usage (disposable host, as root):
#   INCUS_VM_BACKUP_SANDBOX_CONFIRM=I-understand-this-host-is-disposable tests/sandbox/run-sandbox.sh [PYTHON]
set -u
set -o pipefail

here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd) || exit 2
python=${1:-python3}
state=$("$here/setup.sh") || exit 1

teardown() { "$here/teardown.sh" "$state"; }
trap teardown EXIT

# Run from the sandbox folder: the incus client may create files (oidctokens/) in its working directory.
work=$(dirname -- "$state")
cd -- "$work" || exit 2
INCUS_VM_BACKUP_SANDBOX=1 INCUS_VM_BACKUP_SANDBOX_STATE="$state" \
    "$python" -B "$here/test_sandbox.py" -v
