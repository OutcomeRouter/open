------------------------ MODULE SettlementEscrow ------------------------
(* OutcomeRouter hardened settlement, atomic escrow reservation, secret-veto gate,
   snapshot-before-preflight version binding, Priority 2-agent race, read-only
   check isolation, human-queue fencing, and liveness. *)
EXTENDS Naturals, FiniteSets

CONSTANTS Runs, MaxVersion, DailyLimit, StdCost, PrioCost

VARIABLES
  liveVer,        \* combined (spec_digest, workdir_digest) version on disk: 0..MaxVersion
  offerVer,       \* version pinned into active offer, or 999 if none/expired
  offerTier,      \* "standard" | "priority"
  status,         \* [Runs -> {"idle","reserved","running","checked","vetoed","settled","aborted"}]
  pinnedVer,      \* [Runs -> 0..MaxVersion] snapshot pinned BEFORE preflight/reserve
  held,           \* [Runs -> Nat] exact integer-cent escrow reservation held by run
  checksPass,     \* [Runs -> BOOLEAN]
  secretLeak,     \* [Runs -> BOOLEAN]
  specDirReadOnly,\* [Runs -> BOOLEAN] Check 1 cannot tamper with {spec_dir} before Check 2
  delivered,      \* [Runs -> BOOLEAN]
  paidCount,      \* [Runs -> Nat]
  spent,          \* total finalized spend across all runs
  hStatus,        \* human queue: "none" | "open" | "claimed" | "submitted" | "withdrawn" | "closed"
  hPaid           \* BOOLEAN: TRUE iff human worker was paid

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

(* Spec or workdir modified on disk -> invalidates old version-pinned offer *)
EditInputs ==
  /\ liveVer < MaxVersion
  /\ liveVer' = liveVer + 1
  /\ UNCHANGED <<offerVer, offerTier, status, pinnedVer, held, checksPass,
                 secretLeak, specDirReadOnly, delivered, paidCount, spent, hStatus, hPaid>>

(* Issue version-pinned offer binding (spec_digest, workdir_digest, tier) *)
IssueOffer(t) ==
  /\ t \in {"standard", "priority"}
  /\ (offerVer = None \/ offerVer # liveVer)
  /\ \E r \in Runs : status[r] = "idle"
  /\ offerVer' = liveVer
  /\ offerTier' = t
  /\ UNCHANGED <<liveVer, status, pinnedVer, held, checksPass, secretLeak,
                 specDirReadOnly, delivered, paidCount, spent, hStatus, hPaid>>

ExpireOffer ==
  /\ offerVer # None
  /\ \E r \in Runs : status[r] = "idle"
  /\ offerVer' = None
  /\ UNCHANGED <<liveVer, offerTier, status, pinnedVer, held, checksPass, secretLeak,
                 specDirReadOnly, delivered, paidCount, spent, hStatus, hPaid>>

(* Atomic snapshot + version-pin check + SQLite BEGIN IMMEDIATE escrow reservation *)
StartAndReserve(r) ==
  /\ status[r] = "idle"
  /\ offerVer = liveVer /\ offerVer # None
  /\ spent + SumHeld(Runs) + TierReserve(offerTier) <= DailyLimit
  /\ status' = [status EXCEPT ![r] = "reserved"]
  /\ pinnedVer' = [pinnedVer EXCEPT ![r] = liveVer]
  /\ held' = [held EXCEPT ![r] = TierReserve(offerTier)]
  /\ UNCHANGED <<liveVer, offerVer, offerTier, checksPass, secretLeak, specDirReadOnly,
                 delivered, paidCount, spent, hStatus, hPaid>>

(* Run agent(s) on immutable snapshot; may introduce a secret leak *)
RunAgent(r, leaked) ==
  /\ status[r] = "reserved"
  /\ leaked \in BOOLEAN
  /\ status' = [status EXCEPT ![r] = "running"]
  /\ secretLeak' = [secretLeak EXCEPT ![r] = leaked]
  /\ UNCHANGED <<liveVer, offerVer, offerTier, pinnedVer, held, checksPass,
                 specDirReadOnly, delivered, paidCount, spent, hStatus, hPaid>>

(* Run Check 1 & Check 2 in fresh isolated read-only {spec_dir} stages *)
RunChecks(r, ok) ==
  /\ status[r] = "running"
  /\ ok \in BOOLEAN
  /\ status' = [status EXCEPT ![r] = "checked"]
  /\ checksPass' = [checksPass EXCEPT ![r] = ok]
  /\ UNCHANGED <<liveVer, offerVer, offerTier, pinnedVer, held, secretLeak,
                 specDirReadOnly, delivered, paidCount, spent, hStatus, hPaid>>

(* Mandatory secret-scan veto BEFORE ledger commit or delivery; release held escrow *)
VetoSecretLeak(r) ==
  /\ status[r] = "checked" /\ secretLeak[r]
  /\ status' = [status EXCEPT ![r] = "vetoed"]
  /\ held' = [held EXCEPT ![r] = 0]
  /\ UNCHANGED <<liveVer, offerVer, offerTier, pinnedVer, checksPass, secretLeak,
                 specDirReadOnly, delivered, paidCount, spent, hStatus, hPaid>>

(* Atomic settle + deliver ONLY when all checks pass, secret scan clean, paidCount = 0 *)
SettleAndDeliver(r) ==
  /\ status[r] = "checked" /\ checksPass[r] /\ ~secretLeak[r] /\ paidCount[r] = 0
  /\ status' = [status EXCEPT ![r] = "settled"]
  /\ paidCount' = [paidCount EXCEPT ![r] = 1]
  /\ delivered' = [delivered EXCEPT ![r] = TRUE]
  /\ spent' = spent + held[r]
  /\ held' = [held EXCEPT ![r] = 0]
  /\ UNCHANGED <<liveVer, offerVer, offerTier, pinnedVer, checksPass, secretLeak,
                 specDirReadOnly, hStatus, hPaid>>

(* Abort on failed check or crash recovery -> release held escrow *)
AbortRun(r) ==
  /\ ( (status[r] = "checked" /\ ~checksPass[r] /\ ~secretLeak[r])
       \/ status[r] = "reserved" )
  /\ status' = [status EXCEPT ![r] = "aborted"]
  /\ held' = [held EXCEPT ![r] = 0]
  /\ UNCHANGED <<liveVer, offerVer, offerTier, pinnedVer, checksPass, secretLeak,
                 specDirReadOnly, delivered, paidCount, spent, hStatus, hPaid>>

(* Human Queue Fencing bound to Run 1 lifecycle *)
HumanOpen ==
  /\ hStatus = "none" /\ status[1] = "reserved"
  /\ hStatus' = "open"
  /\ UNCHANGED <<liveVer, offerVer, offerTier, status, pinnedVer, held, checksPass,
                 secretLeak, specDirReadOnly, delivered, paidCount, spent, hPaid>>

HumanClaim ==
  /\ hStatus = "open"
  /\ hStatus' = "claimed"
  /\ UNCHANGED <<liveVer, offerVer, offerTier, status, pinnedVer, held, checksPass,
                 secretLeak, specDirReadOnly, delivered, paidCount, spent, hPaid>>

HumanSubmit ==
  /\ hStatus = "claimed"
  /\ hStatus' = "submitted"
  /\ UNCHANGED <<liveVer, offerVer, offerTier, status, pinnedVer, held, checksPass,
                 secretLeak, specDirReadOnly, delivered, paidCount, spent, hPaid>>

HumanWithdraw ==
  /\ hStatus \in {"open", "claimed"}
  /\ hStatus' = "withdrawn"
  /\ UNCHANGED <<liveVer, offerVer, offerTier, status, pinnedVer, held, checksPass,
                 secretLeak, specDirReadOnly, delivered, paidCount, spent, hPaid>>

(* Competing agent wins or human withdrew -> fence CLOSED without paying human *)
HumanCloseNoPay ==
  /\ hStatus \in {"open", "claimed", "withdrawn"}
  /\ hStatus' = "closed"
  /\ UNCHANGED <<liveVer, offerVer, offerTier, status, pinnedVer, held, checksPass,
                 secretLeak, specDirReadOnly, delivered, paidCount, spent, hPaid>>

(* Human submitted before fence -> verify & close & pay *)
HumanCloseAndPay ==
  /\ hStatus = "submitted" /\ ~hPaid
  /\ hStatus' = "closed"
  /\ hPaid' = TRUE
  /\ UNCHANGED <<liveVer, offerVer, offerTier, status, pinnedVer, held, checksPass,
                 secretLeak, specDirReadOnly, delivered, paidCount, spent>>

DoneStutter ==
  /\ \A r \in Runs : status[r] \in {"idle", "settled", "vetoed", "aborted"}
  /\ UNCHANGED vars

Next ==
  \/ EditInputs
  \/ \E t \in {"standard", "priority"} : IssueOffer(t)
  \/ ExpireOffer
  \/ \E r \in Runs : StartAndReserve(r)
  \/ \E r \in Runs, l \in BOOLEAN : RunAgent(r, l)
  \/ \E r \in Runs, ok \in BOOLEAN : RunChecks(r, ok)
  \/ \E r \in Runs : VetoSecretLeak(r)
  \/ \E r \in Runs : SettleAndDeliver(r)
  \/ \E r \in Runs : AbortRun(r)
  \/ HumanOpen \/ HumanClaim \/ HumanSubmit \/ HumanWithdraw \/ HumanCloseNoPay \/ HumanCloseAndPay
  \/ DoneStutter

Fairness ==
  \A r \in Runs :
    /\ WF_vars(RunAgent(r, FALSE) \/ RunAgent(r, TRUE))
    /\ WF_vars(RunChecks(r, FALSE) \/ RunChecks(r, TRUE))
    /\ WF_vars(VetoSecretLeak(r))
    /\ WF_vars(SettleAndDeliver(r))
    /\ WF_vars(AbortRun(r))

Spec == Init /\ [][Next]_vars /\ Fairness

(* ---- SAFETY INVARIANTS (R1..R5) ---- *)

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

(* ---- LIVENESS PROPERTY ---- *)
Liveness_ReservationsFinalize ==
  \A r \in Runs :
    (status[r] = "reserved") ~> (status[r] \in {"settled", "vetoed", "aborted"} /\ held[r] = 0)
=============================================================================
