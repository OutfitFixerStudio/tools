#!/bin/bash
# Download a run's encrypted result artifacts:  runner/scripts/fetch-results.sh OWNER/REPO RUN_ID DEST
set -euo pipefail
gh run download "$2" -R "$1" -D "$3" -p 'results-*'
find "$3" -name '*.tar.age' -printf '%s %p\n'
