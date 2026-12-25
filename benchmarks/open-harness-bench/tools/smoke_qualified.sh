#!/usr/bin/env bash
# Trusted public toy fixture; no model/API calls; actual qualified Inspect path.
set -euo pipefail
temp=$(mktemp -d)
trap 'rm -rf "$temp"' EXIT
export ORBENCH_HOME="$temp/home"
python - "$temp" <<'PY'
import json, sys
from pathlib import Path
from tools.import_inspect import Imported, write_task
from tools.corpus_manifest import manifest
from tools.qualify_corpus import report
root = Path(sys.argv[1])
corpus = root / "corpus"
refs = {}
good = "def add(a,b):\n    return a+b\n"
for name, expected in (("a",5), ("b",5), ("c-bad-oracle",6)):
    spec = Imported(name, "public/" + name, "code", "Implement add(a,b)",
                    {"solution.py": "def add(a,b):\n    raise NotImplementedError\n"},
                    ("imports", "python3 -c 'import solution'"), f"from solution import add\nassert add(2,3)=={expected}")
    write_task(spec, corpus / "fixture")
    refs["fixture", spec.source] = good
frozen = manifest(corpus)
(root/"manifest.json").write_text(json.dumps(frozen))
q = report(corpus, refs, {}, workers=1)
assert q["counts"] == {"reference-validated":2,"unqualified":1}
(root/"qualification.json").write_text(json.dumps(q))
(root/"split").write_text(frozen["tasks"][0]["split"])
home = root / "home"
home.mkdir()
with (home/"agents.toml").open("w") as f:
    for name, code in (("toy-good",good), ("toy-bad","def add(a,b):\n    return 0\n")):
        command = "python3 -c " + __import__("shlex").quote("from pathlib import Path; Path('solution.py').write_text(" + repr(code) + ")")
        f.write(f"[[agents]]\nname={json.dumps(name)}\ncmd={json.dumps(command)}\nprice_usd=0.01\n")
PY
for agent in toy-good toy-bad; do
  inspect eval orbench_eval.py@suite -T tasks="$temp/corpus" -T manifest="$temp/manifest.json" \
    -T qualification="$temp/qualification.json" -T split="$(cat "$temp/split")" \
    -T agent="$agent" --epochs 2 --model mockllm/model --log-dir "$temp/logs"
done
python tools/compare.py "$temp"/logs/*toy-bad*.eval "$temp"/logs/*toy-good*.eval > "$temp/paired.json"
python - "$temp/paired.json" <<'PY'
import json, sys
r = json.load(open(sys.argv[1]))
assert r["paired_attempts"] == 4 and r["right_only"] == 4
assert r["distinct_tasks"] == 2 and r["distinct_groups"] == 1
assert r["qualification_sha256"]
assert "c-bad-oracle" not in json.dumps(r)
print("Qualified Inspect smoke passed: bad oracle excluded, four paired attempts")
PY
