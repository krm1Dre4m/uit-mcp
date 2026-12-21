#!/usr/bin/env bash
# Install or repair uit-mcp on Linux. Usage: ./setup.sh [--yes] [--dry-run]
set -euo pipefail

ROOT="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
cd "$ROOT"

say() { printf '%s\n' "$*"; }
die() { printf '\nsetup.sh: %s\n' "$*" >&2; exit 1; }

find_uv() {
  if command -v uv >/dev/null 2>&1; then
    command -v uv
    return
  fi
  local candidate
  for candidate in "$HOME/.local/bin/uv" "$HOME/.cargo/bin/uv" "/usr/local/bin/uv"; do
    if [[ -x "$candidate" ]]; then
      printf '%s\n' "$candidate"
      return
    fi
  done
}

UV="$(find_uv || true)"
if [[ -z "$UV" ]]; then
  say "uv is required to provision Python from .python-version and install locked dependencies."
  say "The official installer is available at https://astral.sh/uv."
  answer=""
  yes=""
  for argument in "$@"; do
    [[ "$argument" == "--yes" ]] && yes="y"
  done
  if [[ -n "$yes" ]]; then
    answer="y"
  elif [[ -t 0 ]]; then
    read -r -p "Install uv now? [y/N] " answer || true
  fi
  case "${answer,,}" in
    y|yes)
      if command -v curl >/dev/null 2>&1; then
        curl -LsSf https://astral.sh/uv/install.sh | sh
      elif command -v wget >/dev/null 2>&1; then
        wget -qO- https://astral.sh/uv/install.sh | sh
      else
        die "curl or wget is required to install uv. Install one, then rerun setup."
      fi
      UV="$(find_uv || true)"
      ;;
    *)
      die "uv is not installed. Install it from https://docs.astral.sh/uv/getting-started/installation/ and rerun ./setup.sh."
      ;;
  esac
fi
[[ -x "$UV" ]] || die "uv was not found as an executable. Add it to PATH and rerun setup."

say "Using uv: $UV"
"$UV" sync --frozen --directory "$ROOT"
exec "$UV" run --directory "$ROOT" --no-sync python -m uit_mcp.setup "$@"
