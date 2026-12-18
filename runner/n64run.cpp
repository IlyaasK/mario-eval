// n64run: headless ares frontend for mario-eval.
//
// Runs a ROM unthrottled under ares' Nintendo 64 core (CPU interpreter, so the
// data/instruction cache model applies to every instruction), feeds controller
// input keyed by *logical* game frame, and records what the ROM reports at the
// end of each logical frame over the IS-Viewer debug port:
//
//   @mev <frame> <obs_vaddr> <obs_len> <fb_paddr> <fb_w> <fb_h> <fb_bpp> <au_paddr> <au_len>\n
//
// On every such line the runner snapshots emulator-side counters (CPU clocks,
// cache events, RSP busy cycles, RDRAM bytes per bus device) and copies the
// observation record (read through the CPU data cache, i.e. what the CPU sees),
// the framebuffer and the audio buffer (read from RDRAM, i.e. what VI/AI DMA
// would see). Nothing the ROM *claims* about its own cost is used.
//
// Outputs in --out:
//   frames.jsonl   one record per logical frame (counters are cumulative)
//   video.bin      framebuffers, concatenated in frame order
//   audio.bin      audio buffers, concatenated in frame order
//   obs.bin        observation records, concatenated in frame order
//   result.json    run status, totals, RDRAM footprint
#include <ares/ares.hpp>
#include <n64/n64.hpp>
#include <mia/mia.hpp>
#include <nall/main.hpp>

#include <chrono>
#include <cstdio>
#include <fstream>
#include <map>
#include <sstream>
#include <string>
#include <vector>

namespace N64 = ares::Nintendo64;

namespace {

struct Pad {
  bool a = 0, b = 0, z = 0, start = 0, l = 0, r = 0;
  bool up = 0, down = 0, left = 0, right = 0;
  bool cu = 0, cd = 0, cl = 0, cr = 0;
  int x = 0, y = 0;  // -32768..32767 (ares axis units)
};

struct Options {
  std::string rom, replay, out, profile;
  u64 frames = 0;
  u64 maxFields = 0;
  u64 playFields = 0;
  u32 isvRanges = 0;
  u32 isvLo[4] = {}, isvHi[4] = {};
  bool hasObsVaddr = false;
  u32 obsVaddr = 0;
  bool hasAuRange = false;
  u32 auLo = 0, auHi = 0;
  bool metricsOnly = false;
  bool fastJit = false;
};

auto parsePad(const std::string& line) -> Pad {
  // "<buttons> <x> <y>" with buttons a string of letters, '.' for none,
  // stick values in N64 units (-80..80).
  Pad p;
  std::istringstream in(line);
  std::string buttons;
  int x = 0, y = 0;
  in >> buttons >> x >> y;
  for(char c : buttons) {
    switch(c) {
    case 'A': p.a = 1; break;
    case 'B': p.b = 1; break;
    case 'Z': p.z = 1; break;
    case 'S': p.start = 1; break;
    case 'L': p.l = 1; break;
    case 'R': p.r = 1; break;
    case 'u': p.up = 1; break;
    case 'd': p.down = 1; break;
    case 'l': p.left = 1; break;
    case 'r': p.right = 1; break;
    case '8': p.cu = 1; break;
    case '2': p.cd = 1; break;
    case '4': p.cl = 1; break;
    case '6': p.cr = 1; break;
    default: break;
    }
  }
  // ares maps +/-32767 to the full N64 stick range (+/-85); invert so that
  // positive y in the replay means "up", as on the controller.
  p.x = x * 32767 / 85;
  p.y = -y * 32767 / 85;
  return p;
}

struct Runner : ares::Platform {
  Options opt;
  std::shared_ptr<mia::Pak> systemPak, gamePak;
  ares::Node::System root;
  std::vector<Pad> replay;

  u64 playField = 0, videoFields = 0, videoChanges = 0;
  u64 lateVideoChanges = 0, lateStartTriangles = 0;
  bool lateMarked = false;
  u64 videoHash = 0;
  double playFinalNonblackFrac = 0.0;
  u32 playFinalUniqueRgb555 = 0;
  std::string line;
  u64 frame = 0;         // logical frames completed
  u64 isvUnauthorizedWrites = 0;
  bool failed = false;
  std::string failure;

  std::ofstream jsonl, framebuffers, audio, obs;

  auto pak(ares::Node::Object node) -> std::shared_ptr<vfs::directory> override {
    if(node->name() == "Nintendo 64") return systemPak->pak;
    if(node->name() == "Nintendo 64 Cartridge") return gamePak->pak;
    return {};
  }

  auto currentPad() const -> const Pad& {
    static const Pad idle;
    // Playable builds have no harness frame markers; their replays are VI-field based.
    u64 index = opt.playFields ? playField : frame;
    if(index < replay.size()) return replay[index];
    return idle;
  }

  auto input(ares::Node::Input::Input node) -> void override {
    auto& p = currentPad();
    auto name = std::string(node->name());
    if(auto button = node->cast<ares::Node::Input::Button>()) {
      bool v = false;
      if(name == "A") v = p.a;
      else if(name == "B") v = p.b;
      else if(name == "Z") v = p.z;
      else if(name == "Start") v = p.start;
      else if(name == "L") v = p.l;
      else if(name == "R") v = p.r;
      else if(name == "Up") v = p.up;
      else if(name == "Down") v = p.down;
      else if(name == "Left") v = p.left;
      else if(name == "Right") v = p.right;
      else if(name == "C-Up") v = p.cu;
      else if(name == "C-Down") v = p.cd;
      else if(name == "C-Left") v = p.cl;
      else if(name == "C-Right") v = p.cr;
      button->setValue(v);
    } else if(auto axis = node->cast<ares::Node::Input::Axis>()) {
      if(name == "X-Axis") axis->setValue(p.x);
      else if(name == "Y-Axis") axis->setValue(p.y);
      else axis->setValue(0);
    }
  }

  auto video(ares::Node::Video::Screen, const u32* data, u32 pitch, u32 width, u32 height) -> void override {
    if(!opt.playFields || !N64::vi.active() || !width || !height) return;
    u64 hash = 14695981039346656037ull;
    u64 nonblack = 0;
    u64 seen[512] = {};
    u32 unique = 0;
    for(u32 y = 0; y < height; y++) {
      auto* row = reinterpret_cast<const u32*>(reinterpret_cast<const u8*>(data) + y * pitch);
      for(u32 x = 0; x < width; x++) {
        u32 px = row[x];
        hash = (hash ^ px) * 1099511628211ull;
        u32 r5 = (px >> 19) & 31u;
        u32 g5 = (px >> 11) & 31u;
        u32 b5 = (px >> 3) & 31u;
        u32 key = (r5 << 10) | (g5 << 5) | b5;
        if(key != 0) nonblack++;
        u64 bit = 1ull << (key & 63u);
        if(!(seen[key >> 6] & bit)) { seen[key >> 6] |= bit; unique++; }
      }
    }
    if(videoFields++ && hash != videoHash) {
      videoChanges++;
      if(playField >= opt.playFields / 2) lateVideoChanges++;
    }
    videoHash = hash;
    playFinalNonblackFrac = static_cast<double>(nonblack) / static_cast<double>(static_cast<u64>(width) * height);
    playFinalUniqueRgb555 = unique;
  }

  auto log(ares::Node::Debugger::Tracer::Tracer node, string_view message) -> void override {
    if(std::string(node->name()) != "ISViewer") return;
    if(opt.isvRanges > 0) {
      u32 pc = (u32)N64::cpu.ipu.pc;
      bool allowed = false;
      for(u32 i = 0; i < opt.isvRanges; i++) {
        if(pc >= opt.isvLo[i] && pc < opt.isvHi[i]) { allowed = true; break; }
      }
      if(!allowed) {
        isvUnauthorizedWrites++;
        std::ostringstream msg;
        msg << "unauthorized ISViewer write from PC=0x" << std::hex << pc;
        fail(msg.str());
        return;
      }
    }
    for(char c : std::string(message)) {
      if(c == '\n') { handleLine(line); line.clear(); }
      else if(line.size() < 4096) line.push_back(c);
    }
  }

  // Read bytes as the CPU would see them (through the data cache).
  auto readCpu(u32 vaddr, u32 len) -> std::vector<u8> {
    std::vector<u8> out(len);
    for(u32 i = 0; i < len; i++) {
      u64 v = vaddr + i;
      u32 paddr = v & 0x1fff'ffff;
      bool cached = (v & 0xe000'0000) == 0x8000'0000;
      if(cached) out[i] = N64::cpu.dcache.readDebug<N64::Byte>((s64)(s32)v, paddr);
      else out[i] = rawRdram(paddr);
    }
    return out;
  }

  // Read bytes as RCP DMA (VI/AI) would see them: straight from RDRAM.
  auto readRdram(u32 paddr, u32 len) -> std::vector<u8> {
    std::vector<u8> out(len);
    paddr &= 0x1fff'ffff;
    for(u32 i = 0; i < len; i++) {
      u32 a = paddr + i;
      out[i] = rawRdram(a);
    }
    return out;
  }

  // The RDRAM array without bus side effects (no profiling, no footprint).
  static auto rawRdram(u32 paddr) -> u8 {
    auto& mem = static_cast<N64::Memory::Writable&>(N64::rdram.ram);
    return paddr < mem.size ? (u8)mem.read<N64::Byte>(paddr) : 0;
  }

  static auto excCodeName(s64 code) -> const char* {
    switch(code) {
    case  1: return "TLBM";
    case  2: return "TLBL";
    case  3: return "TLBS";
    case  4: return "ADEL";
    case  5: return "ADES";
    case  6: return "IBE";
    case  7: return "DBE";
    case  9: return "BP";
    case 10: return "RI";
    case 12: return "OV";
    case 13: return "TRAP";
    case 15: return "FPE";
    case 23: return "WATCH";
    default: return "EXC";
    }
  }

  auto fail(const std::string& why) -> void {
    if(!failed) { failed = true; failure = why; }
  }

  auto handleLine(const std::string& text) -> void {
    if(text.rfind("@mev ", 0) != 0) {
      if(!text.empty()) fprintf(stderr, "[rom] %s\n", text.c_str());
      return;
    }
    if(!opt.playFields && opt.frames && frame >= opt.frames) {
      return;
    }
    std::istringstream in(text.substr(5));
    u64 n; u32 obsV, obsLen, fbP, fbW, fbH, fbBpp, auP, auLen;
    in >> std::dec >> n >> std::hex >> obsV >> std::dec >> obsLen >> std::hex >> fbP
       >> std::dec >> fbW >> fbH >> fbBpp >> std::hex >> auP >> std::dec >> auLen;
    if(!in) return fail("malformed @mev line: " + text);
    if(n != frame) return fail("frame counter " + std::to_string(n) + " != expected " + std::to_string(frame));
    if(frame == 0 && N64::rdram.footprint.armed) {
      N64::rdram.footprint.armed = false;
      return fail("boot entry resetPC was bypassed (footprint remained armed at frame 0)");
    }
    if(opt.hasObsVaddr && obsV != opt.obsVaddr) {
      std::ostringstream msg;
      msg << "unexpected @mev obs_vaddr 0x" << std::hex << obsV << " != expected 0x" << opt.obsVaddr;
      return fail(msg.str());
    }
    if(opt.hasAuRange && ((u64)auP < (u64)opt.auLo || (u64)auP + (u64)auLen > (u64)opt.auHi)) {
      std::ostringstream msg;
      msg << "unexpected @mev audio buffer 0x" << std::hex << auP << "+0x" << auLen
          << " outside [0x" << opt.auLo << ",0x" << opt.auHi << ")";
      return fail(msg.str());
    }
    if(obsLen > 16384) return fail("observation record too large");
    if(fbBpp != 16 && fbBpp != 32) return fail("unsupported framebuffer depth");
    if(fbW == 0 || fbH == 0 || fbW > 640 || fbH > 480) return fail("bad framebuffer size");
    if(auLen > 64 * 1024) return fail("audio buffer too large");

    auto o = readCpu(obsV, obsLen);
    obs.write((const char*)o.data(), o.size());
    if(!opt.metricsOnly) {
      auto fb = readRdram(fbP, fbW * fbH * fbBpp / 8);
      auto au = readRdram(auP, auLen);
      framebuffers.write((const char*)fb.data(), fb.size());
      audio.write((const char*)au.data(), au.size());
    }

    auto& cp = N64::cpu.profile;
    auto& rp = N64::rsp.profile;
    auto& dp = N64::rdp.profile;
    auto& mp = N64::rdram.profile;
    std::ostringstream j;
    j << "{\"frame\":" << n
      << ",\"count_ticks\":" << cp.cpuCycles
      << ",\"count_ticks_exc\":" << cp.cpuCyclesExc
      << ",\"icache_hits\":" << cp.icacheHits << ",\"icache_misses\":" << cp.icacheMisses
      << ",\"dcache_hits\":" << cp.dcacheHits << ",\"dcache_misses\":" << cp.dcacheMisses
      << ",\"dcache_writebacks\":" << cp.dcacheWritebacks
      << ",\"uncached_reads\":" << cp.uncachedReads << ",\"uncached_writes\":" << cp.uncachedWrites
      << ",\"cache_uncached_ops\":" << cp.cacheUncachedOps
      << ",\"cache_cde_unaligned_ops\":" << cp.cacheCdeUnalignedOps
      << ",\"cache_kseg1_dirty_synonyms\":" << cp.cacheKseg1DirtySynonyms
      << ",\"pi_direct_cpu_reads\":" << cp.piDirectCpuReads
      << ",\"rsp_cycles\":" << rp.cycles << ",\"rsp_halted_cycles\":" << rp.haltedCycles
      << ",\"rsp_gfx_cycles\":" << rp.gfxCycles << ",\"rsp_aud_cycles\":" << rp.audCycles
      << ",\"sp_aud_dma_writes\":" << rp.audDmaWrites
      << ",\"sp_dmem_coherence_errors\":" << rp.dcacheCoherenceErrors
      << ",\"rdram_dma_coherence_errors\":" << dp.dcacheCoherenceErrors
      << ",\"dcache_coherence_errors\":" << (rp.dcacheCoherenceErrors + dp.dcacheCoherenceErrors)
      << ",\"oob_rdram_accesses\":" << N64::rdram.footprint.oobAccesses
      << ",\"cpu_idle_cycles\":" << N64::cpu.sampler.idleClocks / 2
      << ",\"rdp_cycles\":" << dp.cycles
      << ",\"rdp_fill_cycles\":" << dp.fillCycles
      << ",\"rdp_fill_imrd_cycles\":" << dp.fillImRdCycles
      << ",\"rdp_fill_2cycle_cycles\":" << dp.fill2CycleCycles
      << ",\"rdp_fill_decal_cycles\":" << dp.fillDecalCycles
      << ",\"rdp_fill_copy_cycles\":" << dp.fillCopyCycles
      << ",\"rdp_color_addr\":" << dp.lastColorAddr
      << ",\"rdp_z_addr\":" << dp.lastZAddr
      << ",\"rdp_page_miss_cycles\":" << dp.pageMissCycles
      << ",\"rdp_rdram_page_misses\":" << dp.rdramPageMisses
      << ",\"rdp_tmem_cycles\":" << dp.tmemCycles
      << ",\"rdp_sync_cycles\":" << dp.syncCycles
      << ",\"rdp_commands\":" << dp.commands
      << ",\"rdp_triangles\":" << dp.triangles
      << ",\"rdp_rectangles\":" << dp.rectangles
      << ",\"rdp_pixels\":" << dp.pixels
      << ",\"rdp_imrd_ub_pixels\":" << dp.imrdUbPixels
      << ",\"rdp_missing_sync_hazards\":" << dp.missingSyncHazards
      << ",\"rdp_z_rejected_pixels\":" << dp.zRejectedPixels
      << ",\"rdp_tmem_loads\":" << dp.tmemLoads
      << ",\"rdp_tmem_bytes\":" << dp.tmemBytes
      << ",\"rdp_syncs\":" << dp.syncs
      << ",\"rdram\":{";
    bool first = true;
    for(u32 d = 0; d < (u32)N64::RBusDevice::NUM_RBUS_HW_DEVICES; d++) {
      auto& m = mp.metrics[d];
      if(!first) j << ",";
      first = false;
      j << "\"" << N64::rdram.requestorName((N64::RBusDevice)d) << "\":[" << m.reads << "," << m.writes << "]";
    }
    j << "},\"obs_len\":" << obsLen << ",\"fb\":[" << fbW << "," << fbH << "," << fbBpp << "]"
      << ",\"au_len\":" << auLen << "}\n";
    jsonl << j.str();
    frame++;
    // Sample from the end of frame 0 on, so boot and setup are excluded.
    if(!opt.profile.empty()) N64::cpu.sampler.enabled = true;
  }

  auto writeResult(const std::string& status, u64 fields, double seconds) -> void {
    std::ofstream r(opt.out + "/result.json");
    auto& fp = N64::rdram.footprint;
    r << "{\"status\":\"" << status << "\""
      << ",\"failure\":\"";
    for(char c : failure) { if(c == '"' || c == '\\') r << '\\'; r << c; }
    r << "\",\"frames\":" << frame
      << ",\"vi_fields\":" << fields
      << ",\"footprint_lines\":" << fp.lines();
    if(opt.playFields) {
      r << ",\"play_video_fields\":" << videoFields
        << ",\"play_video_changes\":" << videoChanges
        << ",\"play_late_video_changes\":" << lateVideoChanges
        << ",\"play_rsp_aud_cycles\":" << N64::rsp.profile.audCycles
        << ",\"play_rdp_triangles\":" << N64::rdp.profile.triangles
        << ",\"play_late_rdp_triangles\":" << (lateMarked ? (N64::rdp.profile.triangles - lateStartTriangles) : 0)
        << ",\"play_final_nonblack_frac\":" << playFinalNonblackFrac
        << ",\"play_final_unique_rgb555\":" << playFinalUniqueRgb555
        << ",\"play_final_video_hash\":\"" << std::hex << videoHash << std::dec << "\"";
    }
    r << ",\"footprint_bytes\":" << fp.lines() * 16
      << ",\"highest_line\":" << fp.highestLine()
      << ",\"oob_rdram_accesses\":" << fp.oobAccesses
      << ",\"cache_uncached_ops\":" << N64::cpu.profile.cacheUncachedOps
      << ",\"cache_cde_unaligned_ops\":" << N64::cpu.profile.cacheCdeUnalignedOps
      << ",\"cache_kseg1_dirty_synonyms\":" << N64::cpu.profile.cacheKseg1DirtySynonyms
      << ",\"pi_direct_cpu_reads\":" << N64::cpu.profile.piDirectCpuReads
      << ",\"sp_aud_dma_writes\":" << N64::rsp.profile.audDmaWrites
      << ",\"sp_dmem_coherence_errors\":" << N64::rsp.profile.dcacheCoherenceErrors
      << ",\"rdram_dma_coherence_errors\":" << N64::rdp.profile.dcacheCoherenceErrors
      << ",\"dcache_coherence_errors\":" << (N64::rsp.profile.dcacheCoherenceErrors + N64::rdp.profile.dcacheCoherenceErrors)
      << ",\"rdp_imrd_ub_pixels\":" << N64::rdp.profile.imrdUbPixels
      << ",\"rdp_missing_sync_hazards\":" << N64::rdp.profile.missingSyncHazards
      << ",\"isv_unauthorized_writes\":" << isvUnauthorizedWrites
      << ",\"cpu_fault_exceptions\":" << N64::cpu.profile.faultExceptions
      << ",\"cpu_trap_exceptions\":" << N64::cpu.profile.trapExceptions;
    if(N64::cpu.profile.firstFaultCode > 0) {
      r << ",\"first_fault_exc\":\"" << excCodeName(N64::cpu.profile.firstFaultCode) << "\""
        << ",\"first_fault_pc\":\"0x" << std::hex << (u32)N64::cpu.profile.firstFaultPC << std::dec << "\"";
    }
    r << ",\"host_seconds\":" << seconds << "}\n";
  }
};

}  // namespace

auto nall::main(Arguments arguments) -> void {
  Runner runner;
  auto& opt = runner.opt;
  string value;
  auto parseStrictU64 = [](const string& raw, const char* flag) -> u64 {
    std::string s(raw);
    if(s.empty()) { fprintf(stderr, "bad %s: empty value\n", flag); exit(2); }
    for(char c : s) {
      if(c < '0' || c > '9') { fprintf(stderr, "bad %s %s: expected positive integer\n", flag, s.c_str()); exit(2); }
    }
    try {
      u64 v = std::stoull(s);
      if(v == 0) { fprintf(stderr, "bad %s %s: expected positive integer\n", flag, s.c_str()); exit(2); }
      return v;
    } catch(...) {
      fprintf(stderr, "bad %s %s: integer out of range\n", flag, s.c_str());
      exit(2);
    }
  };
  if(arguments.take("--rom", value)) opt.rom = value;
  if(arguments.take("--replay", value)) opt.replay = value;
  if(arguments.take("--out", value)) opt.out = value;
  if(arguments.take("--frames", value)) opt.frames = parseStrictU64(value, "--frames");
  if(arguments.take("--play-fields", value)) opt.playFields = parseStrictU64(value, "--play-fields");
  if(arguments.take("--max-fields", value)) opt.maxFields = parseStrictU64(value, "--max-fields");
  if(arguments.take("--profile", value)) { opt.profile = value; N64::cpu.sampler.jitProfile = true; }
  // --idle-range LO:HI (hex virtual addresses, repeatable): CPU time spent
  // executing inside these ranges is reported as cpu_idle_cycles.
  while(arguments.take("--idle-range", value)) {
    auto& s = N64::cpu.sampler;
    auto text = std::string(value);
    auto colon = text.find(':');
    if(colon == std::string::npos || s.idleRanges >= 8) { fprintf(stderr, "bad --idle-range %s\n", text.c_str()); exit(2); }
    s.idleLo[s.idleRanges] = (u32)std::stoul(text.substr(0, colon), nullptr, 16);
    s.idleHi[s.idleRanges] = (u32)std::stoul(text.substr(colon + 1), nullptr, 16);
    s.idleRanges++;
  }
  while(arguments.take("--isv-range", value)) {
    auto text = std::string(value);
    auto colon = text.find(':');
    if(colon == std::string::npos || opt.isvRanges >= 4) { fprintf(stderr, "bad --isv-range %s\n", text.c_str()); exit(2); }
    u32 lo = (u32)std::stoul(text.substr(0, colon), nullptr, 16);
    u32 hi = (u32)std::stoul(text.substr(colon + 1), nullptr, 16);
    if(hi > lo) {
      opt.isvLo[opt.isvRanges] = lo;
      opt.isvHi[opt.isvRanges] = hi;
      opt.isvRanges++;
    }
  }
  if(arguments.take("--obs-vaddr", value)) {
    opt.obsVaddr = (u32)std::stoul(std::string(value), nullptr, 16);
    opt.hasObsVaddr = true;
  }
  if(arguments.take("--au-range", value)) {
    auto text = std::string(value);
    auto colon = text.find(':');
    if(colon == std::string::npos) { fprintf(stderr, "bad --au-range %s\n", text.c_str()); exit(2); }
    opt.auLo = (u32)std::stoul(text.substr(0, colon), nullptr, 16);
    opt.auHi = (u32)std::stoul(text.substr(colon + 1), nullptr, 16);
    if(opt.auHi <= opt.auLo) { fprintf(stderr, "bad --au-range %s\n", text.c_str()); exit(2); }
    opt.hasAuRange = true;
  }
  if(arguments.take("--metrics-only")) {
    opt.metricsOnly = true;
  }
  if(arguments.take("--fast-jit")) {
    opt.fastJit = true;
  }
  if(arguments.size() > 0) {
    std::string extra(arguments[0]);
    fprintf(stderr, "unrecognized argument: %s\n", extra.c_str());
    exit(2);
  }
  if(opt.rom.empty() || opt.out.empty() || ((!opt.frames) == (!opt.playFields))) {
    fprintf(stderr, "usage: n64run --rom ROM --out DIR (--frames N | --play-fields N) [--replay FILE] [--max-fields N] [--profile FILE] [--idle-range LO:HI ...]\n");
    fprintf(stderr, "  --play-fields N runs a PLAY=1 ROM for N VI fields; replay input uses one row per VI field.\n");
    fprintf(stderr, "  --profile FILE writes the PC histogram to FILE and the cache profiles to FILE.dmiss (data-cache misses by faulting PC),\n");
    fprintf(stderr, "  FILE.imiss (instruction-cache misses by line address), FILE.wb (writebacks by last writer PC) and FILE.dmissaddr.\n");
    fprintf(stderr, "  --idle-range LO:HI (hex virtual addresses, repeatable) marks the idle function's range: CPU time is credited as idle only while the CPU\n");
    fprintf(stderr, "  executes a branch to its own address inside it (plus a nop delay slot), i.e. a genuine halt loop.\n");
    exit(2);
  }
  if(!opt.maxFields) opt.maxFields = opt.frames * 60 + 600;

  if(!opt.replay.empty()) {
    std::ifstream in(opt.replay);
    if(!in) { fprintf(stderr, "cannot read replay %s\n", opt.replay.c_str()); exit(2); }
    std::string l;
    while(std::getline(in, l)) {
      if(l.empty() || l[0] == '#') continue;
      runner.replay.push_back(parsePad(l));
    }
  }

  directory::create(opt.out.c_str());
  runner.jsonl.open(opt.out + "/frames.jsonl");
  runner.framebuffers.open(opt.out + "/video.bin", std::ios::binary);
  runner.audio.open(opt.out + "/audio.bin", std::ios::binary);
  runner.obs.open(opt.out + "/obs.bin", std::ios::binary);

  mia::setHomeLocation([&opt]() -> string { return {opt.out.c_str(), "/home/"}; });
  mia::setSaveLocation([&opt]() -> string { return {opt.out.c_str(), "/saves/"}; });
  mia::construct();

  ares::platform = &runner;
  runner.systemPak = mia::System::create("Nintendo 64");
  if(runner.systemPak->load() != successful) { fprintf(stderr, "system load failed\n"); exit(3); }
  runner.gamePak = mia::Medium::create("Nintendo 64");
  if(runner.gamePak->load(opt.rom.c_str()) != successful) { fprintf(stderr, "rom load failed\n"); exit(3); }

  N64::rdp.profile.metricsOnly = opt.metricsOnly;
  N64::option("Enable GPU acceleration", true);
  N64::option("Quality", "SD");
  N64::option("Supersampling", false);
  N64::option("Homebrew Mode", true);
  N64::option("Deterministic Entropy", true);
  N64::option("Recompiler", opt.fastJit);
  N64::option("Expansion Pak", false);

  if(!N64::load(runner.root, "[Nintendo] Nintendo 64 (NTSC)")) { fprintf(stderr, "core load failed\n"); exit(3); }
  if(auto port = runner.root->find<ares::Node::Port>("Cartridge Slot")) { port->allocate(); port->connect(); }
  if(auto port = runner.root->find<ares::Node::Port>("Controller Port 1")) { port->allocate("Gamepad"); port->connect(); }
  runner.root->power();
  if(opt.hasAuRange) {
    N64::rsp.profile.auLo = opt.auLo & 0x1fff'ffffu;
    N64::rsp.profile.auHi = opt.auHi & 0x1fff'ffffu;
  }

  // Arm the footprint reset at the ROM's boot address (header bytes 8..11),
  // so RDRAM cleared by the boot loader is not counted against the game.
  {
    std::ifstream rom(opt.rom, std::ios::binary);
    u8 header[12] = {};
    rom.read((char*)header, sizeof(header));
    N64::rdram.footprint.resetPC = (u32)header[8] << 24 | (u32)header[9] << 16 | (u32)header[10] << 8 | (u32)header[11];
    N64::rdram.footprint.armed = true;
  }

  auto start = std::chrono::steady_clock::now();
  u64 fields = 0;
  u64 bootHangFields = std::min<u64>(opt.maxFields, 450);
  std::string status = "completed";
  while(opt.playFields ? fields < opt.playFields : runner.frame < opt.frames) {
    if(opt.playFields && !runner.lateMarked && fields >= opt.playFields / 2) {
      runner.lateMarked = true;
      runner.lateStartTriangles = N64::rdp.profile.triangles;
    }
    runner.playField = fields;
    runner.root->run();
    fields++;
    if(runner.failed) { status = "protocol_error"; break; }
    if(opt.playFields && fields >= 120 && N64::rdram.footprint.armed) {
      N64::rdram.footprint.armed = false;
      status = "protocol_error";
      runner.fail("boot entry resetPC was bypassed (footprint remained armed in PLAY=1)");
      break;
    }
    if(!opt.playFields && runner.frame == 0 && fields >= bootHangFields) {
      status = "timeout";
      runner.fail("boot hang: 0 frames in " + std::to_string(fields) + " VI fields");
      break;
    }
    if(!opt.playFields && fields >= opt.maxFields) { status = "timeout"; runner.fail("no progress: " + std::to_string(runner.frame) + " frames in " + std::to_string(fields) + " VI fields"); break; }
  }
  if(opt.playFields && status == "completed" && !runner.videoChanges) {
    status = "play_no_video_progress";
    runner.fail("no changing VI output");
  }
  double seconds = std::chrono::duration<double>(std::chrono::steady_clock::now() - start).count();
  runner.jsonl.close(); runner.framebuffers.close(); runner.audio.close(); runner.obs.close();
  runner.writeResult(status, fields, seconds);
  if(!opt.profile.empty()) {
    u64 sampledFrames = runner.frame > 0 ? (runner.frame - 1) : 0;
    std::ofstream p(opt.profile);
    p << "# pc samples (1 sample = " << N64::cpu.sampler.interval / 2 << " COUNT ticks; sampled_frames=" << sampledFrames << ", frame 0 excluded)\n";
    for(auto& [pc, n] : N64::cpu.sampler.histogram) p << std::hex << pc << std::dec << " " << n << "\n";
    std::ofstream m(opt.profile + ".dmiss");
    m << "# data-cache misses by faulting PC (sampled_frames=" << sampledFrames << ", frame 0 excluded)\n";
    for(auto& [pc, n] : N64::cpu.sampler.dmissPC) m << std::hex << pc << std::dec << " " << n << "\n";
    std::ofstream da(opt.profile + ".dmissaddr");
    da << "# data-cache misses: line address, faulting PC, count (sampled_frames=" << sampledFrames << ", frame 0 excluded)\n";
    for(auto& [k, n] : N64::cpu.sampler.dmissAddr) da << std::hex << (u32)(k >> 32) << " " << (u32)k << std::dec << " " << n << "\n";
    std::ofstream wb(opt.profile + ".wb");
    wb << "# data-cache writebacks: physical line, last writer PC, count (sampled_frames=" << sampledFrames << ", frame 0 excluded)\n";
    for(auto& [k, n] : N64::cpu.sampler.wbAddr) wb << std::hex << (u32)(k >> 32) << " " << (u32)k << std::dec << " " << n << "\n";
    std::ofstream im(opt.profile + ".imiss");
    im << "# instruction-cache misses by line address (sampled_frames=" << sampledFrames << ", frame 0 excluded)\n";
    for(auto& [pc, n] : N64::cpu.sampler.imissPC) im << std::hex << pc << std::dec << " " << n << "\n";
  }
  runner.root->unload();
  exit(status == "completed" ? 0 : 1);
}
