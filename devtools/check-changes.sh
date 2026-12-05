#!/usr/bin/env bash
# Check tracked changes against a reviewed Git commit from the checkout root.
set -euo pipefail
base=$(git rev-parse --verify --end-of-options "${1:?supply a base commit}^{commit}")
plugin=devtools/plugins/leanstack-engineering
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
export MYPYPATH="$PWD/core/lib"
export MYPY_CACHE_DIR="$scratch/mypy"

# Keep NUL delimiters through selection. A renamed source is checked as a new file.
git diff --no-renames --diff-filter=ACMT --name-only -z "$base" -- \
    core installer scripts tests site devtools install.sh update.sh >"$scratch/paths"
files=()
while IFS= read -r -d '' path; do
    [[ -f "$path" && ! -L "$path" ]] || continue
    case "$path" in
        *.py) language=python ;;
        *.sh) language=bash ;;
        *.php|*.php.tpl) language=php ;;
        *.js|*.mjs|*.cjs) language=js ;;
        core/bin/*)
            IFS= read -r header <"$path" || continue
            case "$header" in
                '#!'*python*) language=python ;;
                '#!'*bash*) language=bash ;;
                *) continue ;;
            esac ;;
        *) continue ;;
    esac
    files+=("$path")
    if [[ "$path" != *.tpl ]]; then
        python "$plugin/scripts/verify.py" syntax "$language" "$path"
    fi
    # Existing host modules adopt whole-file strict typing individually. New product modules start strict.
    case "$path" in
        core/*|installer/*|scripts/*)
            if [[ "$language" == python ]] && { [[ "$path" == core/lib/bridge_retirement.py || "$path" == core/lib/tenant_file.py || "$path" == core/lib/db.py ]] ||
                    ! git cat-file -e "$base:$path" 2>/dev/null; }; then
                python -m mypy --config-file "$plugin/mypy.ini" --follow-imports=silent "$path"
            fi ;;
        site/*.js|site/*.mjs|site/*.cjs)
            npm exec --yes --package=typescript@5.9.3 -- tsc --noEmit --allowJs --checkJs --strict --target es2022 "$path" ;;
    esac
done <"$scratch/paths"

if (( ${#files[@]} == 0 )); then
    echo 'No changed Python, Bash, PHP or JavaScript source in the selected paths.'
    exit 0
fi

# Report symbol names and missing declarations. Keep source comments out of the CI log.
python "$plugin/scripts/catalog.py" --base "$base" -- "${files[@]}" >"$scratch/contracts"
python - "$scratch/contracts" <<'PY'
import json
import sys

checked = failures = 0
with open(sys.argv[1], encoding="utf-8") as stream:
    for line in stream:
        row = json.loads(line)
        checked += 1
        if row["missing"]:
            failures += 1
            print(f'{row["file"]}:{row["line"]} {row["symbol"]} needs {", ".join(row["missing"])}')
if checked:
    print(f"{checked} changed callable contracts checked, {failures} incomplete")
else:
    print("Changed source contains no affected named callable. Check top-level behavior through its caller.")
sys.exit(bool(failures))
PY
