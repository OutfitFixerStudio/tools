#!/bin/sh
# Run every scenario (*.json, see bteval.py) in SCENARIO_DIR against a compiled behaviour tree and print the results.
# usage: run_scenarios.sh TREE.AIBZ SCENARIO_DIR
D=$(cd "$(dirname "$0")" && pwd)
T=${1:?usage: run_scenarios.sh TREE.AIBZ SCENARIO_DIR}; S=${2:?usage: run_scenarios.sh TREE.AIBZ SCENARIO_DIR}
PY=${PYTHON:-python3}
for f in "$S"/*.json; do
  $PY -I "$D/bteval.py" "$T" "$f" | sed '/^## variables/,$d'
  echo
done
