#!/bin/bash
# fetch.sh URL_LIST PATH OUT SHA256     GET PATH from the first seed that serves it whole with the right sha256.
# Seeds in URL_LIST (comma separated) are tried in order; resumes with Range on a dropped connection.
set -euo pipefail
IFS=, read -ra SEEDS <<< "$1"; P=$2; OUT=$3; SHA=$4
for s in "${SEEDS[@]}"; do
  for _ in 1 2 3; do
    curl -sf -C - --retry 3 --retry-all-errors -H "Authorization: Bearer $HM3_DIST_TOKEN" -o "$OUT" "$s/$P" || true
    if [ -f "$OUT" ] && [ "$(sha256sum < "$OUT" | cut -c1-64)" = "$SHA" ]; then exit 0; fi
    rm -f "$OUT"
  done
done
echo "fetch failed from every seed"; exit 1
