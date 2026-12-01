#!/usr/bin/env bash
# Reuse a std-only fixture whose existing tests pass before the agent changes it.
set -euo pipefail
root="$(cd "$(dirname "$0")/../../.." && pwd)"
(cd "$root/evals/outcome/design-error-source-chain/files" && tar -cf - --exclude=./target .) | tar -xf -
# The check runs with the version output saved by the sandboxed command.
python3 - "$root/checks/rust-toolchain.toml" <<'PYTHON' > expected-cargo-version.txt
from pathlib import Path
import sys
import tomllib

print(tomllib.loads(Path(sys.argv[1]).read_text())["toolchain"]["channel"])
PYTHON
mkdir -p tests
cp "$root/checks/sandbox-eval/shell/pinned_cargo.rs" tests/
