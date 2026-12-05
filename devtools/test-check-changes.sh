#!/usr/bin/env bash
# Check the review gate in a private Git tree using a staged path containing a space.
set -euo pipefail
root=$(pwd -P)
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
git -C "$scratch" init -q
cd "$scratch"
git -c user.name=Fixture -c user.email=fixture@example.test commit -q --allow-empty -m baseline
mkdir -p devtools tests
ln -s "$root/devtools/plugins" devtools/plugins
source_file='tests/sample input.py'
printf 'limit = 3\n' >"$source_file"
git add -- "$source_file"
bash "$root/devtools/check-changes.sh" HEAD | grep -F 'no affected named callable'
cat >"$source_file" <<'PY'
def outer() -> int:
    """Read the fixture value."""
    def inner(value):
        return value
    return inner(3)
PY
if bash "$root/devtools/check-changes.sh" HEAD >result; then
    echo 'Expected an incomplete nested callable to fail review.' >&2
    exit 1
fi
grep -F 'inner' result
cat >"$source_file" <<'PY'
def outer() -> int:
    """Read the fixture value."""
    def inner(value: int) -> int:
        """Return the fixture value unchanged."""
        return value
    return inner(3)
PY
bash "$root/devtools/check-changes.sh" HEAD | grep -F '2 changed callable contracts checked, 0 incomplete'

# Extensionless host commands import their shipped libraries by flat module name.
mkdir -p core/bin core/lib
printf 'SLOTS = 3\n' >core/lib/host_limits.py
printf '#!/usr/bin/env python3\nfrom host_limits import SLOTS\nprint(SLOTS)\n' >core/bin/show-slots
git add -- core/bin/show-slots core/lib/host_limits.py
bash "$root/devtools/check-changes.sh" HEAD
