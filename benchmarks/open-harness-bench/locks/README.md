# CPU regression environments

`inspect.txt` locks the benchmark runner and test dependencies; `replay.txt`
locks the separate AgentScope/policy and YAML replay dependencies. CI selects
Python 3.12.13 for unit tests and recorded replays, Python 3.13.13 for the frozen
AST manifest and grouped/qualified Inspect smoke. The lock files contain exact
versions and public wheel/distribution digests generated from PyPI by uv 0.11.6.
CI installs wheels only, requires hashes, and runs `pip check` in fresh virtual environments with no configured shared package cache. This is a dependency-integrity measure, not a claim
that dependencies have been audited or that task code is isolated.

From `benchmarks/open-harness-bench`, with the indicated Python versions installed:

```sh
uv venv --python 3.13.13 /tmp/ohb-inspect
uv pip sync --no-config --index-url https://pypi.org/simple --python /tmp/ohb-inspect/bin/python --require-hashes --only-binary=:all: locks/inspect.txt
PATH="/tmp/ohb-inspect/bin:$PATH" python -m unittest discover -s tests
PATH="/tmp/ohb-inspect/bin:$PATH" bash tools/smoke_grouped.sh
PATH="/tmp/ohb-inspect/bin:$PATH" bash tools/smoke_qualified.sh
uv venv --python 3.12.13 /tmp/ohb-replay
uv pip sync --no-config --index-url https://pypi.org/simple --python /tmp/ohb-replay/bin/python --require-hashes --only-binary=:all: locks/replay.txt
/tmp/ohb-replay/bin/python experiments/exchange_rl/prefix_interaction_probe.py --replay results/prefix-interaction-probe.json --out /tmp/ohb-prefix.json
diff results/prefix-interaction-probe.json /tmp/ohb-prefix.json
```

After a successful download, add `--offline` to `uv pip sync` to recreate the
locked environments using cached wheels. The CPU regression and replay commands
above require no model API; model generation scripts, public Arrow dataset
acquisition/requalification, Docker and optional hardware environments are not
covered by these lock files. The TLA+ CI step separately checks its jar digest.

Refresh with the commands at the top of each lock file, then inspect the diff,
repeat the CPU suite and regenerate recorded outputs only to compare, never to
silently bless changed evidence. Availability of supported wheels may differ by
platform. The tested paths are macOS ARM64 and Linux-hosted CI.
