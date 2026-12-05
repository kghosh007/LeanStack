#!/usr/bin/env bash
# Exercise the review gate in an isolated Git checkout.
set -euo pipefail
root=$(pwd -P)
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
git -C "$scratch" init -q
cd "$scratch"
mkdir -p core/bin core/lib devtools tests
ln -s "$root/devtools/plugins" devtools/plugins
entry=core/lib/legacy.py
cat >"$entry" <<'PY'
# Return available slots.
# Why: Admission needs remaining capacity.
# Args: capacity is the available allocation.
# How: Return the supplied limit.
# Returns: Number of slots.
def slots(capacity: int) -> int:
    return capacity
PY
printf 'def used() -> int:\n    """Return occupied slots."""\n    return 1\n' >core/lib/old.py
git add -- "$entry" core/lib/old.py
git -c user.name=Fixture -c user.email=fixture@example.test commit -qm baseline

# An undocumented test helper with a lint finding is valid. Broken syntax still fails.
test_file='tests/sample input.py'
printf 'import os\ndef helper(value): return value\n' >"$test_file"
git add -- "$test_file"
bash "$root/devtools/check-changes.sh" HEAD | grep -F 'No changed production'
printf 'def broken(:\n' >"$test_file"
if bash "$root/devtools/check-changes.sh" HEAD >result 2>&1; then exit 1; fi
grep -F '"ok": false' result
printf 'def helper(value): return value\n' >"$test_file"

sed -i 's/return capacity$/return "wrong"/' "$entry"
if bash "$root/devtools/check-changes.sh" HEAD >result 2>&1; then exit 1; fi
grep -F 'return-value' result
sed -i 's/return "wrong"$/return capacity + 1/' "$entry"
printf 'import os\n' >core/bin/unused.py
if bash "$root/devtools/check-changes.sh" HEAD >result 2>&1; then exit 1; fi
grep -F 'F401' result
printf 'limit = 3\n' >core/bin/unused.py

# Check every Python contract in a touched file, even on a module-level-only change.
printf '\nLIMIT = 8\n' >>core/lib/old.py
if bash "$root/devtools/check-changes.sh" HEAD >result 2>&1; then exit 1; fi
grep -F 'doc:Why' result
git restore -- "$entry" core/lib/old.py
printf '#!/usr/bin/env python3\ndef run(x): return x\n' >core/bin/check-limit
if bash "$root/devtools/check-changes.sh" HEAD >result 2>&1; then exit 1; fi
grep -F 'no-untyped-def' result
{ echo '#!/usr/bin/env python3'; cat "$entry"; } >core/bin/check-limit
bash "$root/devtools/check-changes.sh" HEAD | grep -F '1 production callable contracts checked, 0 incomplete'

# Extensionless host commands import their shipped libraries by flat module name.
mkdir -p core/bin core/lib
printf 'SLOTS = 3\n' >core/lib/host_limits.py
printf '#!/usr/bin/env python3\nfrom host_limits import SLOTS\nprint(SLOTS)\n' >core/bin/show-slots
git add -- core/bin/show-slots core/lib/host_limits.py
bash "$root/devtools/check-changes.sh" HEAD
