#!/usr/bin/env bash
# Check changed and new sources against a reviewed Git commit from the checkout root.
set -euo pipefail
base=$(git rev-parse --verify --end-of-options "${1:?supply a base commit}^{commit}")
plugin=devtools/plugins/leanstack-engineering
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
export MYPYPATH="$PWD/core/lib"
export MYPY_CACHE_DIR="$scratch/mypy"

# Keep NUL delimiters through selection. A renamed source is checked as a new file.
scope=(core installer mobile scripts tests site devtools install.sh update.sh ':(top,glob)*.py')
git diff --no-renames --diff-filter=ACMT --name-only -z "$base" -- "${scope[@]}" >"$scratch/paths"
git ls-files -z --others --exclude-standard -- "${scope[@]}" >>"$scratch/paths"
python_files=()
other_files=()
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
    case "$path" in
        tests/*|*/tests/*|*/test_*.py|test_*.py|*_test.py|*/conftest.py|conftest.py|devtools/test-*.sh)
            if [[ "$path" != *.tpl ]]; then
                python "$plugin/scripts/verify.py" syntax "$language" "$path"
            fi
            continue ;;
    esac
    if [[ "$language" == python ]]; then
        python_files+=("$path")
        continue
    fi
    other_files+=("$path")
    if [[ "$path" != *.tpl ]]; then
        python "$plugin/scripts/verify.py" syntax "$language" "$path"
    fi
    case "$path" in
        site/*.js|site/*.mjs|site/*.cjs)
            npm exec --yes --package=typescript@5.9.3 -- tsc --noEmit --allowJs --checkJs --strict --target es2022 "$path" ;;
    esac
done <"$scratch/paths"

if (( ${#other_files[@]} + ${#python_files[@]} == 0 )); then
    echo 'No changed production source in the selected paths.'
    exit 0
fi

# Report symbol names and missing declarations. Keep source comments out of the CI log.
: >"$scratch/contracts"
if (( ${#python_files[@]} )); then
    python -m ruff check --config "$plugin/ruff.toml" -- "${python_files[@]}"
    # Separate entry points can have the same module basename in this flat project.
    for path in "${python_files[@]}"; do
        python -m mypy --config-file "$plugin/mypy.ini" --follow-imports=silent -- "$path"
    done
    python "$plugin/scripts/catalog.py" -- "${python_files[@]}" >>"$scratch/contracts"
fi
if (( ${#other_files[@]} )); then
    python "$plugin/scripts/catalog.py" --base "$base" -- "${other_files[@]}" >>"$scratch/contracts"
fi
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
    print(f"{checked} production callable contracts checked, {failures} incomplete")
else:
    print("Changed source contains no affected named callable. Check top-level behavior through its caller.")
sys.exit(bool(failures))
PY
