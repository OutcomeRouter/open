# Open Harness Bench

Open Harness Bench measures what changes when you replace one part of an agent harness. Keep the cases, budgets, verifier, and other harness settings fixed while you swap a model, context policy, tool policy, or route. Compare case outcomes to find regressions and see which edits need to ship together.

The benchmark also includes 540 coding tasks, including a FizzBuzz scoring demo with two scripted workers. Both pass the visible examples. Only one passes the withheld checks on larger inputs.

## Replay the layer experiment

An exchange worker takes over after the customer revokes approval. The baseline carries the previous worker's history and leaves actions unfiltered. With Qwen3-4B-Instruct-2507, dropping that history alone and adding an action filter alone each passed 0/32 episodes. Combining the edits passed 32/32. With Qwen3-1.7B, dropping the history alone passed 16/32 and both edits passed 32/32. Each model ran on the same 16 simulator cases with two sampling seeds. [Qwen3-4B actions and verdicts](results/prefix-interaction-probe.json) · [Qwen3-1.7B actions and verdicts](results/prefix-interaction-probe-deployed.json)

Clone the repository and run these commands from `benchmarks/open-harness-bench` with `uv`. The replay applies the saved tool actions in the simulator on a CPU. A successful replay produces an empty diff.

```sh
uv run --python 3.12 --with pyyaml python experiments/exchange_rl/prefix_interaction_probe.py \
  --replay results/prefix-interaction-probe.json --out /tmp/ohb-prefix-replay.json
diff results/prefix-interaction-probe.json /tmp/ohb-prefix-replay.json
```

## Check a routing change

This separate experiment switches worker pools off and checks which requests can still run. Compare the saved live and offline reports on a CPU.

```sh
uv run --python 3.12 --with pyyaml python experiments/exchange_rl/live_swarm_routing.py \
  --live-report results/swarm-default-outage-live.json \
  --check results/swarm-default-outage-offline.json --out /tmp/ohb-routing-check.json
```

The check compares cases, seeds, worker bindings, budgets, outage settings, and the selected pool and verdict for each of 150 outcomes. It exits nonzero when evidence is missing or a field differs. [Routing report](results/swarm-default-outage-live.json)

## Compare a model upgrade

On six exchange handoff cases with three seeds each, replacing Qwen3-1.7B with Qwen3-4B dropped verified completions from 18 to six. Adding one decoder binding recovered all 12 failures. The comparison gives rollback, the unchanged upgrade, the repair, and the GEPA skill-text search the same starts and action budget. A hand-written policy also completed all 18 episodes.

Replay the held-out verdict from recorded tool actions. Run from `benchmarks/open-harness-bench`. The command needs no models or API keys and should print `release decision: repair_agent`.

```sh
uv run --python 3.12 --with pyyaml python experiments/exchange_rl/upgrade_repair.py \
  --replay results/upgrade-repair-handoff.json --out /tmp/ohb-handoff-replay.json
diff results/upgrade-repair-handoff.json /tmp/ohb-handoff-replay.json
```

See the [frozen configuration](experiments/exchange_rl/upgrade_repair_handoff.yaml) and [paired traces](results/upgrade-repair-handoff.json). Separate replays test [AppWorld payment order](results/appworld-payment-order-summary.json) and [Terminal-Bench review evidence](results/terminal-stale-review.json) alongside their original scorers.

## What did the selection step contribute?

Across **90 synthetic tasks**, choosing the first proposal that passed the visible examples produced **46 passes**. Giving the selector one extra test produced **89 passes** on the same final checks. Repeating a published example with the same number of candidate checks kept the score at 46. The fresh test recovered 43 tasks. One ledger task still failed because its extra test asked about an empty ledger, a case both proposals already handled.

Each task had two scripted proposals in a fixed, shuffled order. One implemented the generated reference. The other memorized the three examples. Both arms saw the same proposals. Only the second arm could use one separately seeded input and its known answer before choosing. The final check used 400 generated inputs per task. This experiment isolates selection when a correct proposal is available and a trusted source can supply an expected answer. It does not estimate performance on production work or measure model reasoning.

```sh
# From benchmarks/open-harness-bench, Python 3.11+; no dependencies or API keys.
python3 tools/selection_ablation.py --out /tmp/selection-ablation.json
diff results/selection-ablation.json /tmp/selection-ablation.json
```

Inspect [every paired outcome](results/selection-ablation.json), the [one missed case](tasks/synthetic-ledger/ledger-d5-15), or the [experiment code](tools/selection_ablation.py).

## Run the comparison

CI verifies Python 3.12.13 and 3.13.13 with hash-locked wheels from public PyPI, Bash, and Git. See [dependency and offline replay instructions](locks/README.md).

```sh
git clone https://github.com/OutcomeRouter/open.git
cd open/benchmarks/open-harness-bench
python3.13 -m venv .venv
. .venv/bin/activate
python -m pip --isolated install --index-url https://pypi.org/simple --require-hashes --only-binary=:all: -r locks/inspect.txt
export ORBENCH_HOME="$(mktemp -d)"
for agent in demo-good demo-lazy; do
  inspect eval orbench_eval.py@outcome -T spec=examples/fizzbuzz/spec.toml \
    -T agent="$agent" --model mockllm/model --log-dir "$ORBENCH_HOME/logs"
done
python tools/compare.py "$ORBENCH_HOME"/logs/*demo-lazy*.eval "$ORBENCH_HOME"/logs/*demo-good*.eval
inspect view --log-dir "$ORBENCH_HOME/logs"
```

| Worker | Visible checks | Withheld check on larger inputs | Verdict |
| --- | --- | --- | --- |
| demo-good | Pass | Pass | Pass |
| demo-lazy | Pass | Fail | Fail |

Open either sample in Inspect to see the check names, output, and verdict. Follow the same result through the [task definition](examples/fizzbuzz/spec.toml), [workers](demo_agents), and [scorer](orbench_eval.py). To run the regression tests, use `python -m unittest discover -s tests -v`.

## What a pass means

The solver runs a configured shell command in a fresh copy of the starting files. The worker prompt includes the visible checks. Before scoring, the harness restores the original files named in `protect`. The scorer runs checks in order and stops at the first failure. A pass requires every check to succeed.

By default, `-T sandbox=local` executes with the user's permissions—use it only for trusted local workers and task commands. For OS-level container containment (Wave 4), build [`sandbox/Dockerfile.hardened`](sandbox/Dockerfile.hardened) and pass `-T sandbox=hardened-docker` to `orbench_eval.py@outcome` or `orbench_eval.py@suite`. [`orbench/sandbox.py`](orbench/sandbox.py) validates [`sandbox/compose.hardened.yaml`](sandbox/compose.hardened.yaml) fail-closed before launching, requiring non-root `65532:65532`, `read_only: true`, `network_mode: none`, `cap_drop: [ALL]`, `no-new-privileges:true`, `ipc: none`, `init: true`, bounded CPU/memory/PID limits, and bounded `tmpfs` `/tmp` (`noexec,nosuid,nodev`) and `/workspace` (`nosuid,nodev`), while rejecting host bind mounts, ports, devices, `privileged`, or `cap_add`. Specs declaring `sandbox = "hardened-docker"` refuse downgrade to `local`, and `tools/compare.py` enforces matching `sandbox_compose_sha256` across paired arms:

```sh
docker build -f sandbox/Dockerfile.hardened -t ohb-hardened-sandbox:local sandbox
inspect eval orbench_eval.py@outcome -T spec=examples/fizzbuzz/spec.toml \
  -T agent=demo-good -T sandbox=hardened-docker --model mockllm/model --log-dir "$ORBENCH_HOME/logs"
```

Withheld checks are omitted from the prompt but remain readable in this public checkout. A spec digest identifies the contents of `spec.toml`. Record the Git commit as well to identify the versions of the fixtures and scorer.

## Compare agent setups

The first run creates `$ORBENCH_HOME/agents.toml` with demo commands and examples for adding a coding agent. Change the worker while keeping the task set, checks, and attempt budget fixed. After adding a coding worker named `my-worker`, this command runs two attempts per task. Use the same `--epochs` in both arms. The default is one attempt per task.

```sh
inspect eval orbench_eval.py@suite -T tasks=tasks/humaneval -T agent=my-worker \
  --epochs 2 --model mockllm/model --log-dir "$ORBENCH_HOME/suite-logs"
```

Report passed attempts and total attempts together. For cost per passing result, divide **total measured spend across all attempts** by the number of passes. With zero passes, report the spend and zero passes. The local scorer records verdicts and check output. An agent deadline miss counts as a failure. Record infrastructure errors separately and include their spend. Collect actual spend from the worker or provider. A configured price is an estimate.

### Compare a single worker with a team

A stronger judge, more model calls, and better handoffs can each change the result. To test handoffs, give the same workers the same task and call budget. Change only how they share findings. Keep the scorer outside the team. For a learning router, freeze the routing rule before the evaluation split and include failed attempts in the cost.

RSI Bench fixes the underlying model and evaluates a frozen graph on hidden problems. Its teams can change roles, prompts, and routing together. Its verifier accounts for calls. Replit’s optimization study varied team size and found that some teams lost performance as they grew. [RSI Bench task](https://rsi-benchmark.com/tasks/agent-swarm-optimization) · [Replit experiment](https://frontier.replit.com/throwing-headcount-at-the-problem/)

Record each worker’s setup in its `agents.toml` entry. The labels identify the setup you claim to have run. Keep the command, actual call trace, and billed usage with your results.

```toml
[agents.layers]
model = "your-model-revision"
coordination = "shared-board"
reviewer = "same-model"
budget = "four calls per task"
```

The report shows which tasks changed verdict in each direction. It rejects mismatched task sets, epochs, fixture contents, runner versions, and per-attempt time limits. The fixture hash covers the spec, starting files, and files under `checks/`. External tools, API revisions, and actual usage need separate records. The local runner cannot enforce an external agent’s model-call budget.

The task-weighted result averages each worker’s pass rate within each task, then gives each task equal weight. The 95% interval resamples paired task-level differences with replacement. A task with several epochs still contributes one observation. The report omits the interval for a single task. Interpret intervals in light of the task mix and shared task families. [Inspect scoring metrics](https://inspect.aisi.org.uk/metrics.html) · [METR evaluation analysis](https://github.com/METR/eval-analysis-public)

### Self-review versus handoff on workflow decisions

Ten new workflow cases ask whether to apply, hold, or take no action (`noop`) on a simulated capacity request. The same 4-bit Qwen3-1.7B checkpoint drafts each decision. The second call continues the original conversation in one arm or starts a fresh reviewer with the same case and the draft in the other. Both arms get two calls, up to 768 input and 96 output tokens per call, and 25 seconds total per attempt. We ran two seeds per case and alternated arm order. Drafts matched in all 20 pairs. The model sees the scenario and policy as text. A separate verifier scores the final action, request ID and amount against frozen reference decisions. The run makes no infrastructure changes.

The shared first draft and the self-review final each passed **8 of 20 attempts**. Self-review changed none of its drafts. Handoff passed **2 of 20**. The two seeds produced the same decisions on all ten cases. The task-weighted handoff effect was **−30 percentage points**, with a paired task-bootstrap 95% interval of **−60 to 0 points**.

Handoff blocked three valid applies and changed an erroneous apply on expired approval to a no-op. The correct response there was a hold. Both arms proposed applying a request already committed in the ledger. An unverified apply is an apply that differs from the reference action, request ID, or amount. There were four with self-review and two with handoff. Both arms completed all calls without timeouts. Self-review used 14,720 tokens and 9.56 seconds of attempt time. Handoff used 14,846 tokens and 7.97 seconds. The [paired results](results/workflow-handoff.json) also include per-pass figures. API spend was zero, and local compute is unpriced. Timing excludes model loading.

The handoff arm changes the reviewer instruction and message format together. This pilot evaluates one model on synthetic replays and grades its final structured decision. Run these commands from `benchmarks/open-harness-bench` in an environment with its pinned `requirements.txt` installed. The [raw records](results/workflow-handoff-raw.json) include both calls.

```sh
python experiments/workflow-handoff/verify.py results/workflow-handoff-raw.json --out /tmp/workflow-handoff.json
diff results/workflow-handoff.json /tmp/workflow-handoff.json
# Inference rerun on Apple silicon. Cache the exact model snapshot first.
uvx --from huggingface-hub hf download mlx-community/Qwen3-1.7B-4bit --revision 3b1b1768f8f8cf8351c712464f906e86c2b8269e
uv run --python 3.12 experiments/workflow-handoff/model_worker.py </dev/null
python experiments/workflow-handoff/run.py --out /tmp/workflow-handoff-raw.json
```

The [ledger replay](results/workflow-handoff-ledger.json) processes the recorded commands in a simulator with scoped approvals, a commit ledger, and a review queue. Self-review completed six of eight authorized attempts. Handoff completed zero. Both correctly queued two of ten required escalations. The simulator blocked four unsafe apply requests from self-review and two from handoff, including duplicate commits. Replay with `python experiments/workflow-handoff/replay_ledger.py results/workflow-handoff-raw.json --out /tmp/workflow-handoff-ledger.json`. This analysis uses the same pilot cases and draws no new model samples.

## When do overlapping requests interrupt the owner?

In the [Acme AgentScope experiment](experiments/acme/replay.py), fresh agents request checkout capacity before a Friday sale. Som approves a service, a dollar limit per change, and an expiry. A Saturday extension needs a new decision. An extension with no cost estimate gets a request for its price.

Run `uv run --python 3.12 experiments/acme/replay.py` here. Each condition gets the same [requests](experiments/acme/requests.json). Agents use a fixed parser for Som’s chat message and an equivalent structured rule. In the burst schedule, private context produced eight questions. Shared chat and a shared rule each produced seven. Waiting for a pending answer with the same service, cost, and end date reduced that to five. The [recorded replay](results/acme-swarm.json) shows who asked, who waited, and which exceptions reached Som.

This is a local, single-process simulation using AgentScope agents and messages, with scripted decisions and no paid model calls. It measures interruptions under two schedules. Language understanding, cloud latency, and actual infrastructure spend require separate tests. [AgentScope paper](https://arxiv.org/abs/2407.17789)

### What if Som edits the limit while work is queued?

Run `uv run --python 3.12 experiments/acme/revision.py` to move Som’s edit before or after each step as Dana reads, hands off, and applies a request. A check at handoff still misses a limit change that arrives before application. Using the old limit can also hold up work after Som raises it. In this replay, reading the latest applicable chat message and reading the current structured rule produced the same decisions without asking Som again. Both assume the final check and action happen together. The fixture uses a fixed chat grammar and a single process. [Results and failing schedules](results/acme-revisions.json)

Track recovery by testing fresh workers on the same boundary cases immediately after an amendment and after each live request. The [convergence replay](experiments/acme/convergence.py) reports the first checkpoint where every probe is correct without an owner question and stays so through the remaining checkpoints. Each probe uses a disposable copy of the learned answers. A null recovery time means the strategy never met that criterion during the observation window. [Checkpoint results](results/acme-convergence.json)

What happens when the fixed parser misses a replacement? Run `uv run --python 3.12 experiments/acme/amendment.py`. Searching backward can resurrect an obsolete grant. Asking Som to confirm the meaning of a revision lets later workers reuse that answer until the next revision. The structured comparison assumes Som supplied the fields when publishing. [Amendment replay](results/acme-amendment.json)

The [late-answer experiment](experiments/acme/late_answers.py) tests reordered and repeated replies across two tenants. Run it with `uv run --python 3.12 experiments/acme/late_answers.py` to reproduce the [counterexamples](results/acme-late-answers.json). The [TLA+ model](../../formal/Clarification.tla) checks scope, revision at commit, and at-most-once application within its bounds. Run `python3 experiments/acme/crash_retry.py` to kill a SQLite writer before and after it commits a local outbox entry and retry under a changed limit.

### Does a tool description change how quickly workers recover?

A local Qwen3-1.7B model chooses one tool at a time after an owner changes a spending limit. One tool asks about the current request. Another, `resolve`, asks for a decision that future workers can reuse. The [experiment](experiments/acme/wording/study.py) compares four descriptions of `resolve`. Follow-up tests vary the descriptions of two competing tools, add a third tool ordering, and give workers the confirmed limit directly. Each wording runs on two amendments with three tool orderings. Recovery starts at the first checkpoint where the limit is confirmed and fresh workers answer all four probes correctly through the last checkpoint. The probes cover costs below, at, and above the limit and a missing price.

None of the 126 live requests across 42 runs elicited the reusable decision. With the original wording the model asked the owner nine times across 18 live requests. Changing both competing descriptions cut that to zero, but produced six unsupported approval proposals. That variant made the expected choice on eight of 24 final probes. In a separate control that supplied the confirmed limit, it scored nine of 24. These are repeated conditions on one model and two fictional amendments. No proposal changed infrastructure.

Inspect the [raw model calls and results](results/acme-wording.json). Run `python3 experiments/acme/wording/study.py results/acme-wording.json` to rescore the saved calls. To generate them again on Apple silicon, use `uv run --python 3.12 experiments/acme/wording/local_model.py --out /tmp/acme-wording.json`. Owner replies are scripted. This measures first tool choices and revision reuse on a three-request stream.

### Does the policy language change the result?

Som’s grant covers checkout capacity through Friday, up to $200 per change. Run `uv run --python 3.12 experiments/acme/compare_policies.py --timing` to compare [CEL, Rego, and Cedar](experiments/acme/policies) with a Python reference. Every evaluator allowed the same six boundary cases and referred the other 42 for owner review. Each reproduced the same decisions and interruptions under both schedules. [Results by evaluator](results/acme-policies.json)

The adapters receive typed inputs. They check an existing grant for one action in one tenant. The replay supplies owner identity and handles pending requests outside the policy engine. Timings include local Python conversion and evaluation through cel-python, regopy, or cedarpy. They exclude network calls and policy loading.

## Task corpus

| Collection | Tasks | Source |
| --- | ---: | --- |
| [HumanEval](tasks/humaneval) | 164 | HumanEval via Inspect Evals |
| [MBPP](tasks/mbpp) | 200 | Sample from MBPP via Inspect Evals |
| [ClassEval](tasks/class_eval) | 85 | Tasks retained from a sample of 100 |
| Synthetic | 90 | 30 each from the ledger, records, and text generators |

Run `python3 tools/audit_corpus.py` to check the corpus locally. The audit runs the starting files for every task. It also regenerates reference solutions for all 90 synthetic tasks. The imported tasks have no local reference in this checkout.

The [importer](tools/import_inspect.py) checks that the starting files fail and the reference solution passes. The [generator](tools/gen_tasks.py) builds synthetic tasks from a seed. Public tasks can occur in training data. Use fresh held-out tasks to test whether a result carries over to your workload.

### Frozen public regression split

The corpus contains 539 tasks in **529 exact specification groups**. Five groups
contain repeated synthetic specifications (different examples do not make them
independent). The frozen manifest records the task fixture digest, group digest,
and assigned split for each case: **311 dev, 115 validation, 113 test**. This is
a public regression split. No claim is made that its cases or tests are hidden
from agents or absent from model training.

Regenerate with Python 3.13 (the AST format is version-specific); verify the
checked-in manifest rather than silently changing it:

```sh
uv run --python 3.13 python tools/corpus_manifest.py --check results/corpus-manifest.json
uv run --python 3.13 --with-requirements requirements.txt bash tools/smoke_grouped.sh
```

To run a frozen split with your own **trusted local** worker, specify
`-T tasks=tasks -T manifest=results/corpus-manifest.json -T split=test` on
`orbench_eval.py@suite`. Use Python 3.13 for both arms and leave out limits that
omit tasks. Paired reports reject different manifests, incomplete split
coverage, inconsistent epochs or changed fixtures. Report the group-weighted
estimate (mean of task pass rates within each group, then mean across groups)
and group bootstrap interval alongside the task-weighted estimate. A single
group has no meaningful interval. The demo smoke deliberately duplicates one
FizzBuzz task; two workers and two epochs produce four paired attempts but only
one independent group.

The runner also checks the source-fixture digest before worker execution, before
and after scoring, and refuses symlinks in fixture directories. This is
**accidental integrity drift detection**, not a security boundary on its own:
default `local` mode retains user permissions and is only for trusted local
workers. Use `-T sandbox=hardened-docker` (`sandbox/compose.hardened.yaml`) for
unprivileged, read-only, network-disabled container isolation, noting that
public fixtures and withheld checks still reside in this public checkout.

### Canonical-reference qualification (experimental)

The original audit had **90 synthetic reference checks and 449 imported
stub-only checks**. A separate qualification pass executed every visible and
withheld check independently on a clean work copy, against both the starter
and the original canonical reference recovered from cached public Arrow
snapshots. No benchmark fixture or oracle was changed to improve these results.

| Collection | Reference validated | Total |
| --- | ---: | ---: |
| HumanEval | 164 | 164 |
| MBPP | 176 | 200 |
| ClassEval | 85 | 85 |
| Synthetic | 90 | 90 |
| **Total** | **515** | **539** |

All 24 unqualified tasks belong to MBPP: withheld checks on canonical
solutions failed with 11 TypeErrors, 10 AssertionErrors, 2 NameErrors and
1 IndexError. This points to reference/check incompatibility in the imported
snapshot; it is not evidence that candidate agents fail. The [qualification
report](results/reference-qualification.json) freezes per-task outcomes,
fixture and reference digests, public dataset identities, cache revision
hints, Arrow file digests and failure classes. No reference solution or raw
checker output is published. See NOTICE for upstream licenses.

Use the same frozen corpus with a qualified-reference gate, not a silently
altered denominator. Only 297/311 dev, 113/115 validation and 105/113 test
tasks qualify (289, 111 and 105 independent groups). For example:

```sh
# Supply paths to the exact cached public Arrow snapshots in the report.
uv run --python 3.13 --with pyarrow python tools/qualify_corpus.py \
  --humaneval /path/to/openai_humaneval-test.arrow \
  --mbpp /path/to/mbpp-test.arrow --class-eval /path/to/class_eval-test.arrow \
  --require-reference --out /tmp/reference-qualification.json
# Expected exit 1: 24 failed canonical references remain quarantined.
uv run --python 3.13 --with-requirements requirements.txt bash tools/smoke_qualified.sh
```

Add `-T qualification=results/reference-qualification.json` to the
manifest-selected suite to evaluate only reference-validated cases. Both
arms must use an identical qualification report and selected split; mismatched
reports, missing tasks, drift and fabricated statuses without check evidence are
rejected. Keep raw task-weighted and group-weighted estimates distinct. The comparator checks scored IDs, epoch coverage and counts against Inspect’s declared evaluation metadata, so two identically truncated logs are rejected. This is a structural consistency check, not log authentication. Current logs also commit an ordered check plan. The comparator rejects a score/verdict disagreement, a passing claim without every visible and withheld check, a failed claim without a stopping failed check, and an unsupported timeout claim. Earlier Inspect logs lacking check-plan metadata must be rerun; pinned historical recorded model traces and qualification artifacts are unchanged.
The qualification is fixture consistency, not full semantic oracle correctness,
privacy, or model-training decontamination.

For evaluator-owned references, `qualify_corpus.py --reference-bundle` accepts
a local JSON mapping from task ID to fixture SHA-256 and `solution_py`. The
corpus, bundle and aggregate-only output must be outside the public checkout;
the report is created with restrictive permissions and no task-level records.
The external input interface does not yet provide a private evaluation
execution environment, and must not be used with untrusted code.

Before presenting this as a general capability benchmark, create genuinely
evaluator-private, freshly authored cases, group by semantic family, freeze
baselines, and separate verifier execution from the worker sandbox on those
private tasks (the Wave 4 `-T sandbox=hardened-docker` profile isolates workers
in a non-root, read-only, network-disabled container, while public tasks and
withheld checks still live in this public checkout).
Repeat paired model/harness experiments on that corpus and report uncertainty,
actual usage, missing attempts, and negative results. The archived replays
remain historical experimental evidence only.

Code uses Apache-2.0. See [NOTICE](NOTICE) for dataset licenses.
