# Formal models

Bounded TLA+ models of OutcomeRouter's settlement and clarification contracts, checked with TLC. These are models of the designs, not proofs about a running service.

## Settlement model (`Settlement.tla`)

`Settlement.tla` models how OutcomeRouter settles a task.

Invariants checked with the guard on (`SettlementGuard.cfg`):

- `NoPayWithoutPass`: no payment unless every check passed, withheld checks included.
- `ApprovalBindsToVersion`: no payment on an approval of an older contract version.
- `SettleAtMostOnce`: at most one settlement.

`SettlementNoGuard.cfg` turns the version-binding guard off; TLC then finds a counterexample: approve v1, edit to v2, settle on the v1 approval. Not modelled: disputes, priority races, budgets and per-attempt pay. Results: [`results.txt`](results.txt).

## Clarification model (`Clarification.tla`)

`Clarification.tla` models late or replayed evidence across tenants and revisions (`Clarification.cfg`).

Invariants checked with all guards on (`CheckScope`, `CheckRevision`, `CheckOnce`):

- `ScopeAtCommit`: committed evidence matches the target tenant scope.
- `RevisionAtCommit`: committed evidence matches the tenant's current revision.
- `AtMostOnce`: each tenant/operation effect executes at most once.

`check_clarification.py` verifies all three invariants hold with all guards enabled and confirms that disabling each guard individually yields a TLC counterexample violating its corresponding invariant.

## Run

Requires Java 11+ and [tla2tools.jar](https://github.com/tlaplus/tlaplus/releases):

```sh
python3 check_settlement.py tla2tools.jar
python3 check_clarification.py tla2tools.jar
```

Or invoke TLC directly:

```sh
java -cp tla2tools.jar tlc2.TLC -deadlock -config SettlementGuard.cfg Settlement.tla
java -cp tla2tools.jar tlc2.TLC -deadlock -config SettlementNoGuard.cfg Settlement.tla
java -cp tla2tools.jar tlc2.TLC -deadlock -config Clarification.cfg Clarification.tla
```
