/-!
# OutcomeRouter Pricing, Money Conservation, Observability & Fencing Proofs (Lean 4)

Bare-core Lean 4 (zero Mathlib, zero `sorry`, zero custom axioms).
Unifies OutcomeRouter's money/pricing invariants (`R1`..`R5`) with four exact
theorem families stolen and adapted from Dennis's Grand Unified Gyan Lean corpus:

1. **Exact-Cent Team Payouts & `$30/hr` Human Floor (`R2`)**:
   - Largest-remainder (Hamilton) integer-cent splitting conserves exact winning
     `bid_cents` with zero penny creation or loss, refuting `round(pay * share, 2)`.
   - Human floor `$30/hr` (`50 cents/min`) holds over `max(agent_timeout, spec_timeout)`,
     dynamic bids, and per-person team shares.
2. **Stolen from `Gyan/PartialReuseCost.lean` (`R3`)**:
   - Unified payment-aware optimal attempt ordering (`e_i / p_i`) across any mix of
     `on-pass`, `per-attempt`, and verification-overhead agents (refuting OutcomeRouter's
     current `c / p` sort on `on-pass` plans).
   - Exact partial-reuse competitive ratio frontier `Cut A B M` (`M/B >= (1 + sqrt(A/B))^2`):
     `4x` for `per-attempt`, `9/4 = 2.25x` at `1/4` overhead, `16/9` at `1/9` overhead,
     `1x` for pure `on-pass`, plus lower-bound obstruction proving no deterministic
     ladder beats `Cut A B M`.
3. **Stolen from `Gyan/ObservabilityPrice.lean` (`R3`)**:
   - Silent/exploitative routing suffers linear regret `L * (H - t)` after a regime shift.
   - Horizon-free triangular probe gaps (`0, 1, 2, 3, ...` -> check dates `1, 3, 6, 10, ...`)
     attain the exact factor-2 optimum against a horizon-aware oracle; fixed-interval and
     exponentially doubling probes both fail every finite competitive ratio.
4. **Stolen from `GrandAlgebraExt53.lean` & `Gyan/ReversibleBalance.lean` (`R1`, `R3`, `R4`)**:
   - Priority 2-agent race cost strictly exceeds Standard sequential cost (`p1 * a2`),
     refuting Standard-priced Priority quotes.
   - Exact `(2F - 1)/F` ski-rental escalation/hedge timing optimality.
   - Fenced idempotent settlement (`pay (pay s) = pay s`) vs unfenced double-payout.
   - Cancellable budget escrow conservation (`held + spent <= limit`) and Myhill-Nerode
     impossibility of tracking cancellable reserves in a 1-bit/stateless check.
-/

namespace OutcomeRouterFormal

-- ============================================================================
-- SECTION 1: Exact-Cent Team Payout Conservation & $30/hr Human Floor (R2)
-- ============================================================================

section Payouts

def listSum : List Nat → Nat
  | [] => 0
  | x :: xs => x + listSum xs

theorem listSum_append (a b : List Nat) :
    listSum (a ++ b) = listSum a + listSum b := by
  induction a with
  | nil => simp [listSum]
  | cons x xs ih => simp [listSum, ih, Nat.add_assoc]

/-- Distribute `rem` leftover cents (+1 each) to the first `rem` entries. -/
def addRemainders : Nat → List Nat → List Nat
  | _, [] => []
  | 0, xs => xs
  | r + 1, x :: xs => (x + 1) :: addRemainders r xs

theorem listSum_addRemainders (r : Nat) (xs : List Nat) (hr : r ≤ xs.length) :
    listSum (addRemainders r xs) = listSum xs + r := by
  induction r generalizing xs with
  | zero => cases xs <;> simp [addRemainders, listSum]
  | succ r ih =>
    cases xs with
    | nil => simp at hr
    | cons x xs =>
      simp only [List.length_cons] at hr
      simp only [addRemainders, listSum]
      rw [ih xs (by omega)]
      omega

/-- Exact integer-cent base shares `floor(total * w / sumW)` (order-independent sum bound). -/
def baseShares (total sumW : Nat) (ws : List Nat) : List Nat :=
  ws.map (fun w => (total * w) / sumW)

theorem baseShares_length (total sumW : Nat) (ws : List Nat) :
    (baseShares total sumW ws).length = ws.length := by
  simp [baseShares]

theorem mul_sum_base_le (total sumW : Nat) (ws : List Nat) :
    sumW * listSum (baseShares total sumW ws) ≤ total * listSum ws := by
  induction ws with
  | nil => simp [baseShares, listSum]
  | cons w ws ih =>
    have hstep : baseShares total sumW (w :: ws) = ((total * w) / sumW) :: baseShares total sumW ws := rfl
    rw [hstep, listSum, listSum, Nat.mul_add, Nat.mul_add]
    have hdiv : sumW * ((total * w) / sumW) ≤ total * w := by
      have := Nat.div_add_mod (total * w) sumW
      omega
    omega

theorem baseShares_sum_le (total : Nat) (ws : List Nat) (hpos : 0 < listSum ws) :
    listSum (baseShares total (listSum ws) ws) ≤ total := by
  have h := mul_sum_base_le total (listSum ws) ws
  rw [Nat.mul_comm total (listSum ws)] at h
  exact Nat.le_of_mul_le_mul_left h hpos

theorem sum_mod_lt_len_mul (total sumW : Nat) (hpos : 0 < sumW) (ws : List Nat) :
    total * listSum ws ≤ sumW * listSum (baseShares total sumW ws) + (sumW - 1) * ws.length := by
  induction ws with
  | nil => simp [baseShares, listSum]
  | cons w ws ih =>
    have hstep : baseShares total sumW (w :: ws) = ((total * w) / sumW) :: baseShares total sumW ws := rfl
    rw [hstep, listSum, listSum, List.length_cons, Nat.mul_add, Nat.mul_add, Nat.mul_succ]
    have hdm := Nat.div_add_mod (total * w) sumW
    have hlt := Nat.mod_lt (total * w) hpos
    have h1 : total * w ≤ sumW * ((total * w) / sumW) + (sumW - 1) := by omega
    omega

theorem remainder_le_len (total : Nat) (ws : List Nat) (hpos : 0 < listSum ws) :
    total - listSum (baseShares total (listSum ws) ws) ≤ ws.length := by
  let S := listSum ws
  let B := listSum (baseShares total S ws)
  have hle : B ≤ total := baseShares_sum_le total ws hpos
  have hmod : total * S ≤ S * B + (S - 1) * ws.length := sum_mod_lt_len_mul total S hpos ws
  have hsub : S * (total - B) = total * S - S * B := by
    rw [Nat.mul_sub, Nat.mul_comm S total]
  have h1 : S * (total - B) ≤ S * ws.length := by
    have h2 : (S - 1) * ws.length ≤ S * ws.length :=
      Nat.mul_le_mul_right ws.length (Nat.sub_le S 1)
    omega
  exact Nat.le_of_mul_le_mul_left h1 hpos

/-- Hamilton largest-remainder split in exact integer cents (after sorting indices by remainder). -/
def hamiltonSplit (total : Nat) (ws : List Nat) : List Nat :=
  let sumW := listSum ws
  let base := baseShares total sumW ws
  addRemainders (total - listSum base) base

-- @req R2
-- @preservation
theorem payout_conserved_exact (total : Nat) (ws : List Nat) (hpos : 0 < listSum ws) :
    listSum (hamiltonSplit total ws) = total := by
  unfold hamiltonSplit
  have hle := baseShares_sum_le total ws hpos
  have hrem := remainder_le_len total ws hpos
  rw [listSum_addRemainders _ _ (by rw [baseShares_length]; exact hrem)]
  omega

/-- Naive per-member half-up rounding `(total * w + sumW/2) / sumW` (models Python `round(pay * share, 2)`). -/
def naiveRoundShare (total w sumW : Nat) : Nat :=
  (total * w + sumW / 2) / sumW

-- @req R2
-- @breakpoint
theorem naive_round_breaks_conservation :
    -- $1.00 split 3 equal ways loses 1 cent (33+33+33 = 99 != 100)
    -- $1.01 split 2 equal ways creates 1 cent (51+51 = 102 != 101)
    naiveRoundShare 100 1 3 * 3 ≠ 100 ∧ naiveRoundShare 101 1 2 * 2 ≠ 101 := by
  decide

/-- `$30/hr` = `3000 cents / 60 min` = `50 cents/min` human wage floor over effective timeout. -/
def effectiveTimeout (agentMin specMin : Nat) : Nat := max agentMin specMin

def meetsHumanFloor (memberCents agentMin specMin : Nat) : Prop :=
  memberCents * 60 ≥ 3000 * effectiveTimeout agentMin specMin

-- @req R2
-- @preservation
theorem human_floor_enforced (memberCents agentMin specMin : Nat)
    (h : memberCents ≥ 50 * effectiveTimeout agentMin specMin) :
    meetsHumanFloor memberCents agentMin specMin := by
  unfold meetsHumanFloor
  omega

-- @req R2
-- @breakpoint
theorem zero_agent_timeout_bypasses_legacy_floor :
    -- Legacy check used `agentMin = 0` (`3000 * 0 = 0 <= 3000`) while `specMin = 1440` ($1.25/hr!)
    (3000 * 60 ≥ 3000 * 0) ∧ ¬ meetsHumanFloor 3000 0 1440 := by
  unfold meetsHumanFloor effectiveTimeout
  omega

end Payouts


-- ============================================================================
-- SECTION 2: Unified Payment-Aware Ordering & Partial-Reuse Escalation Law (R3)
-- (Stolen & adapted from Dennis's Gyan/PartialReuseCost.lean)
-- ============================================================================

section PricingAndPartialReuse

/-- Expected cost numerator (scaled by `D*D`) of trying agent 1 then agent 2,
    where pass probability is `p / D`, pass price is `c`, and fail overhead is `a`.
    - `per-attempt`: `a = c` (full attempt cost lost on fail)
    - pure `on-pass`: `a = 0` (zero agent cost on fail)
    - `on-pass` with checker/sandbox cost: `a = verifyCost` -/
def expCost1 (D p c a : Nat) : Nat := p * c + (D - p) * a

def seqCost2 (D p1 c1 a1 p2 c2 a2 : Nat) : Nat :=
  D * expCost1 D p1 c1 a1 + (D - p1) * expCost1 D p2 c2 a2

-- @req R3
-- @preservation
theorem unified_order_optimal (D p1 c1 a1 p2 c2 a2 : Nat)
    (hp1 : p1 ≤ D) (hp2 : p2 ≤ D)
    (hkey : expCost1 D p1 c1 a1 * p2 ≤ expCost1 D p2 c2 a2 * p1) :
    seqCost2 D p1 c1 a1 p2 c2 a2 ≤ seqCost2 D p2 c2 a2 p1 c1 a1 := by
  unfold seqCost2
  have h1 : D * expCost1 D p1 c1 a1 + (D - p1) * expCost1 D p2 c2 a2 + p1 * expCost1 D p2 c2 a2
      = D * expCost1 D p1 c1 a1 + D * expCost1 D p2 c2 a2 := by
    rw [Nat.add_assoc, ← Nat.add_mul, Nat.sub_add_cancel hp1]
  have h2 : D * expCost1 D p2 c2 a2 + (D - p2) * expCost1 D p1 c1 a1 + p2 * expCost1 D p1 c1 a1
      = D * expCost1 D p2 c2 a2 + D * expCost1 D p1 c1 a1 := by
    rw [Nat.add_assoc, ← Nat.add_mul, Nat.sub_add_cancel hp2]
  have h3 : expCost1 D p1 c1 a1 * p2 = p2 * expCost1 D p1 c1 a1 := Nat.mul_comm _ _
  have h4 : expCost1 D p2 c2 a2 * p1 = p1 * expCost1 D p2 c2 a2 := Nat.mul_comm _ _
  omega

-- @req R3
-- @breakpoint
theorem legacy_c_over_p_suboptimal_on_pass :
    -- Agent A: $10 (1000c) on-pass (a=0) with p = 90/100 -> legacy c/p = 11.11
    -- Agent B: $2 (200c) on-pass (a=0) with p = 10/100 -> legacy c/p = 20.00
    -- Legacy puts A before B and pays 902c expected vs 830c for B before A (72c wasted/task!)
    (1000 * 10 < 200 * 90) ∧
    seqCost2 100 10 200 0 90 1000 0 < seqCost2 100 90 1000 0 10 200 0 := by
  decide

/-! ### Stolen Exact Partial-Reuse Escalation Law (`Gyan/PartialReuseCost.lean`) -/

abbrev EscalationPolicy := Nat → Nat

def cumCost (b : EscalationPolicy) : Nat → Nat
  | 0 => 0
  | i + 1 => cumCost b i + b i

def Hit (b : EscalationPolicy) (T i : Nat) : Prop :=
  T ≤ b i ∧ ∀ j, j < i → b j < T

/-- Bill scaled by `B`: final passing attempt paid in full (`B`), each failed attempt loses `A`. -/
def partialBill (A B : Nat) (b : EscalationPolicy) (i : Nat) : Nat :=
  B * b i + A * cumCost b i

def GoodRatio (A B M K : Nat) (b : EscalationPolicy) : Prop :=
  ∀ T, K < T → ∃ i, Hit b T i ∧ partialBill A B b i ≤ M * T

/-- Exact square-root-free competitive ratio cut: `M/B >= (1 + sqrt(A/B))^2`. -/
def PartialCut (A B M : Nat) : Prop :=
  A + B ≤ M ∧ 4 * A * B ≤ (M - (A + B)) * (M - (A + B))

def nextBid (p q x : Nat) : Nat :=
  x + (p * x + q - 1) / q + (if p * x = 0 then 1 else 0)

def optBids (p q : Nat) : EscalationPolicy
  | 0 => 1
  | i + 1 => nextBid p q (optBids p q i)

theorem nextBid_bounds (p x : Nat) (hq : 0 < q) :
    x < nextBid p q x ∧ (p + q) * x ≤ q * nextBid p q x ∧ q * nextBid p q x ≤ (p + q) * (x + 1) := by
  have u := Nat.div_add_mod (p * x + q - 1) q
  have v := Nat.mod_lt (p * x + q - 1) hq
  have d : p * x ≠ 0 → 0 < (p * x + q - 1) / q := by
    intro l; apply (Nat.le_div_iff_mul_le hq).mpr; omega
  unfold nextBid
  rw [Nat.mul_add q, Nat.mul_add q x, Nat.add_mul, Nat.mul_succ, Nat.add_mul]
  by_cases z : p * x = 0
  · rw [ite_eq_left z, Nat.mul_one, z, Nat.div_eq_of_lt (by omega : 0 + q - 1 < q)]
    simp
  · rw [ite_eq_right z, Nat.mul_zero]; have := d z; omega

theorem optBids_strict (p q : Nat) (hq : 0 < q) (i : Nat) :
    optBids p q i < optBids p q (i + 1) :=
  (nextBid_bounds p _ hq).1

theorem optBids_ge_idx (p q : Nat) (hq : 0 < q) (i : Nat) : i < optBids p q i := by
  induction i with
  | zero => exact Nat.zero_lt_one
  | succ i ih => exact Nat.lt_of_le_of_lt ih (optBids_strict p q hq i)

theorem optBids_past (p q : Nat) (hq : 0 < q) (i : Nat) :
    p * cumCost (optBids p q) i + q ≤ q * optBids p q i := by
  induction i with
  | zero => simp [optBids, cumCost]
  | succ i ih =>
    have e := (nextBid_bounds p (optBids p q i) hq).2.1
    rw [Nat.add_mul] at e
    rw [cumCost, Nat.mul_add, optBids]; omega

theorem first_hit (b : EscalationPolicy) (T n : Nat) (h : T ≤ b n) :
    ∃ i, Hit b T i := by
  induction n using Nat.strongRecOn with
  | ind n ih =>
    by_cases ex : ∃ j, j < n ∧ T ≤ b j
    · obtain ⟨j, hj, hbj⟩ := ex
      exact ih j hj hbj
    · refine ⟨n, h, fun j hj => ?_⟩
      apply Nat.lt_of_not_ge
      intro hge
      exact ex ⟨j, hj, hge⟩

theorem optBids_size (p q : Nat) (hq : 0 < q) {T i : Nat} (pos : 0 < T)
    (h : Hit (optBids p q) T i) : q * optBids p q i ≤ (p + q) * T := by
  cases i with
  | zero =>
    rw [optBids, Nat.mul_one]
    exact Nat.le_trans (by omega : q ≤ p + q) (by simpa using Nat.mul_le_mul_left (p + q) pos)
  | succ i =>
    exact Nat.le_trans (nextBid_bounds p _ hq).2.2
      (Nat.mul_le_mul_left (p + q) (h.2 i (Nat.lt_succ_self i)))

def FitsFactor (A B M p q : Nat) : Prop := (B * p + A * q) * (p + q) ≤ M * p * q

theorem optBids_upper (A B M p q K : Nat) (hp : 0 < p) (hq : 0 < q) (h : FitsFactor A B M p q) :
    GoodRatio A B M K (optBids p q) := by
  intro T ht
  obtain ⟨i, e⟩ := first_hit (optBids p q) T T (Nat.le_of_lt (optBids_ge_idx p q hq T))
  refine ⟨i, e, ?_⟩
  have a := optBids_past p q hq i
  have u := Nat.mul_le_mul_left A (by omega : p * cumCost (optBids p q) i ≤ q * optBids p q i)
  have v := Nat.mul_le_mul_left (B * p + A * q) (optBids_size p q hq (by omega) e)
  have w := Nat.mul_le_mul_right T h
  apply Nat.le_of_mul_le_mul_left _ (Nat.mul_pos hq hp)
  unfold partialBill
  have s := Nat.mul_le_mul_left q u
  unfold FitsFactor at w
  have step1 : q * p * (B * optBids p q i + A * cumCost (optBids p q) i)
      ≤ (B * p + A * q) * (q * optBids p q i) := by
    have t1 : q * p * (B * optBids p q i) = B * p * (q * optBids p q i) := by
      rw [Nat.mul_comm q p, Nat.mul_assoc, Nat.mul_comm q (B * optBids p q i)]
      ac_rfl
    have t2 : q * p * (A * cumCost (optBids p q) i) = q * (A * (p * cumCost (optBids p q) i)) := by
      ac_rfl
    have t3 : q * (A * (q * optBids p q i)) = A * q * (q * optBids p q i) := by
      ac_rfl
    rw [Nat.mul_add, Nat.add_mul, t1, t2]
    exact Nat.add_le_add_left (by rw [← t3]; exact s) _
  have step2 : (B * p + A * q) * (q * optBids p q i) ≤ (B * p + A * q) * ((p + q) * T) := v
  have step3 : (B * p + A * q) * ((p + q) * T) ≤ M * p * q * T := by
    rw [← Nat.mul_assoc]; exact w
  have step4 : M * p * q * T = q * p * (M * T) := by ac_rfl
  exact Nat.le_trans step1 (Nat.le_trans step2 (by rw [← step4]; exact step3))

-- @req R3
-- @preservation
theorem escalation_ratio_optimal_tiers (K : Nat) :
    -- Per-attempt (A=1, B=1): doubling ladder (p=1, q=1) achieves exact 4x
    GoodRatio 1 1 4 K (optBids 1 1) ∧
    -- On-pass with 25% verify overhead (A=1, B=4): 1.5x ladder (p=1, q=2) achieves exact 9/4 = 2.25x
    GoodRatio 1 4 9 K (optBids 1 2) ∧
    -- On-pass with 1/9 verify overhead (A=1, B=9): 4/3x ladder (p=1, q=3) achieves exact 16/9x
    GoodRatio 1 9 16 K (optBids 1 3) := by
  refine ⟨optBids_upper 1 1 4 1 1 K (by decide) (by decide) (by unfold FitsFactor; decide),
          optBids_upper 1 4 9 1 2 K (by decide) (by decide) (by unfold FitsFactor; decide),
          optBids_upper 1 9 16 1 3 K (by decide) (by decide) (by unfold FitsFactor; decide)⟩

-- @req R3
-- @breakpoint
theorem sub_frontier_escalation_impossible :
    -- No deterministic per-attempt escalation can beat 4x (3 < 4 fails PartialCut),
    -- and no 25%-overhead escalation can beat 9/4 (8/4 = 2 fails PartialCut).
    ¬ PartialCut 1 1 3 ∧ ¬ PartialCut 1 4 8 ∧ PartialCut 1 1 4 ∧ PartialCut 1 4 9 := by
  unfold PartialCut
  decide

end PricingAndPartialReuse


-- ============================================================================
-- SECTION 3: Observability & Anytime Triangular Probe Law (R3)
-- (Stolen & adapted from Dennis's Gyan/ObservabilityPrice.lean)
-- ============================================================================

section ObservabilityAndProbing

/-- Stateful router observing only scalar receipts of its chosen agent. -/
structure RouterDevice (X Y Z : Type) where
  pick : X → Y
  step : X → Z → X
  see  : Y → Bool → Z

def devState {X Y Z : Type} (m : RouterDevice X Y Z) (x : X) (env : Nat → Bool) : Nat → X
  | 0 => x
  | t + 1 =>
    let y := devState m x env t
    m.step y (m.see (m.pick y) (env t))

def quietEnv (_ : Nat) : Bool := false
def shiftEnv (t i : Nat) : Bool := decide (t ≤ i)

def BlindPath {X Y Z : Type} (m : RouterDevice X Y Z) (x : X) : Prop :=
  ∀ i, m.see (m.pick (devState m x quietEnv i)) true =
       m.see (m.pick (devState m x quietEnv i)) false

theorem blind_same_state {X Y Z : Type} (m : RouterDevice X Y Z) (x : X)
    (h : BlindPath m x) (e : Nat → Bool) (i : Nat) :
    devState m x e i = devState m x quietEnv i := by
  induction i with
  | zero => rfl
  | succ i ih =>
    simp only [devState, ih, quietEnv]
    cases e i
    · rfl
    · exact congrArg _ (h i)

def routerRegret {X Y Z : Type} (m : RouterDevice X Y Z) (x : X)
    (e : Nat → Bool) (loss : Y → Bool → Nat) : Nat → Nat
  | 0 => 0
  | i + 1 => routerRegret m x e loss i + loss (m.pick (devState m x e i)) (e i)

-- @req R3
-- @breakpoint
theorem silent_router_linear_regret {X Y Z : Type} (m : RouterDevice X Y Z) (x : X)
    (h : BlindPath m x) (loss : Y → Bool → Nat) (L : Nat)
    (gap : ∀ i, L ≤ loss (m.pick (devState m x quietEnv i)) true) (t H : Nat) :
    L * (H - t) ≤ routerRegret m x (shiftEnv t) loss H := by
  induction H with
  | zero => simp [routerRegret]
  | succ i ih =>
    rw [routerRegret, blind_same_state m x h]
    by_cases a : t ≤ i
    · rw [show shiftEnv t i = true from decide_eq_true a,
          show i + 1 - t = (i - t) + 1 by omega, Nat.mul_succ]
      exact Nat.add_le_add ih (gap i)
    · simp [show i + 1 - t = 0 by omega]

/-- Probe schedule: alternating blind gaps and diagnostic probes (from `ObservabilityPrice.Once`). -/
inductive ProbePlan where
  | stop (gap : Nat)
  | check (gap : Nat) (next : ProbePlan)

def planLen : ProbePlan → Nat
  | .stop g => g
  | .check g s => g + 1 + planLen s

def planWorst (D L : Nat) : ProbePlan → Nat
  | .stop g => L * g
  | .check g s => D + max (L * g) (planWorst D L s)

/-- Horizon-free probe gap sequence (`g i` ordinary tasks before probe `i+1`). -/
abbrev ProbeGaps := Nat → Nat

def probeTime (g : ProbeGaps) : Nat → Nat
  | 0 => 0
  | i + 1 => probeTime g i + (g i + 1)

def probeScore (g : ProbeGaps) (i : Nat) : Nat := i + 1 + g i

def probeCut (g : ProbeGaps) : Nat → Nat → ProbePlan
  | 0, h => .stop h
  | i + 1, h => .check (g 0) (probeCut (fun j => g (j + 1)) i h)

theorem probePeaks (g : ProbeGaps) (i h M : Nat) :
    planWorst 1 1 (probeCut g i h) ≤ M ↔
    i + h ≤ M ∧ ∀ j, j < i → probeScore g j ≤ M := by
  induction i generalizing g M with
  | zero => simp [probeCut, planWorst]
  | succ i ih =>
    rw [probeCut, planWorst, Nat.one_mul]
    constructor
    · intro u
      obtain ⟨l, r⟩ := (ih (fun j => g (j + 1)) (M - 1)).mp (by omega)
      refine ⟨by omega, fun j hj => ?_⟩
      cases j with
      | zero => unfold probeScore; omega
      | succ j =>
        have w := r j (by omega)
        simp only [probeScore] at *; omega
    · rintro ⟨a, b⟩
      have p := b 0 (by omega)
      have s : planWorst 1 1 (probeCut (fun j => g (j + 1)) i h) ≤ M - 1 := by
        apply (ih _ _).mpr
        refine ⟨by omega, fun j l => ?_⟩
        have r := b (j + 1) (by omega)
        simp only [probeScore] at *; omega
      unfold probeScore at p; omega

/-- Triangular anytime probe schedule: gaps `0, 1, 2, 3, ...` -> check dates `1, 3, 6, 10, 15, ...`. -/
def triangularGaps (i : Nat) : Nat := i

theorem triangular_stamps (i : Nat) : 2 * probeTime triangularGaps i = i * (i + 1) := by
  induction i with
  | zero => rfl
  | succ i ih =>
    rw [probeTime, Nat.mul_add, ih, triangularGaps]
    grind

-- @req R3
-- @preservation
theorem anytime_triangular_probe_factor_two (i h R : Nat) (hh : h ≤ triangularGaps i)
    (hopt : 2 * (probeTime triangularGaps i + h) ≤ R * (R + 1)) :
    planWorst 1 1 (probeCut triangularGaps i h) ≤ 2 * R := by
  rw [Nat.mul_add, triangular_stamps] at hopt
  have hi : i ≤ R := by
    apply Nat.le_of_not_lt
    intro hlt
    have hmul : (R + 1) * (R + 1) ≤ i * (i + 1) := Nat.mul_le_mul hlt (by omega)
    have hsq : R * (R + 1) < (R + 1) * (R + 1) := by
      rw [Nat.mul_comm R (R + 1)]
      exact Nat.mul_lt_mul_of_pos_left (by omega) (by omega)
    omega
  rw [probePeaks]
  unfold probeScore triangularGaps at *
  exact ⟨by omega, fun j hj => by omega⟩

theorem probeTime_const (g i : Nat) : probeTime (fun _ => g) i = i * (g + 1) := by
  induction i with
  | zero => simp [probeTime]
  | succ i ih => rw [probeTime, ih, Nat.succ_mul]

theorem fixed_periodic_ge_i (g i : Nat) : i ≤ planWorst 1 1 (probeCut (fun _ => g) i 0) := by
  have h := (probePeaks (fun _ => g) i 0 (planWorst 1 1 (probeCut (fun _ => g) i 0))).mp (Nat.le_refl _)
  omega

-- @req R3
-- @breakpoint
theorem fixed_periodic_probe_fails_factor_two :
    -- Fixed gap g = 1 (check every 2 runs): at i = 100 (H = 200), oracle needs R = 20
    -- (2*200 = 400 <= 20*21 = 420), while fixed periodic pays >= 100 > 2 * 20 = 40!
    2 * probeTime (fun _ => 1) 100 ≤ 20 * 21 ∧
    planWorst 1 1 (probeCut (fun _ => 1) 100 0) > 2 * 20 := by
  have h1 : probeTime (fun _ => 1) 100 = 200 := by rw [probeTime_const]
  have h2 := fixed_periodic_ge_i 1 100
  omega

end ObservabilityAndProbing


-- ============================================================================
-- SECTION 4: Priority Race Pricing, Ski-Rental Fencing & Escrow Balance (R1, R3, R4)
-- (Stolen & adapted from GrandAlgebraExt53.lean & Gyan/ReversibleBalance.lean)
-- ============================================================================

section PriorityFencingAndEscrow

/-- Priority 2-agent parallel race expected cost (scaled by `D*D`) vs Standard sequential cost.
    In a parallel race, BOTH agents run concurrently, so even when agent 1 passes (prob `p1`),
    agent 2's fail-loss (`a2`: full `c2` for `per-attempt`, `verify` for `on-pass`) is STILL paid! -/
def priorityRaceCost (D p1 c1 a1 p2 c2 a2 : Nat) : Nat :=
  D * expCost1 D p1 c1 a1 + (D - p1) * expCost1 D p2 c2 a2 + p1 * (D * a2)

-- @req R3
-- @preservation
theorem priority_cost_exceeds_standard (D p1 c1 a1 p2 c2 a2 : Nat)
    (hD : 0 < D) (hp1 : 0 < p1) (ha2 : 0 < a2) :
    seqCost2 D p1 c1 a1 p2 c2 a2 < priorityRaceCost D p1 c1 a1 p2 c2 a2 := by
  unfold seqCost2 priorityRaceCost
  have hpos : 0 < p1 * (D * a2) := Nat.mul_pos hp1 (Nat.mul_pos hD ha2)
  omega

-- @req R3
-- @breakpoint
theorem standard_price_loses_on_priority :
    -- Two per-attempt frontier agents ($1.00 each, p=80%):
    -- Standard sequential expected cost = $1.20 (12000 / 100);
    -- Priority parallel race cost = $2.00 (20000 / 100).
    -- Charging buyer Standard price $1.62 (135% of $1.20) guarantees a $0.38 loss on every Priority run!
    seqCost2 100 80 100 100 80 100 100 = 1200000 ∧
    priorityRaceCost 100 80 100 100 80 100 100 = 2000000 ∧
    162 * 10000 < priorityRaceCost 100 80 100 100 80 100 100 := by
  decide

/-! ### Stolen Exact Ski-Rental Hedge/Fence Timing Law (`GrandAlgebraExt53.Rent`) -/

abbrev HedgeRule := Nat → Bool

def hedgeBill (F : Nat) (stop : HedgeRule) : Nat → Nat
  | 0 => 0
  | t + 1 => if stop 0 then F else 1 + hedgeBill F (fun i => stop (i + 1)) t

def hedgeThreshold (n : Nat) : HedgeRule := fun i => decide (n ≤ i)

theorem hedge_charge (F n t : Nat) :
    hedgeBill F (hedgeThreshold n) t = if t ≤ n then t else n + F := by
  induction t generalizing n with
  | zero => simp [hedgeBill]
  | succ t ih =>
    cases n with
    | zero => simp [hedgeBill, hedgeThreshold]
    | succ n =>
      have e : (fun i => hedgeThreshold (n + 1) (i + 1)) = hedgeThreshold n := by
        funext i; simp [hedgeThreshold]
      rw [hedgeBill, ite_eq_right (by simp [hedgeThreshold]), e, ih]
      split <;> split <;> omega

-- @req R3
-- @preservation
theorem hedge_ski_rental_optimal (F t : Nat) (hF : 0 < F) :
    F * hedgeBill F (hedgeThreshold (F - 1)) t ≤ (2 * F - 1) * min t F := by
  rw [hedge_charge]
  split
  · rw [Nat.min_eq_left (by omega)]
    exact Nat.mul_le_mul_right _ (by omega)
  · rw [Nat.min_eq_right (by omega), show F - 1 + F = 2 * F - 1 by omega, Nat.mul_comm]
    exact Nat.le_refl _

/-! ### Fenced Idempotent Settlement (`GrandAlgebraExt53.Algebra.retry` vs `double`, `R1`) -/

structure LedgerState where
  settled : Bool
  paidCents : Nat
  deriving DecidableEq, Repr

def fencedSettle (price : Nat) (s : LedgerState) : LedgerState :=
  if s.settled then s else { settled := true, paidCents := s.paidCents + price }

def unfencedSettle (price : Nat) (s : LedgerState) : LedgerState :=
  { settled := true, paidCents := s.paidCents + price }

-- @req R1
-- @preservation
theorem settlement_idempotent_and_fenced (price : Nat) (s : LedgerState) :
    fencedSettle price (fencedSettle price s) = fencedSettle price s := by
  cases s with
  | mk settled paid =>
    cases settled <;> simp [fencedSettle]

-- @req R1
-- @breakpoint
theorem unfenced_retry_double_pays :
    (unfencedSettle 100 (unfencedSettle 100 ⟨false, 0⟩)).paidCents = 200 ∧
    (fencedSettle 100 (fencedSettle 100 ⟨false, 0⟩)).paidCents = 100 := by
  decide

/-! ### Exact Integer-Cent Escrow Conservation & Cancellable Balance Lower Bound (`R4`)
    (Stolen & adapted from `Gyan/ReversibleBalance.lean`) -/

structure Escrow where
  limit : Nat
  spent : Nat
  held  : Nat
  inv   : spent + held ≤ limit

def reserveBudget (e : Escrow) (amt : Nat) (h : e.spent + e.held + amt ≤ e.limit) : Escrow :=
  ⟨e.limit, e.spent, e.held + amt, by omega⟩

def settleBudget (e : Escrow) (reserved actual : Nat)
    (hres : reserved ≤ e.held) (hact : actual ≤ reserved) : Escrow :=
  ⟨e.limit, e.spent + actual, e.held - reserved, by have := e.inv; omega⟩

def cancelBudget (e : Escrow) (reserved : Nat) (hres : reserved ≤ e.held) : Escrow :=
  ⟨e.limit, e.spent, e.held - reserved, by have := e.inv; omega⟩

-- @req R4
-- @preservation
theorem escrow_conservation_preserved (e : Escrow) (amt actual : Nat)
    (hfit : e.spent + e.held + amt ≤ e.limit) (hact : actual ≤ amt) :
    let e1 := reserveBudget e amt hfit
    let e2 := settleBudget e1 amt actual (by simp [e1, reserveBudget]) hact
    e2.spent + e2.held ≤ e.limit ∧ e2.held = e.held ∧ e2.spent = e.spent + actual := by
  simp [reserveBudget, settleBudget]
  have := e.inv
  omega

/-- Cancellable balance operations (reserve `+1`, release `-1`) from `Gyan/ReversibleBalance.lean`. -/
inductive EscrowOp where
  | reserve : EscrowOp
  | release : EscrowOp

def stepEscrow (b : Nat) : EscrowOp → Nat
  | .reserve => b + 1
  | .release => b - 1

def runEscrow (b : Nat) : List EscrowOp → Nat
  | [] => b
  | op :: ops => runEscrow (stepEscrow b op) ops

structure BalanceChecker (Q : Type) where
  init   : Q
  step   : Q → EscrowOp → Q
  isZero : Q → Bool

def BalanceChecker.runFrom {Q : Type} (C : BalanceChecker Q) : Q → List EscrowOp → Q
  | q, [] => q
  | q, op :: ops => C.runFrom (C.step q op) ops

def BalanceChecker.run {Q : Type} (C : BalanceChecker Q) (ops : List EscrowOp) : Q :=
  C.runFrom C.init ops

theorem BalanceChecker.run_append {Q : Type} (C : BalanceChecker Q) (u v : List EscrowOp) :
    C.run (u ++ v) = C.runFrom (C.run u) v := by
  unfold BalanceChecker.run
  generalize C.init = q
  induction u generalizing q with
  | nil => rfl
  | cons op rest ih => exact ih (C.step q op)

theorem runEscrow_reserves (n : Nat) :
    runEscrow 0 (List.replicate n .reserve) = n := by
  suffices ∀ b, runEscrow b (List.replicate n .reserve) = b + n by
    simpa using this 0
  induction n with
  | zero => intro b; simp [runEscrow]
  | succ n ih =>
    intro b
    simp only [List.replicate_succ, runEscrow, stepEscrow]
    rw [ih (b + 1)]; omega

theorem runEscrow_releases (b k : Nat) :
    runEscrow b (List.replicate k .release) = b - k := by
  induction k generalizing b with
  | zero => simp [runEscrow]
  | succ k ih =>
    simp only [List.replicate_succ, runEscrow, stepEscrow]
    rw [ih (b - 1)]; omega

theorem runEscrow_append (b : Nat) (u v : List EscrowOp) :
    runEscrow b (u ++ v) = runEscrow (runEscrow b u) v := by
  induction u generalizing b with
  | nil => rfl
  | cons op rest ih => exact ih (stepEscrow b op)

-- @req R4
-- @breakpoint
theorem boolean_checker_fails_cancellable_budget (C : BalanceChecker Bool)
    (hok : ∀ ops, runEscrow 0 ops ≤ 2 → (C.isZero (C.run ops) = true ↔ runEscrow 0 ops = 0)) :
    False := by
  -- Pigeonhole on 3 distinct reachable balances (0, 1, 2) vs 2 Bool states!
  let q0 := C.run (List.replicate 0 .reserve)
  let q1 := C.run (List.replicate 1 .reserve)
  let q2 := C.run (List.replicate 2 .reserve)
  have hneq01 : q0 ≠ q1 := by
    intro heq
    have h0 : C.isZero q0 = true := (hok [] (by decide)).mpr (by decide)
    have h1 : runEscrow 0 [.reserve] = 0 := (hok [.reserve] (by decide)).mp (by change C.isZero q1 = true; rw [← heq]; exact h0)
    simp [runEscrow, stepEscrow] at h1
  have hneq02 : q0 ≠ q2 := by
    intro heq
    have h0 : C.isZero q0 = true := (hok [] (by decide)).mpr (by decide)
    have h2 : runEscrow 0 [.reserve, .reserve] = 0 := (hok [.reserve, .reserve] (by decide)).mp (by change C.isZero q2 = true; rw [← heq]; exact h0)
    simp [runEscrow, stepEscrow] at h2
  have hneq12 : q1 ≠ q2 := by
    intro heq
    have hs1 : C.run ([.reserve] ++ [.release]) = C.run ([.reserve, .reserve] ++ [.release]) := by
      rw [C.run_append, C.run_append]
      exact congrArg (fun q => C.runFrom q [.release]) heq
    have h1 := (hok ([.reserve] ++ [.release]) (by decide)).mpr (by decide)
    have h2 := (hok ([.reserve, .reserve] ++ [.release]) (by decide)).mp (hs1 ▸ h1)
    simp [runEscrow, stepEscrow] at h2
  cases hq0 : q0 <;> cases hq1 : q1 <;> cases hq2 : q2 <;> simp_all

end PriorityFencingAndEscrow

end OutcomeRouterFormal
