#!/usr/bin/env bash
# Launcher for the release/commit scripts in this project.
# Picks the project's Python environment automatically (creates one if needed),
# then runs the script you select from a menu.
#
# Usage:
#   ./release.sh              interactive menu
#   ./release.sh notes        run a script by name (notes, releases, commits,
#                             commit-count, authors, test)
#   ./release.sh releases --ytd   extra args are passed through to the script
set -euo pipefail
cd "$(dirname "$0")"

# --- pick a working python environment -------------------------------------
find_python() {
  for candidate in .venv venv; do
    local py="$candidate/bin/python"
    if [ -x "$py" ] && "$py" -c "import requests, openai, dotenv, yaml" >/dev/null 2>&1; then
      echo "$py"
      return 0
    fi
  done
  return 1
}

PYTHON="$(find_python || true)"

if [ -z "$PYTHON" ]; then
  echo "No working virtualenv found — setting one up in .venv ..."
  if ! command -v python3 >/dev/null 2>&1; then
    echo "Error: python3 not found on PATH." >&2
    exit 1
  fi
  python3 -m venv .venv
  .venv/bin/pip install --quiet --upgrade pip
  .venv/bin/pip install --quiet -r requirements.txt
  PYTHON=".venv/bin/python"
  echo "Done. Using fresh .venv."
fi

# --- script registry --------------------------------------------------------
NAMES=(notes releases commits commit-count authors test)
FILES=(release_notes.py release_counter.py commits_since.py commit_counter.py author_summarizer.py test_github_access.py)
DESCS=(
  "Generate release notes / changelog between releases"
  "Count releases (supports flags like --ytd, --year, --by-month)"
  "List commits since a release or date"
  "Count commits (supports flags like --ytd, --author, --by-month)"
  "Summarize a specific author's commits"
  "Test GitHub token / repo access"
)

run_script() {
  local file="$1"; shift
  echo "→ $PYTHON $file $*"
  exec "$PYTHON" "$file" "$@"
}

# --- direct invocation by name or number ------------------------------------
if [ $# -gt 0 ]; then
  choice="$1"; shift
  for i in "${!NAMES[@]}"; do
    if [ "$choice" = "${NAMES[$i]}" ] || [ "$choice" = "$((i + 1))" ]; then
      run_script "${FILES[$i]}" "$@"
    fi
  done
  echo "Unknown script: $choice" >&2
  echo "Valid names: ${NAMES[*]}" >&2
  exit 1
fi

# --- interactive menu --------------------------------------------------------
echo "Release scripts  (python: $PYTHON)"
echo
for i in "${!NAMES[@]}"; do
  printf "  %d) %-13s %s\n" "$((i + 1))" "${NAMES[$i]}" "${DESCS[$i]}"
done
echo "  q) quit"
echo
read -r -p "Pick a script (1-${#NAMES[@]}): " choice

case "$choice" in
  q|Q|"") exit 0 ;;
esac

if [[ "$choice" =~ ^[0-9]+$ ]] && [ "$choice" -ge 1 ] && [ "$choice" -le "${#NAMES[@]}" ]; then
  run_script "${FILES[$((choice - 1))]}"
fi

echo "Invalid selection: $choice" >&2
exit 1
