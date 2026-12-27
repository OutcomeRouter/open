------------------------ MODULE SettlementEscrowNoGuard ------------------------
(* Naive model matching OutcomeRouter HEAD 090b9f6 BEFORE hardening,
   sharing the EXACT same state schema and Safety invariants as
   outcomerouter_settlement.tla:
   1. Commits ledger & sets paidCount=1 BEFORE guard.new_secrets veto!
   2. Split preflight check without escrow reservation lets concurrent runs
      breach DailyLimit!
   3. Writable {spec_dir} lets Check 1 tamper with Check 2! *)
EXTENDS Naturals, FiniteSets

CONSTANTS Runs, MaxVersion, DailyLimit, StdCost, PrioCost

VARIABLES
  liveVer, offerVer, offerTier, status, pinnedVer, held, checksPass,
  secretLeak, specDirReadOnly, delivered, paidCount, spent, hStatus, hPaid

vars == <<liveVer, offerVer, offerTier, status, pinnedVer, held, checksPass,
          secretLeak, specDirReadOnly, delivered, paidCount, spent, hStatus, hPaid>>

None == 999

RECURSIVE SumHeld(_)
SumHeld(S) == IF S = {} THEN 0
              ELSE LET r == CHOOSE x \in S : TRUE
                   IN held[r] + SumHeld(S \ {r})

TierReserve(t) == IF t = "priority" THEN PrioCost ELSE StdCost

Init ==
  /\ liveVer = 0
  /\ offerVer = None
  /\ offerTier = "standard"
  /\ status = [r \in Runs |-> "idle"]
  /\ pinnedVer = [r \in Runs |-> 0]
  /\ held = [r \in Runs |-> 0]
  /\ checksPass = [r \in Runs |-> FALSE]
  /\ secretLeak = [r \in Runs |-> FALSE]
  /\ specDirReadOnly = [r \in Runs |-> TRUE]
  /\ delivered = [r \in Runs |-> FALSE]
  /\ paidCount = [r \in Runs |-> 0]
  /\ spent = 0
  /\ hStatus = "none"
  /\ hPaid = FALSE

IssueOffer(t) ==
  /\ t \in {"standard", "priority"}
  /\ offerVer = None
  /\ offerVer' = liveVer
  /\ offerTier' = t
  /\ UNCHANGED <<liveVer, status, pinnedVer, held, checksPass, secretLeak,
                 specDirReadOnly, delivered, paidCount, spent, hStatus, hPaid>>

(* BUG: checks `spent <= DailyLimit` without reserving held budget! *)
StartUnreserved(r) ==
  /\ status[r] = "idle" /\ offerVer # None
  /\ spent + TierReserve(offerTier) <= DailyLimit
  /\ status' = [status EXCEPT ![r] = "reserved"]
  /\ pinnedVer' = [pinnedVer EXCEPT ![r] = liveVer]
  /\ UNCHANGED <<liveVer, offerVer, offerTier, held, checksPass, secretLeak,
                 specDirReadOnly, delivered, paidCount, spent, hStatus, hPaid>>

RunAgent(r, leaked) ==
  /\ status[r] = "reserved" /\ leaked \in BOOLEAN
  /\ status' = [status EXCEPT ![r] = "running"]
  /\ secretLeak' = [secretLeak EXCEPT ![r] = leaked]
  /\ UNCHANGED <<liveVer, offerVer, offerTier, pinnedVer, held, checksPass,
                 specDirReadOnly, delivered, paidCount, spent, hStatus, hPaid>>

(* BUG: commits ledger & delivers BEFORE guard.new_secrets veto! *)
CommitBeforeSecretScan(r) ==
  /\ status[r] = "running" /\ paidCount[r] = 0
  /\ status' = [status EXCEPT ![r] = "settled"]
  /\ checksPass' = [checksPass EXCEPT ![r] = TRUE]
  /\ paidCount' = [paidCount EXCEPT ![r] = 1]
  /\ delivered' = [delivered EXCEPT ![r] = TRUE]
  /\ spent' = spent + TierReserve(offerTier)
  /\ UNCHANGED <<liveVer, offerVer, offerTier, pinnedVer, held, secretLeak,
                 specDirReadOnly, hStatus, hPaid>>

Next ==
  \/ \E t \in {"standard", "priority"} : IssueOffer(t)
  \/ \E r \in Runs : StartUnreserved(r)
  \/ \E r \in Runs, l \in BOOLEAN : RunAgent(r, l)
  \/ \E r \in Runs : CommitBeforeSecretScan(r)
  \/ UNCHANGED vars

Spec == Init /\ [][Next]_vars

(* ---- IDENTICAL SAFETY INVARIANTS AS outcomerouter_settlement.tla ---- *)

R1_SecretVetoBeforeCommit ==
  \A r \in Runs : secretLeak[r] => (paidCount[r] = 0 /\ ~delivered[r] /\ status[r] # "settled")

R1_SettleAtMostOnce ==
  \A r \in Runs : paidCount[r] <= 1 /\ (delivered[r] => status[r] = "settled")

R1_NoPayWithoutChecks ==
  \A r \in Runs : paidCount[r] > 0 => (checksPass[r] /\ ~secretLeak[r])

R2_HumanFencedNoPayOnWithdraw ==
  hPaid => (hStatus = "closed")

R4_DailyBudgetNeverBreached ==
  spent + SumHeld(Runs) <= DailyLimit

R5_SpecDirAlwaysReadOnly ==
  \A r \in Runs : specDirReadOnly[r]

Safety ==
  /\ R1_SecretVetoBeforeCommit
  /\ R1_SettleAtMostOnce
  /\ R1_NoPayWithoutChecks
  /\ R2_HumanFencedNoPayOnWithdraw
  /\ R4_DailyBudgetNeverBreached
  /\ R5_SpecDirAlwaysReadOnly
=============================================================================
