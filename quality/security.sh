#!/usr/bin/env bash
# Run from a trusted base checkout on a disposable read-only runner.
set -euo pipefail
tool=$(mktemp -d)
curl -fsSL --retry 3 https://github.com/gitleaks/gitleaks/releases/download/v8.30.1/gitleaks_8.30.1_linux_x64.tar.gz -o "$tool/scanner.tar.gz"
echo "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb  $tool/scanner.tar.gz" | sha256sum -c -
tar xzf "$tool/scanner.tar.gz" -C "$tool" gitleaks
"$tool/gitleaks" git --redact=100 --ignore-gitleaks-allow --log-opts="$BASE..$CANDIDATE" .
# Never pass PR-supplied requirement directives to pip. Only exact pins get through.
python quality/pins.py "$CANDIDATE" "$tool"
python -m pip install pip-audit==2.10.1
if git diff --quiet "$BASE" "$CANDIDATE" -- requirements.txt quality/tools.txt; then
  pip-audit --strict -r requirements.txt -r quality/tools.txt
else
  # Look up the proposed versions without installing or building them here.
  pip-audit --strict --no-deps --disable-pip -r "$tool/requirements.txt" -r "$tool/tools.txt"
fi
