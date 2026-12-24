#!/usr/bin/env bash
# Builds "PDF Redact and Reduce.app" into dist/ with PyInstaller.
cd "$(dirname "$0")" || exit 1
# Finder-launched shells may lack Homebrew's and uv's PATH.
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
APP="dist/PDF Redact and Reduce.app"

if uv sync --quiet \
  && .venv/bin/python -m PyInstaller --noconfirm --log-level WARN "PDF Redact and Reduce.spec" \
  && codesign --force --deep --sign - "$APP"; then
  echo
  echo "Done: $APP"
  echo "To install: drag it to /Applications (replace the old copy)."
  # QUIET=1: don't bring Finder to the front (automated builds).
  [ -n "$QUIET" ] || open dist
else
  echo
  echo "Build FAILED (see the messages above)."
  exit 1
fi
