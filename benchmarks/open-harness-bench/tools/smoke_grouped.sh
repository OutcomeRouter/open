#!/usr/bin/env bash
# Run from benchmarks/open-harness-bench with inspect-ai installed.
set -euo pipefail
temp=$(mktemp -d)
trap 'rm -rf "$temp"' EXIT
mkdir -p "$temp/corpus/fixtures"
cp -R examples/fizzbuzz "$temp/corpus/fixtures/case1"
cp -R examples/fizzbuzz "$temp/corpus/fixtures/case2"
export ORBENCH_HOME="$temp/home"
python tools/corpus_manifest.py --corpus "$temp/corpus" --out "$temp/manifest.json"
split=$(python -c 'import json,sys; print(json.load(open(sys.argv[1]))["tasks"][0]["split"])' "$temp/manifest.json")
for agent in demo-good demo-lazy; do
  inspect eval orbench_eval.py@suite -T tasks="$temp/corpus" -T manifest="$temp/manifest.json" \
    -T split="$split" -T agent="$agent" --epochs 2 --model mockllm/model --log-dir "$temp/logs"
done
python tools/compare.py "$temp"/logs/*demo-lazy*.eval "$temp"/logs/*demo-good*.eval > "$temp/paired.json"
python - "$temp/paired.json" <<'PY'
import json, sys
r = json.load(open(sys.argv[1]))
assert r["paired_attempts"] == 4
assert r["distinct_tasks"] == 2 and r["distinct_groups"] == 1
assert r["right_only"] == 4
assert r["group_weighted"]["delta_right_minus_left"] == 1
assert r["group_weighted"]["delta_ci_95"] is None
print("Grouped Inspect smoke passed: four paired attempts, one independent group")
PY
