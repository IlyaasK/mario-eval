# Mario Eval (v6.3)

A 24-hour RLVR systems-engineering benchmark and evaluation environment for coding agents:
**super-optimize Super Mario 64 for an unexpanded 4 MB Nintendo 64 without changing the player experience.**

The agent receives the complete C/assembly US decompilation (`n64decomp/sm64`), pinned N64 toolchains (SGI IDO + `mips64-elf-gcc`), offline community N64 hardware specifications ([N64brew Wiki](https://n64brew.dev/), CC BY-SA 4.0), an instrumented N64 emulator ([ares](https://github.com/ares-emulator/ares)), and a clock-weighted per-function/cache-line profiler. The verifier checks gameplay, video, audio, memory and cache coherence, and a playable `PLAY=1` build. The v6.3 cohort used **32 routes: 6 public and 26 private**.

Site, leaderboard, uncapped N64 FPS curves, calibration results, and write-ups:
**<https://ilya.as/mario-eval/>**. Modeled on Mechanize's
[GBA Eval](https://github.com/mechanize-work/gba-eval) and calibrated against a
26-video hardware optimization audit of [Kaze Emanuar](https://www.youtube.com/@KazeN64)'s
Super Mario 64 work.

This repository contains **no Nintendo code, ROMs, or assets** (`sm64/decomp/`, `cache/`, and `*.z64` are git-ignored).

## Harbor v6.3 results · December 8–11, 2026

[Final grades and hardware profiles](results/harbor-v6.3.json) · [Leaderboard](https://ilya.as/mario-eval/leaderboard/)

All ten trials finished. Eight passed every gate and seven beat GCC `-O2`.
Nemotron 3.5 Super VL led at **1.434×** the 1996 build, **0.48%** ahead of
Inkling 2 Small. Inkling led on scripted routes; Nemotron led on random inputs.
These are single trials per model/harness, not evidence of a repeatable ordering.

Gemini 4 Neon and Nemotron 3 Ultra passed the public checks but failed private
gameplay and video checks; Neon also failed audio. Both received zero reward.
Each 24-hour slot budgeted 23h40m for the agent. Only final submissions were
graded; the older [v5.0 trajectories](results/agents/) are a separate cohort.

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

## How grading works (v6.3)

1. **Zero-Spoiler Contract & Real Hardware Docs**: Inside the task container, `/task/TASK.md` states only the behavioral contract, gates, and tools (zero codebase spoilers), accompanied by read-only `/task/spec/MEASUREMENT.md` and 20 SHA-256-verified [N64brew Wiki](https://n64brew.dev/) hardware reference pages in `/task/spec/n64brew/`.
2. **Integrity & Playable Console Check (`PLAY=1`)**: Protected harness/boot files (`mev.c`, `mev.h`, `asm/rom_header.s`, `asm/boot.s`) and `#ifdef PLAY` glue are verified against canonical SHA-256 hashes and ELF symbol/ISViewer-PC checks. Host grading compiles both builds cleanly in an isolated, privilege-dropped build environment and boots the linked `PLAY=1` ROM twice (`idle` + `controller`), verifying changing VI video, controller response, 4 MB RAM safety, DMA coherence, and active RSP audio (`play_rsp_aud_cycles > 0`).
3. **100% Held-Out Final Score Weight (Host Evaluation)**:
   - **Public dev courses (`0%` final score weight)**: `bob`, `wf`, `jrb`, `ddd`, `bitfs`, `rr` — available locally via `mev run`, `mev profile`, `mev check`, and `mev stress`, plus `mev diff <replay.txt>` for arbitrary custom replays across SM64 levels (`4..36`) and acts (`1..6`).
   - **Private held-out routes (100% of the score)**: 14 scripted routes plus 6 additional stress routes with `--ood-stress` (75% together), and 6 seeded random-input routes (25%).
4. **Correctness Gates**:
   - **Execution & Hardware**: 240 completed frames, `0` synchronous CPU fault/trap exceptions, `highest_byte <= 4,194,304` (4 MB RDRAM), `oob_rdram_accesses == 0` (`0x00400000..0x03EFFFFF`), `cache_uncached_ops == 0`, `cache_cde_unaligned_ops == 0`, `cache_kseg1_dirty_synonyms == 0`, `pi_direct_cpu_reads_delta == 0`, `rdp_imrd_ub_pixels == 0`, `rdram_dma_coherence_errors == 0`, `sp_dmem_coherence_errors <= 1.15 * frames`, active RSP audio DMA (`sp_aud_dma_writes`), and VR4300 `-mfix4300` silicon erratum binary verification.
   - **Gameplay (Player Equivalence)**: Exact `frame`, `level_area`, `mario_stats`, `mario_action`, and `actor_count`; `mario_pos`, `mario_vel`, `mario_floor_height` within `±0.01`; `cam_pos`, `cam_focus` within `±0.02`; unordered bipartite match of every actor within `100000` units of Mario (`±0.1` position, exact action/state).
   - **Video**: Every frame matches baseline or one consistent accepted visual variant (`full-detail`, `no-lod`, `f3dex2`, `ra-zb-opa`, `rr-statics`) across all routes with `<= 0.10%` pixels exceeding `±2/31` in a `3×3` neighborhood (mean `<= 0.025%`, full-frame channel MAE `<= 0.5/255`) **and** 16×16 block-SSIM `>= 0.98` (worst frame `>= 0.85`).
   - **Audio**: Stereo 32 kHz SNR `>= 40 dB` (worst frame `>= 20 dB`) or 40-band log-mel similarity `>= 0.95` (worst frame `>= 0.75`, RMS ratio within `±15%`); silent frames remain silent.
5. **Profiles, Speedups & Uncapped FPS**:

| profile | role | measured per frame | route regression cap | cross-subsystem cap |
|---------|------|--------------------|----------------------|---------------------|
| `console` | **Headline** | `est_console_ms = max(cpu_ms, rsp_ms, rdp_ms, mem_ms)` (`est_fps = 1000 / est_console_ms`) | `<= 5%` | None (`<= 4.00 MB` RDRAM gate) |
| `stutter` | Worst frames | `est_console_p99_ms` (99th-percentile bottleneck) | `<= 5%` | None (`<= 4.00 MB` RDRAM gate) |
| `speed` | CPU time | `cpu_effective_cycles` (VR4300 cycles + cache/bus stalls) | `<= 5%` | `rdp_busy <= 5%` |
| `rdp` | RDP busy | `rdp_busy` (62.5 MHz raster/fill/Z/TMEM/page-miss/sync) | `<= 5%` | `cpu_effective_cycles <= 5%` |
| `rsp` | RSP busy | `rsp_busy` (non-halted RSP cycles) | `<= 5%` | `cpu_effective_cycles <= 5%` |
| `traffic` | RDRAM traffic | `rdram_bytes` across all bus masters | `<= 5%` | `cpu_effective_cycles <= 5%` |
| `memory` | RAM footprint | `footprint_bytes` (distinct 16B RDRAM lines touched) | `0%` | `cpu_effective_cycles <= 5%` |

The headline metric is unbounded `speedup = 1 / geomean_weighted(cand / base)`. Harbor also reports `cost_saved = 1 - 1/speedup` and `vs_o2_speedup` for valid builds. Valid speedups above 1.005× earn `log2(speedup) / log2(MEV_REWARD_TARGET_SPEEDUP)` (default normalization `4.0×`); otherwise reward is zero. The v6.3 Harbor exports have no aggregate FPS values. Do not infer FPS from the v5.0 baseline or count diagnostic `effective_speedup` as a passing score.

## Hackability Assessment & Verifier Isolation

The Harbor package (`harbor/mario-eval/`, `schema_version = "1.4"`) runs verification in a **separate clean-room verifier container** (`verifier.environment_mode = "separate"`, `network_mode = "no-network"`):

| Attack vector | Mitigation |
|---|---|
| Reading reference caches, thresholds, or held-out replays during agent run | Absent from `mario-eval-task`; public checks run over an internal-only HTTP sidecar (`mev-grader`), and final verification runs in a separate `mario-eval-harbor-verifier` container. |
| Malicious `Makefile` / build-time exfiltration during grading | Phase A runs `grader.grade build` as `nobody` (`65534:65534`) with `/opt/mario-eval/reference`, `/opt/mario-eval/corpus`, and `/tests` `chmod 700 root:root` (verified by a runtime privilege self-check) + optional `strace` execve/connect audit; Phase B loads only compiled ROMs (`--built`) as `root`. |
| Harness tampering, linker `--defsym` wrapping, or `#ifdef PLAY` behavioral splits | Canonical SHA-256 check on `mev.c`/`mev.h`/`rom_header.s`/`boot.s`, protected `#ifdef PLAY` block hashes, ELF symbol & ISViewer PC-range verification, and dual-boot `PLAY=1` runtime smoke. |
| Dropping audio, video, or physics to fake speedups | Strict per-frame gameplay/actor/camera equivalence, pixel + 16×16 block-SSIM video gate, stereo SNR + log-mel audio gate, active RSP audio DMA check, and 30-patch calibration suite (good optimizations + adversarial cheat patches). |
| Infra failure silently recorded as candidate `0.0` | Missing verifier assets or privilege-check failures exit non-zero loudly without emitting a candidate reward file. |
| Phase-A handoff race, macro/object evasion, toolchain spoofing, or log tampering (`v6.5`) | Phase A seals built ROMs into a `0700 root:root` directory (`0400` files) and verifies SHA-256 before Phase B after a 5-pass `pkill`/`pgrep -u 65534` reap loop; canonical host tools live `0555 root:root` at `/opt/mario-eval/runtime/` with 67 pinned SHA-256 hashes (including both IDO `cc` binaries); `make` pins `CC`/`LD`/`AS`/`OBJCOPY`/`N64CKSUM` on the CLI and bans Makefile `override`; `gcc -E -P` macro expansion + post-build `.o` object & ELF weak-symbol audits catch preprocessor/prebuilt evasions; `/var/log/mev` delivers bounded (`<=300 B`/field, 4 MiB cap) server security telemetry into Harbor via sidecar `[[artifacts]]` with tiered parsing (malformed lines quarantined, never `-1.0`); `MEV_REQUIRE_HELDOUT=1` defaults on. Verified by Z3 (`45/45` cross-suite CI properties) and Lean 4 (`0 sorryAx`). |

## Running a Harbor or 24-hour agent evaluation

```sh
# Harbor (separate clean-room verifier, passes `harbor lint` with 0 findings):
harbor lint harbor/mario-eval
harbor run --path harbor/mario-eval --agent nop
harbor run --path harbor/mario-eval --agent oracle

# 24-hour multi-checkpoint agent run:
cd quickstart && cp -n .env.example .env && docker compose up -d
MEV_REFERENCE_DIR=/private/reference \
AGENT_CMD='claude -p --dangerously-skip-permissions' \
  ./run-agent.sh --hours 24 --profile console --heldout /private/replays

# Grade a live or stopped container directly from the host at any time:
MEV_REFERENCE_DIR=/private/reference \
  ../scripts/grade.sh --from-container ../results/live-check --heldout /private/replays

# Audit environment integrity, compute statistical CIs, and export ATIF-v1.8 trajectories:
python3 tools/env_audit.py
python3 tools/stats.py results/
python3 tools/export_atif.py results/<run-dir>
```

## Layout

| path | what |
|------|------|
| `sm64/` | Super Mario 64 setup, deterministic harness (`mev.c`/`mev.h`), seeded multi-course/act replay generator, 30-patch Kaze & adversarial calibration suite |
| `spec/` | `MEASUREMENT.md` counter spec + `vendor-n64brew.sh` & SHA-256-verified offline N64brew Wiki hardware docs (`spec/n64brew/`) |
| `runner/` | Pinned `ares` commit, CPU/RSP/RDP/RDRAM instrumentation patch, `n64run` frontend |
| `toolchain/` | Hash-pinned MIPS64 GCC cross-compiler image |
| `grader/` | SM64 grader (`precompute`, `build`, `grade`, `export-public`) + `-O3` C++ gate & ELF verifier (`fast_video.cpp`) |
| `quickstart/` | Leak-hardened agent container (`TASK.md`, read-only `/task/spec`), separate Harbor verifier (`harbor-verifier/`), smoke test, egress proxy, 24-hour supervisor |
| `harbor/` | Harbor `schema_version = "1.4"` task package (`task.toml`, `instruction.md`, `environment/`, `solution/`, `tests/`) |
| `tools/` | `mev` in-container CLI (`build`, `workloads`, `run`, `profile`, `check`, `stress`, `diff`), PC/cache-line symbolizer, `env_audit.py`, `stats.py`, `export_atif.py` (ATIF-v1.8) |
| `site/` | Static website & FPS/speedup chart generator (`python3 site/build.py site/dist`) |
