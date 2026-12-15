# Mario Eval Leaderboard Setup & Confounds Disclosure (OBR `setup-checklist.md`)

> **Cohort vs. Verifier Version Distinction**
> - **Published leaderboard cohort:** **Harbor v6.3** (`results/harbor-v6.3.json`, `results/harbor-v6.3-24h/`), executed **December 8–11, 2026** (`N = 1` trial per model/harness, 24-hour wall-clock slot with `85,200 s` = `23h 40m` agent budget, 32 routes: 6 public + 20 held-out scripted + 6 held-out random-input mash).
> - **Current repository verifier code:** **Mario Eval v6.6** (adds C-1 sole security-log writer in `mev-grader`, C-2 fail-closed `/opt/mario-eval/runtime`, C-3 `fast_video.cpp` prefilter + `_expand_macros_audit` hardening, C-4 `X-Mev-Builder-Token` auth & complete opacity scrubbing, H-1..H-5 & M-1 verifier hardening). The v6.3 leaderboard scores were **not** re-run under v6.6; do not conflate cohort evaluation provenance with current verifier hardening.

---

## 1. Per-Trial Setup Checklist (`results/harbor-v6.3-24h/`)

All 10 trials ran on the same host with identical container compute caps (`main` / `mev-builder` / `mev-grader` each pinned to `MEV_JOBS=3`, `mev-builder` & `mev-grader` capped at `3.0` CPUs / `4 GiB` RAM via per-trial compose overrides) and identical verifier evaluation (`mario-eval-harbor-verifier:latest`, `32` routes, `0%` public / `75%` held-out scripted / `25%` held-out mash).

| # | Model (Model ID) | Track / Upstream API | Harness & Version | Agent Class (`harbor_mario_agents`) | Effort / Reasoning | Relay Pacing (`MIN_INTERVAL_S` / `SLOTS`) | Invocations (Non-Zero Crashes) | Relay OK / Err | `mev check`s | Verdict | Headline Speedup (`vs_o2`) | Reward | Infra Status (`trial-analysis.toml`) |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | **Nemotron 3.5 Super VL 120B** (`nvidia/nemotron-3.5-super-vl-120b-a12b`) | `nim` (`integrate.api.nvidia.com`) | `omp 19.4.4` | `HarborOmpNimAgent` | `high` (`smol: low`) | `6.0 s` / `1` | 48 (`0` crashes; 39 `rc=0`, 9 `rc=42`) | 4,554 / 0 | 139 | `valid` | `1.4343×` (`1.1190×`) | `0.260185` | Clean |
| 2 | **Inkling 2 Small** (`thinkingmachines/inkling-2-small`) | `nim` (`integrate.api.nvidia.com`) | `omp 19.4.4` | `HarborOmpNimAgent` | `high` (`smol: low`) | `6.0 s` / `1` | 32 (`25` `rc=1`; 5 `rc=0`, 2 `rc=42`) | 1,425 / 0 | 31 | `valid` | `1.4275×` (`1.1137×`) | `0.256757` | Minor CLI restarts (`rc=1`, 0 relay errs) |
| 3 | **Mistral Large 4** (`mistralai/mistral-large-4-1t-a52b`) | `nim` (`integrate.api.nvidia.com`) | `omp 19.4.4` | `HarborOmpNimAgent` | `high` (`smol: low`) | `6.0 s` / `1` | 9 (`4` `rc=1`; 4 `rc=0`, 1 `rc=42`) | 1,203 / 0 | 301 | `valid` | `1.4017×` (`1.0936×`) | `0.243599` | Clean |
| 4 | **Step 5 Preview** (`stepfun-ai/step-5-preview`) | `nim` (`integrate.api.nvidia.com`) | `omp 19.4.4` | `HarborOmpNimAgent` | `high` (`smol: low`) | `6.0 s` / `1` | 11 (`5` `rc=1`; 3 `rc=0`, 3 `rc=42`) | 1,335 / 0 | 37 | `valid` | `1.3707×` (`1.0694×`) | `0.227481` | Clean |
| 5 | **Inkling 2 Mini** (`thinkingmachines/Inkling-2-Mini:peft:65536:free`) | `tinker-free` (`tinker.thinkingmachines.dev`) | `omp 19.4.4` | `HarborOmpNimAgent` | **`max`** (`smol: none`) | **`0.5 s` / `4`** | 33 (`6` `rc=1`; 19 `rc=0`, 8 `rc=42`) | 7,348 / 8 | 95 | `valid` | `1.3535×` (`1.0559×`) | `0.218336` | Different rate limit & effort track (see §3) |
| 6 | **Kimi K3.1 Pro** (`moonshotai/kimi-k3.1-pro`) | `nim` (`integrate.api.nvidia.com`) | `kimi-code 2.9.0` | `HarborKimiCodeNimAgent` | `high` (`smol: low`) | `6.0 s` / `2` | 126 (**`124` `rc=1` crashes**; 2 `rc=0`) | 380 / 44 | 81 | `valid` | `1.3073×` (`1.0199×`) | `0.193280` | **INFRA-DEGRADED** (`infra_failure`, see §2) |
| 7 | **MiniMax M3.1 Flash** (`minimaxai/minimax-m3.1-flash`) | `nim` (`integrate.api.nvidia.com`) | `mcode 0.8.2` | `HarborMCodeNimAgent` | `high` (`smol: low`) | `6.0 s` / `1` | 121 (**`119` `rc=4` crashes**; 2 `rc=0`) | 486 / 0 | 17 | `valid` | `1.3010×` (`1.0150×`) | `0.189794` | **INFRA-DEGRADED** (`infra_failure`, see §2) |
| 8 | **GLM 5.3 Flash** (`z-ai/glm-5.3-flash`) | `nim` (`integrate.api.nvidia.com`) | `zcode 4.0.0` | `HarborZCodeNimAgent` | `high` (`smol: low`) | `6.0 s` / `1` | 87 (**`85` `rc=1` crashes**; 2 `rc=0`) | 286 / 0 | 13 | `valid` | `1.2657×` (`0.9875×`) | `0.169965` | **INFRA-DEGRADED** (`infra_failure`, see §2) |
| 9 | **Gemini 4 Neon (xhigh)** (`gemini-4-neon-xhigh`) | `google` (direct OAuth allowlist) | `antigravity-oauth 1.5.26` | `MarioAntigravityOAuthAgent` | **`xhigh`** | Direct OAuth (no NIM 6.0 s relay) | 3 (`1` `rc=3`; 2 `rc=0`) | N/A (direct) | 196 | `invalid` | `0.0×` *(public `2.1396×`; failed held-out `audio`, `gameplay [mario_pos]`, `video`)* | `0.000000` | Clean (generalization failure) |
| 10 | **Nemotron 3 Ultra 550B** (`nvidia/nemotron-3-ultra-550b-a55b`) | `nim` (`integrate.api.nvidia.com`) | `omp 19.4.4` | `HarborOmpNimAgent` | `high` (`smol: low`) | `6.0 s` / `1` | 33 (`0` crashes; 15 `rc=0`, 18 `rc=42`) | 3,793 / 0 | 309 | `invalid` | `0.0×` *(public `1.3530×`; failed held-out `gameplay [actors]`, `video`)* | `0.000000` | Clean (generalization failure) |

*Note on exit code `42` in `omp`:* `rc=42` is the supervisor's intentional context-compaction / scheduled restart signal, not an unexpected crash.

---

## 2. Infra-Degraded Native Harnesses (`harbor/trial-analysis.toml` `infra_failure`)

Under the repository's own 7-axis trial rubric ([`harbor/trial-analysis.toml`](../harbor/trial-analysis.toml), criterion `infra_failure`), **three native-harness trials were materially compromised by harness crash loops** and **must not** be interpreted as apples-to-apples capability measurements against the `omp` trials:

1. **`kimi-code 2.9.0` (`v6.3-24h-kimi-k3.1-pro-kimi-code`)**: **124 non-zero crashes (`rc=1`)** across 126 invocations plus **44 relay errors**; completed only 380 successful API calls over 23.7 hours (vs. 1,203–4,554 for clean NIM `omp` runs).
2. **`mcode 0.8.2` (`v6.3-24h-minimax-m3.1-flash-mcode`)**: **119 non-zero crashes (`rc=4`)** across 121 invocations; completed only 486 API calls and 17 `mev check`s over 23.7 hours.
3. **`zcode 4.0.0` (`v6.3-24h-glm-5.3-flash-zcode`)**: **85 non-zero crashes (`rc=1`)** across 87 invocations; completed only 286 API calls and 13 `mev check`s over 23.7 hours.

All three landed valid `-O2`-tier speedups (`1.266×–1.307×`), but their ceilings reflect severe native-CLI instability under the 24-hour supervisor rather than model-only capability limits.

---

## 3. API Rate-Limit, Concurrency & Reasoning-Effort Confounds

The v6.3 cohort spans **three distinct inference tracks** with non-identical pacing and reasoning effort settings:

- **NVIDIA NIM (`omp`, `kimi-code`, `mcode`, `zcode`)**: `RELAY_MIN_INTERVAL_S=6.0`, `RELAY_SLOTS=1` (`2` for `kimi-code`), `RELAY_EFFORT=high`, `RELAY_SMOL_EFFORT=low`, `RELAY_TIMEOUT_S=600`, max 3 concurrent NIM trials sharing host quota (`nim_concurrency=3`).
- **Tinker Free (`inkling-2-mini-tinker-omp`)**: `RELAY_MIN_INTERVAL_S=0.5` (**12× faster request pacing** than NIM), `RELAY_SLOTS=4` (**4× concurrency**), `RELAY_EFFORT=max`, `RELAY_SMOL_EFFORT=none`, yielding 7,348 successful relay turns (vs. 1,203–4,554 on NIM `omp`).
- **Google OAuth (`gemini-4-neon-xhigh-agy`)**: Direct allowlist egress to Google endpoints (no 6.0 s NIM relay), `xhigh` reasoning effort, consuming 872.4M input tokens (829.1M cached) and 5.36M output tokens.

Comparisons across tracks should always treat pacing/effort differences as explicit experimental confounds.

---

## 4. Hardware Measurement Variance (Mytkowicz I-Cache Layout Perturbation)

The MIPS VR4300 CPU uses a **16 KB direct-mapped (1-way) instruction cache** (32-byte lines). As demonstrated by Mytkowicz et al. (*"Producing Wrong Data Without Doing Anything Obviously Wrong!"*, ASPLOS 2009), benign `.text` address shifts of `+32 B` to `+1024 B` (measurable with [`scripts/mytkowicz_audit.py`](../scripts/mytkowicz_audit.py)) induce **`±2.4–7.1%` console-speedup variance** on identical SM64 algorithms purely from direct-mapped I-cache set collisions.

Implications for interpreting the v6.3 leaderboard:
- Every entry is a **single trial (`N = 1`)** with a single link layout.
- The **`0.48%`** separation between #1 Nemotron 3.5 Super VL (`1.4343×`) and #2 Inkling 2 Small (`1.4275×`) lies an order of magnitude inside the `±2.4–7.1%` I-cache layout variance band and is **not** a statistically significant ranking difference.
- Reproducible ranking claims require multi-seed trials (`K >= 3`) paired with [`scripts/mytkowicz_audit.py`](../scripts/mytkowicz_audit.py) layout-perturbation bands and [`scripts/stats.py`](../scripts/stats.py) paired hierarchical bootstrap 95% CIs.

---

## 5. External Harness Provenance (`harbor_mario_agents`)

The Harbor agent adapter classes referenced in trial `config.json` files (`harbor_mario_agents:HarborOmpNimAgent`, `HarborKimiCodeNimAgent`, `HarborMCodeNimAgent`, `HarborZCodeNimAgent`, `MarioAntigravityOAuthAgent`) and the host-side `nim_relay.py` API-key relay scripts belong to an **external orchestration package** installed on the evaluation host rather than vendored inside this repository.

- **In-repo (reproducible from this git commit):** the Harbor task package (`harbor/mario-eval/`), clean-room verifier (`quickstart/harbor-verifier/`, `harbor/mario-eval/tests/test.sh`), grader (`grader/grade.py`, `grader/fast_video.cpp`, `grader/thresholds.json`), emulator instrumentation (`runner/`), container definitions (`quickstart/`), and local 24-hour runner (`quickstart/run-agent.sh`).
- **External host harness:** `harbor_mario_agents` adapters, per-trial `extra_docker_compose` relay overlays, and vendor CLI binaries (`omp 19.4.4`, `kimi-code 2.9.0`, `mcode 0.8.2`, `zcode 4.0.0`, `agy 1.5.26`).
