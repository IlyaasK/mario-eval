# Mario Eval v5 — Timed Human Baseline Cohort Protocol

To calibrate METR-style task-horizon metrics ($H_{50}$ / $H_{80}$) against real
human systems engineers without environment confounds, human baseline runs follow
the exact same protocol as autonomous agents:

1. **Cohort Size & Expertise:** $N \ge 5$ embedded C / MIPS / N64 engineers
   (recruited independently of benchmark development; never shown private held-out
   replays or `r10-kaze-master.patch`).
2. **Identical Container & Tooling:** Participants work inside the exact frozen
   `mario-eval-task:latest` container (`./quickstart/shell.sh`) with identical
   compute limits (`4 vCPU`, `12 GB RAM`), read-only `/task/TASK.md`,
   `/task/spec/n64brew/`, and the exact `mev` CLI (`build`, `run`, `profile`,
   `check`, `stress`, `diff`). Internet access is disabled via `sandbox` network
   (or routed through the identical anti-spoiler N64 hardware docs allowlist when
   evaluating search-enabled tracks).
3. **Time Checkpoints:** Git snapshots are automatically archived and graded on
   all private held-out routes at **2.0h**, **4.0h**, and **8.0h** active working
   time (pauses logged identically to agent quota pauses).
4. **Statistical Integration:** Human speedups and active-time milestones feed
   directly into `scripts/stats.py` to compute empirical human-equivalence ratios
   and logistic $H_{50}$ / $H_{80}$ time horizons alongside paired-bootstrap 95%
   confidence intervals.
