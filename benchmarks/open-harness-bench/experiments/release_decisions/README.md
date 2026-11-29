# Do layer tests improve release decisions?

The study asks whether testing individual harness changes reduces bad release decisions at a fixed evaluation budget. A higher average score can hide failures on cases that used to pass. Blocking every observed regression can also hold good changes when model sampling varies.

## Retrospective pilot

The score-only rule compares completion totals. The paired rule also checks whether the candidate loses any case the incumbent passed. In the archived exchange runs, binding a receipt skill raised the development score from 2/8 to 5/8 and broke one previously passing episode. The score-only rule promoted it and the paired rule blocked it. Reserved lost-acknowledgement episodes tied at 2/4, with two earlier successes lost and two failures recovered. Both rules promoted an AcmeCorp change that moved the approval check to handoff. An edit after handoff exposed four incorrect decisions on the reserved cases. [Pilot input builder](../../tools/release_decision_pilot.py)

The three proposals include the same AcmeCorp comparison in both directions. Under a contract that protects every prior success, score-only had two false promotions and the paired rule had one. Under a completion-count contract, both had one false promotion and the paired rule also blocked the tied exchange release. We selected these comparisons after seeing the outcomes. [Preserve-successes report](../../results/release-decision-pilot.json) · [Completion-count report](../../results/release-decision-pilot-completion-contract.json)

In an A/A run, both rules blocked one of eight comparisons when the Qwen3-1.7B harness stayed fixed and the sampling seeds changed. The comparisons reused the same six simulator cases. [Sampling control](../../results/release-sampling-control.json)

## Prospective study

1. **Select release proposals.** Use real proposed changes where possible and record how each was chosen. Include model upgrades, optimizer-proposed edits, and worker or sandbox changes. Include rejected proposals and clean releases. A release proposal is the unit of analysis. Group proposals that share a workflow, incident, or original task family when estimating uncertainty. Use calibration to choose the minimum meaningful effect, decision budget, and sample size before opening the prospective release set.
2. **Reserve the evaluation cases.** Assign cases by incident family before running candidates. Publish a commitment to the case and verifier revisions and record the candidate and incumbent revisions. Keep reserved cases and outcomes with a separate evaluator through decision freeze. Repeats with different seeds on the same case measure sampling variation.
3. **Freeze decisions under a common rollout budget.** Run the same incumbent and candidate on matching development cases. Compare a score-only rule, a rule using a predeclared non-inferiority margin and paired uncertainty, a cohort rule, a trace reviewer with a fixed review budget, and a layer intervention rule. Give the other arms the rollout budget used for any additional layer interventions. Record decisions before running reserved cases. Run unchanged candidates as A/A controls to measure blocks caused by sampling alone.
4. **Judge the outcome.** Use the workflow's reserved verifier and release contract to decide whether the candidate should ship. Make the contract state which regressions are material. For example, an independent approval ledger can check authorization at apply time. Report false promotions and unnecessary blocks together, with paired uncertainty intervals clustered by incident family. Report missing or unusable evidence and cost, including failed attempts.
5. **Test the claim.** The paired rule needs to prevent harmful promotions without routinely blocking good changes. If predeclared cohorts explain the gain, they are the simpler result. Measure where new faults fool all rules.

The runner currently freezes and scores the basic aggregate and paired rules. It accepts a separate oracle file for prospective scoring and checks that the file refers to the same held-out evidence. The study still needs reserved release incidents and the stronger comparators above. [Freeze and score CLI](../../tools/release_decision_study.py)

## Related work

Harness-Bench compares harness configurations under common tasks and budgets. EVOHARNESSBENCH measures capability retention as harnesses evolve. Meta-Harness searches for better harness implementations. The study here compares release decisions for the same proposed changes against reserved outcomes. [Harness-Bench](https://arxiv.org/abs/2605.27922) · [EVOHARNESSBENCH](https://arxiv.org/abs/2609.04280) · [Meta-Harness](https://arxiv.org/abs/2603.28052)
