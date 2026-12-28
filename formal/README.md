# Formal models

Bounded TLA+ models (checked with TLC) and bare-core Lean 4 proofs of OutcomeRouter's settlement, escrow, isolation, clarification, and pricing contracts. These verify the protocol designs and pricing laws; runtime enforcement is tested separately in `dramdass/outcomerouter`.

## Settlement model (`Settlement.tla`)

`Settlement.tla` models how OutcomeRouter settles a single versioned task.

Invariants checked with the guard on (`SettlementGuard.cfg`):

- `NoPayWithoutPass`: no payment unless every check passed, withheld checks included.
- `ApprovalBindsToVersion`: no payment on an approval of an older contract version.
- `SettleAtMostOnce`: at most one settlement.

`SettlementNoGuard.cfg` turns the version-binding guard off; TLC then finds a counterexample: approve v1, edit to v2, settle on the v1 approval. Results: [`results.txt`](results.txt).

## Concurrent settlement, escrow, secret veto & isolation (`SettlementEscrow.tla`)

`SettlementEscrow.tla` extends the settlement contract across concurrent runs (`Runs = {1, 2}`), version-pinned snapshots taken before preflight, exact integer-cent budget reservations, mandatory secret-leak veto before ledger commit and delivery, read-only `{spec_dir}` check isolation, and fenced human-queue transitions (`none -> open -> claimed -> submitted/withdrawn -> closed`).

Safety invariants (`Safety`) and temporal liveness (`Liveness_ReservationsFinalize`) verified deadlock-free over 17,846 distinct reachable states:

- `R1_SecretVetoBeforeCommit`: no secret-leaking result is ever settled, paid, or delivered.
- `R1_SettleAtMostOnce`: at most one settlement per run; delivery implies committed settlement.
- `R2_HumanFencedNoPayOnWithdraw`: a human worker is never paid after withdrawing, timing out, or losing a race before submitting.
- `R4_DailyBudgetNeverBreached`: `spent + SumHeld(Runs) <= DailyLimit` across concurrent runs and Priority races.
- `R5_SpecDirAlwaysReadOnly`: Check 1 cannot mutate `{spec_dir}` for Check 2.
- `Liveness_ReservationsFinalize`: under weak fairness, every reserved run eventually settles, vetoes, or aborts and releases its held budget.

`SettlementEscrowNoGuard.tla` drops the pre-commit secret-veto and atomic reservation guards; TLC rejects it in 5 steps.

## Pricing, payout conservation & observability proofs (`OutcomeRouterPricing.lean`)

Bare-core Lean 4 (`0 sorry`, `0` warnings, zero Mathlib imports, 42 theorems):

- **Exact-cent team payouts & human hourly floor (`payout_conserved_exact`, `naive_round_breaks_conservation`, `human_floor_enforced`, `zero_agent_timeout_bypasses_legacy_floor`)**: largest-remainder Hamilton integer-cent splitting conserves exact winning bid cents, refuting `round(pay * share, 2)`, and enforces the `$30/hr` floor over effective timeout.
- **Unified mixed-mode ordering & partial-reuse escalation (`unified_order_optimal`, `legacy_c_over_p_suboptimal_on_pass`, `escalation_ratio_optimal_tiers`, `sub_frontier_escalation_impossible`)**: ordering attempts by `e_i / p_i` minimizes expected spend across any mix of `on-pass` and `per-attempt` agents; exact competitive ratio frontier `(1 + sqrt(A/B))^2` yields `4x` for `per-attempt`, `9/4` at `1/4` overhead, `16/9` at `1/9` overhead, and `1x` for pure `on-pass`.
- **Router observability & horizon-free probing (`silent_router_linear_regret`, `anytime_triangular_probe_factor_two`, `fixed_periodic_probe_fails_factor_two`)**: blind exploitation suffers linear regret after a shift; triangular probe dates (`1, 3, 6, 10, ...`) achieve exact factor-2 regret against a horizon-aware oracle.
- **Priority race cost floor, ski-rental fencing, idempotency & cancellable escrow (`priority_cost_exceeds_standard`, `standard_price_loses_on_priority`, `hedge_ski_rental_optimal`, `settlement_idempotent_and_fenced`, `escrow_conservation_preserved`, `boolean_checker_fails_cancellable_budget`)**.

## Clarification model (`Clarification.tla`)

`Clarification.tla` models late or replayed evidence across tenants and revisions (`Clarification.cfg`).

Invariants checked with all guards on (`CheckScope`, `CheckRevision`, `CheckOnce`):

- `ScopeAtCommit`: committed evidence matches the target tenant scope.
- `RevisionAtCommit`: committed evidence matches the tenant's current revision.
- `AtMostOnce`: each tenant/operation effect executes at most once.

`check_clarification.py` verifies all three invariants hold with all guards enabled and confirms that disabling each guard individually yields a TLC counterexample violating its corresponding invariant.

## Run

Requires Java 11+ and [tla2tools.jar](https://github.com/tlaplus/tlaplus/releases) for TLA+ models, and Lean 4 (pinned in [`lean-toolchain`](lean-toolchain)) for `OutcomeRouterPricing.lean`:

```sh
python3 check_settlement.py tla2tools.jar
python3 check_escrow.py tla2tools.jar
python3 check_clarification.py tla2tools.jar
python3 check_lean.py
lean OutcomeRouterPricing.lean
```
