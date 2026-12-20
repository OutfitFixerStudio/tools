#!/bin/bash
# One-time setup (run by the repo owner on the home machine; needs age and an authenticated gh):
#   runner/scripts/setup-keys.sh OWNER/REPO [KEYDIR]
# Makes two age key pairs in KEYDIR (default ~/.config/gh-age-runner, mode 700):
#   runner.key  -> repo secret AGE_IDENTITY (runners decrypt the job with it); runner.pub: jobs are encrypted to it
#   home.key    stays here (results are decrypted with it); its public key -> repo variable RESULT_RECIPIENT
# Private keys are never printed. Re-running keeps existing keys (delete them to rotate).
set -euo pipefail
REPO=$1; K=${2:-$HOME/.config/gh-age-runner}
umask 077; mkdir -p "$K"; chmod 700 "$K"
for n in runner home; do
  [ -f "$K/$n.key" ] || age-keygen -o "$K/$n.key" 2> /dev/null
  age-keygen -y "$K/$n.key" > "$K/$n.pub"
done
gh secret set AGE_IDENTITY -R "$REPO" < "$K/runner.key"
gh variable set RESULT_RECIPIENT -R "$REPO" --body "$(cat "$K/home.pub")"
echo "AGE_IDENTITY secret and RESULT_RECIPIENT variable set on $REPO; keys in $K"
