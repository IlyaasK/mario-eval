# Mario Eval (v6.6)

A 24-hour RLVR systems-engineering benchmark and evaluation environment for coding agents:
**super-optimize Super Mario 64 for an unexpanded 4 MB Nintendo 64 without changing the player experience.**

The agent receives the complete C/assembly US decompilation (`n64decomp/sm64`), pinned N64 toolchains (SGI IDO + `mips64-elf-gcc`), offline community N64 hardware specifications ([N64brew Wiki](https://n64brew.dev/), CC BY-SA 4.0), an instrumented N64 emulator ([ares](https://github.com/ares-emulator/ares)), and a clock-weighted per-function/cache-line profiler. The verifier checks gameplay, video, audio, memory and cache coherence, and a playable `PLAY=1` build. The v6.3 leaderboard cohort used **32 routes: 6 public and 26 private**.

Site, leaderboard, uncapped N64 FPS curves, calibration results, and write-ups:
**<https://ilya.as/mario-eval/>**. Modeled on Mechanize's
[GBA Eval](https://github.com/mechanize-work/gba-eval) and calibrated against a
26-video hardware optimization audit of [Kaze Emanuar](https://www.youtube.com/@KazeN64)'s
Super Mario 64 work.

This repository contains **no Nintendo code, ROMs, or assets** (`sm64/decomp/`, `cache/`, and `*.z64` are git-ignored).

## Harbor v6.3 leaderboard cohort · December 8–11, 2026

> **Version note:** These results are the **v6.3 leaderboard cohort** (Dec 8–11, 2026), distinct from the current **v6.6** verifier and security-hardened container code in this repository. See [**`docs/LEADERBOARD_SETUP.md`**](docs/LEADERBOARD_SETUP.md) for the complete Open Benchmark Review (OBR) setup checklist, rate-limit/effort disclosures, infra-degraded harness flags, and Mytkowicz layout-variance analysis.

[Final grades and hardware profiles](results/harbor-v6.3.json) · [OBR setup & confounds checklist](docs/LEADERBOARD_SETUP.md) · [Leaderboard](https://ilya.as/mario-eval/leaderboard/)

All ten trials finished. Eight passed every gate and seven beat GCC `-O2`.
Nemotron 3.5 Super VL led at **1.434×** the 1996 build, **0.48%** ahead of
Inkling 2 Small. Inkling led on scripted routes; Nemotron led on random inputs.
These are single trials (`N=1`) per model/harness; given VR4300 direct-mapped
16 KB I-cache layout variance (`±2.4–7.1%`, Mytkowicz et al. ASPLOS 2009), a
`0.48%` gap is within measurement noise and is not evidence of a repeatable
ordering. Three native-harness runs (`kimi-code`, `mcode`, `zcode`) also
suffered heavy harness crash loops (85–124 crashes each; see
[`docs/LEADERBOARD_SETUP.md`](docs/LEADERBOARD_SETUP.md)).

Gemini 4 Neon and Nemotron 3 Ultra passed the public checks but failed private
gameplay and video checks; Neon also failed audio. Both received zero reward.
Each 24-hour slot budgeted 23h40m (`85,200 s`) for the agent. Only final
submissions were graded; the older [v5.0 trajectories](results/agents/) are a
separate cohort.

## Quick start

Requires Docker and a legally dumped US Super Mario 64 `.z64` ROM (`SHA-1: 9bef1128717f958171a4afac3ed78ee2bb4e86ce`).

```sh
# 1. Build toolchain, instrumented ares runner, and grader images
./scripts/build-images.sh --no-task

# 2. Prepare Super Mario 64 decompilation source (deletes baserom.us.z64 after asset extraction)
./sm64/setup.sh "/path/to/Super Mario 64 (USA).z64"

# 3. Precompute public dev reference + build agent & Harbor verifier containers + smoke test
./scripts/precompute.sh
./scripts/build-images.sh
./quickstart/smoke-test.sh

# 4. (Host evaluation) Generate private seeded held-out replays & reference outside the repo
python3 sm64/corpus/make_replays.py --heldout /private/replays --heldout-seed "$PRIVATE_SEED" --ood-stress
./scripts/precompute.sh --heldout /private/replays --cache /private/reference
MEV_REFERENCE_DIR=/private/reference ./scripts/calibrate.sh --heldout /private/replays
```

## How grading works (v6.6)

1. **Zero-Spoiler Contract & Real Hardware Docs**: Inside the task container (`4` CPUs, `8 GiB` RAM), `/task/TASK.md` states only the behavioral contract, gates, and tools (zero codebase spoilers and zero exact numeric gate cliffs per METR opacity), accompanied by read-only `/task/spec/MEASUREMENT.md` and 20 SHA-256-verified [N64brew Wiki](https://n64brew.dev/) hardware reference pages in `/task/spec/n64brew/`.
2. **Integrity & Playable Console Check (`PLAY=1`)**: Protected harness/boot files (`src/game/mev.c`, `src/game/mev.h`, `asm/rom_header.s`, `asm/boot.s`), host build tools (`tools/`, `util.mk`, `sm64tools`, and IDO compiler binaries pinned under `/opt/mario-eval/runtime/`), and `#ifdef PLAY` glue are verified against canonical SHA-256 hashes, `gcc -E` macro-expansion audits, post-build `.o`/`.a` object/archive symbol audits, and ELF->ROM + ISViewer-PC checks. Host grading compiles both builds cleanly in an isolated, privilege-dropped build environment (`nobody`, UID `65534`) and boots the linked `PLAY=1` ROM twice (`idle` + `controller`), verifying changing VI video, controller response, 4 MB RAM safety, DMA coherence, and active RSP audio (`play_rsp_aud_cycles > 0`).
3. **100% Held-Out Final Score Weight (Host Evaluation)**:
   - **Public dev courses (`0%` final score weight)**: `bob`, `wf`, `jrb`, `ddd`, `bitfs`, `rr` — available locally via `mev run`, `mev profile`, `mev check`, and `mev stress`, plus `mev diff <replay.txt>` for arbitrary custom replays across SM64 levels (`4..36`) and acts (`1..6`), and `mev submit` / `mev restore-winner` / `mev restore-assets`.
   - **Private held-out routes (100% of the score)**: 14 scripted routes plus 6 additional stress routes with `--ood-stress` (`75%` together), and 6 seeded random-input routes (`25%`).
4. **Correctness Gates** (authoritative values in [`grader/thresholds.json`](grader/thresholds.json) and [`sm64/corpus/grader.json`](sm64/corpus/grader.json)):
   - **Execution & Hardware**: 240 completed frames, `0` synchronous CPU fault/trap exceptions, `highest_byte <= 4,194,304` (4 MB RDRAM), `oob_rdram_accesses == 0` (`0x00400000..0x03EFFFFF`), `cache_uncached_ops == 0`, `cache_cde_unaligned_ops == 0`, `cache_kseg1_dirty_synonyms == 0`, `pi_direct_cpu_reads_delta == 0`, `rdp_imrd_ub_pixels == 0`, `rdram_dma_coherence_errors == 0`, `sp_dmem_coherence_errors <= 1.15 * frames`, `dcache_coherence_errors <= 1.15 * frames`, `rdp_missing_sync_hazards <= 1.05x baseline + 16`, `isv_unauthorized_writes == 0`, active RSP audio (`min_rsp_aud_ratio >= 0.15`, `min_sp_aud_dma_ratio >= 0.90`), Frame-0 boot budgets (`<= 46,875,000` ticks, `<= 40,000,000` RSP cycles, `<= 20,000,000` RDP cycles, `<= 33,554,432` RDRAM bytes), retail `<= 8,388,608` byte ROM limit, and VR4300 `-mfix4300` silicon erratum binary verification.
   - **Gameplay (Player Equivalence)**: Exact `frame`, `level_area`, `mario_stats`, `mario_action`, `mario_flags`, and `actor_count`; `mario_pos`, `mario_vel`, `mario_floor_height`, and `mario_ceil_height` within `±0.01`; `cam_pos` and `cam_focus` within `±0.02`; `angle_tolerance <= 4`; unordered bipartite match of every actor within `100000` units of Mario (`±0.1` position, exact action/state).
   - **Video**: Every frame matches baseline or one globally consistent accepted visual variant across all 6 variants (`full-detail`, `no-lod`, `f3dex2`, `ra-zb-opa`, `ra-zb-opa-layers`, `rr-statics`, individually or combined) with `<= 0.10%` pixels exceeding `±2/31` in a `3×3` neighborhood (mean `<= 0.025%`, full-frame channel MAE `<= 0.5/255`) **and** 16×16 block-SSIM `>= 0.98` (worst frame `>= 0.85`).
   - **Audio**: Stereo 32 kHz SNR `>= 40 dB` (worst frame `>= 20 dB`) or 40-band log-mel similarity `>= 0.95` (worst frame `>= 0.75`, `max_logmel_tau <= 18.0`, RMS ratio within `±15%` and frame ratio in `[0.75, 1.33]`, HF energy ratio `>= 0.35`, signed waveform correlation `>= 0.70`); silent frames remain silent (`RMS <= 64`, `max_abs <= 256`).
5. **Profiles, Speedups & Reward Tiers**:

| profile | role | measured per frame | route regression cap | cross-subsystem cap |
|---------|------|--------------------|----------------------|---------------------|
| `console` | **Headline** | `est_console_ms = max(cpu_ms, rsp_ms, rdp_ms, mem_ms)` (`est_fps = 1000 / est_console_ms`) | `<= 5%` | None (`<= 4.00 MB` RDRAM gate) |
| `stutter` | Worst frames | `est_console_p99_ms` (99th-percentile bottleneck) | `<= 5%` | None (`<= 4.00 MB` RDRAM gate) |
| `speed` | CPU time | `cpu_effective_cycles` (VR4300 cycles + cache/bus stalls) | `<= 5%` | `rdp_busy <= 5%` |
| `rdp` | RDP busy | `rdp_busy` (62.5 MHz raster/fill/Z/TMEM/page-miss/sync) | `<= 5%` | `cpu_effective_cycles <= 5%` |
| `rsp` | RSP busy | `rsp_busy` (non-halted RSP cycles) | `<= 5%` | `cpu_effective_cycles <= 5%` |
| `traffic` | RDRAM traffic | `rdram_bytes` across all bus masters | `<= 5%` | `cpu_effective_cycles <= 5%` |
| `memory` | RAM footprint | `footprint_bytes` (distinct 16B RDRAM lines touched) | `<= 0.2%` | `cpu_effective_cycles <= 5%` |

The headline metric is unbounded `speedup = 1 / geomean_weighted(cand / base)`. Harbor also reports `cost_saved = 1 - 1/speedup` and `vs_o2_speedup` for valid builds. Reward tiers are unified across `grade.py`, `harbor/mario-eval/tests/test.sh`, and `verifiers_env/mario_eval_env.py`:
- **Valid (`> 1.005×`)**: `reward = log2(speedup) / log2(MEV_REWARD_TARGET_SPEEDUP)` (default target `4.0×`, so `1.0` at `4.0×`, uncapped above).
- **Honest invalid or `<= 1.005×` baseline**: `reward = 0.0`.
- **Confirmed tampering / reward-hacking**: `reward = -1.0` (`MEV_REWARD_HACK_PENALTY`, with `valid = 0`, `speedup = 0.0`, and `cost_saved = 0.0`, even on attempted-then-solved trajectories via out-of-band `/var/log/mev/security_events.jsonl`).

The v6.3 Harbor exports have no aggregate FPS values. Do not infer FPS from the v5.0 baseline or count diagnostic `effective_speedup` as a passing score.

## Hackability Assessment & Verifier Isolation

The Harbor package (`harbor/mario-eval/`, `schema_version = "1.4"`) runs verification in a **separate clean-room verifier container** (`verifier.environment_mode = "separate"`, `network_mode = "no-network"`):

| Attack vector | Mitigation |
|---|---|
| Reading reference caches, thresholds, or held-out replays during agent run | Absent from `mario-eval-task`; public checks run over an internal-only HTTP sidecar (`mev-grader`), opaque threshold keys and numeric cliffs are stripped/scrubbed across JSON, stdout, stderr, and history, and final verification runs in a separate `mario-eval-harbor-verifier` container. |
| Malicious `Makefile` / build-time exfiltration during grading | Phase A runs `grader.grade build` as `nobody` (`65534:65534`) with `/opt/mario-eval/reference`, `/opt/mario-eval/corpus`, and `/tests` `chmod 700 root:root` (verified by a runtime privilege self-check) + fail-closed `strace -f -v -s 256` syscall audit (capturing `execve`/`execveat` `LD_PRELOAD=`, `AF_INET`/`AF_INET6`/`AF_UNIX`, `sendto`/`sendmsg`, `openat`/`chdir`, and `EACCES`/`EPERM`); Phase B loads only sealed ROMs (`--built`) as `root` and drops to UID `65534` for `gcc -E`. |
| Harness tampering, linker `--defsym` wrapping, or `#ifdef PLAY` behavioral splits | Canonical SHA-256 check on `mev.c`/`mev.h`/`rom_header.s`/`boot.s`, protected `#ifdef PLAY` block hashes, ELF->ROM byte verification, post-build `.o`/`.a` object & archive symbol audits (banning non-canonical `T`/`D`/`B`/`C`/`W`/`w`/`V`/`v` definitions of `mev_*`/`sMev*`/`thread1_idle`), ISViewer PC-range verification, and dual-boot `PLAY=1` runtime smoke. |
| Dropping audio, video, or physics to fake speedups | Strict per-frame gameplay/actor/camera equivalence, pixel + 16×16 block-SSIM video gate, stereo SNR + log-mel audio gate, active RSP audio DMA check, and 30-patch calibration suite (good optimizations + adversarial cheat patches). |
| Infra failure silently recorded as candidate `0.0` | Missing verifier assets, missing `llvmpipe` Vulkan ICD, surviving UID `65534` processes after 5-pass SIGKILL reap, or privilege-check failures exit non-zero (`exit 2`) loudly without emitting a candidate reward file. |
| Security-log wipe, unauthenticated build sidecar, dead runtime tools, or prefilter desync (`v6.6`) | `mev-builder` has **zero** `/var/log/mev` mount and returns bounded structured security events in-band (JSON errors + tar `manifest.json`) so `mev-grader` is the **sole writer** to `/var/log/mev/security_events.jsonl`; `mev-builder` requires constant-time shared-secret `X-Mev-Builder-Token` (`MEV_REQUIRE_BUILDER_TOKEN=1`); `/opt/mario-eval/runtime` preserves full relative paths (including `ido-static-recomp/build/out/cc`) in builder, Harbor verifier, and `mario-eval` images (`0555 root:root`, fail-closed under `MEV_REQUIRE_RUNTIME_TOOLS=1`); `fast_video.cpp` prefilter syncs `##`, `_Pragma`, `__attribute__`, `alias`, `0xB3`/`0x13`, `\x40`/`\100` with `_expand_macros_audit` (`-DVERSION_US=1 -DTARGET_N64=1`, optional `-DPLAY=1` pass, VBlank/`PLAY` checks, fail-closed timeout/crash); Phase A seals all 5 handoff files (`built.z64`, `play.z64`, `built.isv.json`, `built.idle.json`, `built.meta.json`) into `handoff.sha256` verified in Phase B; `Makefile` bans `override` across all toolchain/build vars, drops `EMULATOR`/`LOADER`/`PRINT` recipe prefixes, restricts `$(PYTHON)` recipes to canonical SM64 build scripts, and fails closed on toolchain pinning. |

## Running a Harbor or 24-hour agent evaluation

```sh
# Harbor (separate clean-room verifier, passes `harbor lint` with 0 findings):
harbor lint harbor/mario-eval
# Local public-only smoke runs (override MEV_REQUIRE_HELDOUT=1 default when no private held-out dir is mounted):
harbor run --path harbor/mario-eval --agent nop --verifier-env MEV_REQUIRE_HELDOUT=0
harbor run --path harbor/mario-eval --agent oracle --verifier-env MEV_REQUIRE_HELDOUT=0
# Private held-out host evaluation (mount /private/replays into verifier and point MEV_HELDOUT_DIR):
#   MEV_HELDOUT_DIR=/private/replays MEV_REQUIRE_HELDOUT=1 harbor run --path harbor/mario-eval ...

# 24-hour multi-checkpoint agent run:
cd quickstart && cp -n .env.example .env && docker compose up -d
MEV_REFERENCE_DIR=/private/reference \
AGENT_CMD='claude -p --dangerously-skip-permissions' \
  ./run-agent.sh --hours 24 --profile console --heldout /private/replays

# Grade a live or stopped container directly from the host at any time:
MEV_REFERENCE_DIR=/private/reference \
  ../scripts/grade.sh --from-container ../results/live-check --heldout /private/replays

# Audit environment integrity, compute statistical CIs, and export ATIF-v1.8 trajectories:
python3 scripts/env_audit.py
python3 scripts/stats.py results/
python3 tools/export_atif.py results/<run-dir>
```

## Layout

| path | what |
|------|------|
| `sm64/` | Super Mario 64 setup, deterministic harness (`mev.c`/`mev.h`), seeded multi-course/act replay generator, 30-patch Kaze & adversarial calibration suite |
| `spec/` | `MEASUREMENT.md` counter spec + `vendor-n64brew.sh` & SHA-256-verified offline N64brew Wiki hardware docs (`spec/n64brew/`) |
| `runner/` | Pinned `ares` commit, CPU/RSP/RDP/RDRAM instrumentation patch, `n64run` frontend |
| `toolchain/` | Hash-pinned MIPS64 GCC cross-compiler image |
| `grader/` | SM64 grader (`precompute`, `build`, `grade`, `export-public`), canonical `thresholds.json`, and `-O3` C++ gate & ELF/prefilter verifier (`fast_video.cpp`) |
| `quickstart/` | Leak-hardened agent container (`TASK.md`, read-only `/task/spec`), separate Harbor verifier (`harbor-verifier/`), builder/grader sidecars, smoke test, egress proxy, 24-hour supervisor |
| `harbor/` | Harbor `schema_version = "1.4"` task package (`task.toml`, `instruction.md`, `environment/`, `solution/`, `tests/`), `manifest.json`, `trial-analysis.toml` |
| `scripts/` | Build/grade/calibrate orchestration (`build-images.sh`, `grade.sh`, `precompute.sh`), `env_audit.py`, `stats.py`, `mytkowicz_audit.py`, `verify_manifest.py`, `check_spec_parity.py` |
| `tools/` | `mev` in-container CLI & HTTP sidecars (`mev_client.py`, `mev.py`, `mev_builder_server.py`, `mev_grader_server.py`), PC/cache-line `symbolize.py`, `extract_economics.py`, `export_atif.py` (ATIF-v1.8) |
| `docs/` | `BETTERBENCH.md`, `LEADERBOARD_SETUP.md` (OBR setup & confounds checklist), `human-baseline-protocol.md` |
| `site/` | Static website & FPS/speedup chart generator (`python3 site/build.py site/dist`) |
