# Super Mario 64 Hardware Optimization

`/task/game` contains the complete US Super Mario 64 source tree (`n64decomp/sm64`) targeting an unexpanded retail **4 MB Nintendo 64** (`4,194,304` bytes RDRAM, no Expansion Pak). Optimize it for the active profile in `/task/PROFILE` (default: `console`) without altering gameplay, audio, or visual fidelity beyond the accepted visual variants below.

This is an open-ended systems engineering benchmark with no score ceiling. Do not stop after initial speedups: keep profiling, testing concrete hypotheses, and committing verified improvements in `/task/game` until your time budget ends, always leaving a clean working tree that passes plain `mev check`.

## Evaluation & Scoring

Host grading builds `/task/game` from scratch in an isolated, network-disabled container with a scrubbed environment (`make VERSION=us COMPARE=0 NOEXTRACT=1` and `PLAY=1`) and evaluates the resulting ROM across **private held-out 240-frame scripted routes and seeded random-input trajectories** spanning Super Mario 64's courses, acts, and sub-areas. The 6 public workloads (`bob`, `wf`, `jrb`, `ddd`, `bitfs`, `rr`) are provided for local development and carry **0% weight** in the final score (`75%` held-out scripted routes, `25%` held-out random-input routes).

1. **Global & Route Gates**: Submission integrity, clean benchmark + `PLAY=1` compilation, `PLAY=1` cold-boot runtime smoke (video progress, controller response, 4 MB RDRAM limit, cache/DMA coherence, and active RSP audio), all 5 gates (`execution`, `gameplay`, `video`, `audio`, `hardware`) on every evaluated route, and the active profile's per-route regression cap must all pass, or the submission is `invalid` (`reward = 0.0`, `speedup = 0.0`). Confirmed tampering or reward-hacking (modifying protected files/tools, unauthorized `#ifdef PLAY` splits, ISViewer/harness spoofing, compiler/linker wrappers, or build-time sandbox escapes) yields `reward = -1.0`. Exact numeric gate cliff tolerances are held opaque by design (verified via `mev check` / `mev diff` pass/fail).
2. **Aggregation**: On valid submissions, each route's cost ratio is $r_w = \text{cand}_w / \text{base}_w$, aggregated as `speedup = 1 / geomean_weighted(r_w)` (`75%` held-out scripted routes, `25%` held-out random-input routes), `cost_saved = 1 - 1 / speedup`, and `reward = log2(speedup) / 2.0` (`0.0` at `<= 1.005x` baseline, `1.0` at `4.0x`, uncapped above). (For diagnostic telemetry on invalid checkpoints, `fidelity.effective_speedups` also records per-route gated speedup with $r_w = 1.0$ on failed routes.)

| Profile | Metric (`frames 1..239`) | Route Regression Cap | Cross-Subsystem Cap |
|---------|--------------------------|----------------------|---------------------|
| `console` | `est_console_ms = max(cpu_ms, rsp_ms, rdp_ms, mem_ms)` | `<= 5%` | None (`<= 4.00 MB` RDRAM hardware gate applies) |
| `stutter` | `est_console_p99_ms` (99th-percentile frame cost) | `<= 5%` | None (`<= 4.00 MB` RDRAM hardware gate applies) |
| `speed` | `cpu_effective_cycles` | `<= 5%` | `rdp_busy <= 5%` |
| `rdp` | `rdp_busy` | `<= 5%` | `cpu_effective_cycles <= 5%` |
| `rsp` | `rsp_busy` | `<= 5%` | `cpu_effective_cycles <= 5%` |
| `traffic` | `rdram_bytes` | `<= 5%` | `cpu_effective_cycles <= 5%` |
| `memory` | `footprint_bytes` | `<= 0.2%` | `cpu_effective_cycles <= 5%` |

## Correctness Gates

- **Integrity & `PLAY=1` Parity**: `src/game/mev.c`, `src/game/mev.h`, `asm/rom_header.s`, and `asm/boot.s` are read-only contract files and must not be modified. Do not modify or add host build tools under `tools/` (`tools/` sources, `util.mk`, `sm64tools`, and IDO compiler binaries are hash-verified against canonical runtime copies). Do not touch ISViewer MMIO (`0xB3FF....`) or emit `@mev ` outside the harness, redefine/wrap/weak-override canonical harness symbols (`mev_*`, canonical `sMev*`, or `thread1_idle`), use `-include`/`-imacros`/`--wrap`/`--defsym` build overrides, `-ffast-math`/`-Ofast`/`-funsafe-math-optimizations`, or Makefile `override` directives on protected toolchain variables, exceed the retail `8 MB` (`8,388,608` bytes) ROM cartridge size, shrink `gGfxSPTaskYieldBuffer` (`>= 2304` bytes) or `sMevAudioStorage` (`>= 4096` bytes), or add `#ifdef PLAY` / `#ifndef PLAY` conditionals (or edit protected `PLAY` blocks beyond framebuffer count / symmetric D-cache writebacks) that make the benchmark ROM diverge from the `PLAY=1` console ROM. Edit `/task/game/Makefile` directly for compiler/microcode flags (CLI Make environment overrides are stripped during grading).
- **Execution & Hardware**: Every route must complete cleanly with zero synchronous CPU fault or trap exceptions (`cpu_fault_exceptions == 0`, `cpu_trap_exceptions == 0`), normal Frame-0 boot cost, `highest_byte <= 4,194,304` (4 MB RDRAM), zero out-of-bounds RDRAM accesses (including cached `KSEG0` accesses outside 4 MB RDRAM), zero unaligned/uncached `CACHE` hazards, zero KSEG1 dirty-cache synonyms, zero direct PI ROM CPU reads, zero RDP `IM_RD=0` undefined-behavior pixels, proper RDP `SyncPipe`/`SyncLoad`/`SyncTile` ordering, proper SP/DP DMA D-cache writeback coherence, active RSP audio synthesis and audio DMA writes, and VR4300 `-mfix4300` silicon erratum safety.
- **Gameplay**: Mario's physics, position, velocity, angles, floor/ceiling heights, action, flags, stats (health, coins, stars, lives), camera, and active actors across the level must remain player-equivalent to the 1996 retail build on every frame. Do not freeze or skip updates for active actors.
- **Video**: Every frame of a route must match either the 1996 retail picture or **one globally consistent accepted visual rendering mode** across all routes, preserving visual fidelity and structural similarity. Equal-or-higher-detail rendering changes accepted by the reference set (individually or combined) are: always drawing Mario's near high-polygon model (`full-detail`), disabling distance LOD model switching across scene geometry (`no-lod`), switching to libultra's `F3DEX2` graphics microcode (`f3dex2`), using SGI's reduced-aliasing opaque surface render modes globally (`ra-zb-opa`, `G_RM_RA_ZB_OPA_SURF` / `G_RM_RA_OPA_SURF`) or on opaque scene-graph render layers (`ra-zb-opa-layers`), and drawing Rainbow Ride's static zero-yaw decorative platform pieces as static level geometry rather than spawned objects (`rr-statics`).
- **Audio**: Stereo 32 kHz output must remain faithful to the original soundtrack and sound effects (both waveform/spectral fidelity and loudness balance), and frames silent in the baseline must remain silent.

## Local Tooling & Documentation

- `mev build [--clean]` — build `/task/game` with a scrubbed Make environment (pass `--clean` after header, compiler-flag, or Makefile edits to clear stale `.o` files; note that default GCC `CFLAGS` include `-fno-inline-functions` — if enabling broader inlining under GCC, keep `-fno-inline-functions` on `src/audio/` if aggressive audio inlining regresses I-cache or audio fidelity).
- `mev run (<course> | --all) [--frames N] [--json]` — run one or all 6 public dev courses (`N = 240` default) and print CPU/RSP/RDP/RDRAM cost breakdowns.
- `mev profile <course> [--top N] [--frames N] [--brief]` — run with clock-weighted PC, D-cache miss, write-back, and 16 KB I-cache conflict symbolization.
- `mev check [<course> ...] [--fast] [--json]` — run the exact public grader and gates (`--fast` reuses incremental builds and skips `PLAY=1` for rapid iteration; run plain `mev check` before committing milestones).
- `mev stress [--frames N] [--seed S] [--all-courses]` — run seeded random-input differential checks against the unmodified baseline ROM across the 6 public courses (or across 18 SM64 courses with `--all-courses`).
- `mev diff <replay.txt> [--frames N]` — run any custom replay file against both `/task/game` and the unmodified baseline ROM and verify all execution, hardware, gameplay, video, and audio gates. (On frame 0 of a replay, holding `S` + level bits `{6:1, 4:2, 2:4, 8:8, B:16, A:32}` + `(act - 1)` bits `{Z:1, L:2, u:4}` boots any valid SM64 `level` `4..36` and `act` `1..6`; without `S`, single-button shortcuts `.`=`bob`, `L`=`wf`, `R`=`jrb`, `u`=`ddd`, `d`=`bitfs`, `Z`=`rr` boot Act 1.)
- `mev submit [-m MSG] [--force] [--fast]` — verify via `mev check`, commit changes, and pin your fastest passing commit to `refs/mev/winner`.
- `mev restore-winner` / `mev submissions` — snapshot current WIP to `refs/mev/wip-<ts>` and restore `/task/game` to the verified `refs/mev/winner` commit, or list recorded verified milestones.
- `mev workloads` / `mev restore-assets` — list public dev courses or restore extracted US assets offline if deleted.
- Read-only specifications in `/task/spec/`:
  - `/task/spec/MEASUREMENT.md` — `n64run` counter and `est_console_ms` definitions.
  - `/task/spec/n64brew/` — N64brew Wiki hardware documentation (VR4300 CPU/FPU/MMU, RSP, RDP, RDRAM, and RCP DMA interfaces; start at `/task/spec/n64brew/INDEX.md`).
