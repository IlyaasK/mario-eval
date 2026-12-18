// Fast multi-threaded video gate verifier for Mario Eval.
// Bit-for-bit equivalent to compare_video() in grader/grade.py, using parallel
// zlib decompression, fast frame deduplication, L1-resident decoded RGB planes,
// and exact center-pixel skip before 3x3 neighborhood checks.

#include <algorithm>
#include <atomic>
#include <cctype>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <dirent.h>
#include <fcntl.h>
#include <fstream>
#include <mutex>
#include <string>
#include <sys/stat.h>
#include <thread>
#include <unistd.h>
#include <vector>
#include <zlib.h>

namespace {

struct RGB {
    uint8_t r, g, b, pad;
};

static inline uint64_t hash_frame(const uint8_t* data, size_t len) {
    // Fast 64-bit word hash (used only with memcmp confirmation, so collisions are impossible).
    uint64_t h = 14695981039346656037ULL;
    size_t i = 0;
    for (; i + 8 <= len; i += 8) {
        uint64_t v;
        std::memcpy(&v, data + i, 8);
        h ^= v;
        h *= 1099511628211ULL;
    }
    for (; i < len; ++i) {
        h ^= data[i];
        h *= 1099511628211ULL;
    }
    return h;
}

static bool read_file_exact(const char* path, std::vector<uint8_t>& out, size_t expected) {
    std::ifstream f(path, std::ios::binary);
    if (!f) return false;
    out.resize(expected);
    f.read(reinterpret_cast<char*>(out.data()), static_cast<std::streamsize>(expected));
    return static_cast<size_t>(f.gcount()) == expected;
}

static bool decompress_zlib_exact(const char* path, std::vector<uint8_t>& out, size_t expected) {
    std::ifstream f(path, std::ios::binary | std::ios::ate);
    if (!f) return false;
    std::streamsize sz = f.tellg();
    if (sz < 0) return false;
    f.seekg(0, std::ios::beg);
    std::vector<uint8_t> comp(static_cast<size_t>(sz));
    if (sz > 0 && !f.read(reinterpret_cast<char*>(comp.data()), sz)) return false;

    out.resize(expected);
    uLongf dest_len = static_cast<uLongf>(expected);
    int rc = uncompress(out.data(), &dest_len, comp.data(), static_cast<uLong>(comp.size()));
    return rc == Z_OK && static_cast<size_t>(dest_len) == expected;
}

static inline void decode_pixels(const uint8_t* src, RGB* dst, int n, int bpp) {
    if (bpp == 32) {
        for (int i = 0; i < n; ++i) {
            const uint8_t* p = src + static_cast<size_t>(i) * 4;
            dst[i] = {static_cast<uint8_t>(p[0] >> 3),
                      static_cast<uint8_t>(p[1] >> 3),
                      static_cast<uint8_t>(p[2] >> 3), 0};
        }
    } else {
        for (int i = 0; i < n; ++i) {
            uint16_t v = (static_cast<uint16_t>(src[2 * i]) << 8) | src[2 * i + 1];
            dst[i] = {static_cast<uint8_t>((v >> 11) & 31),
                      static_cast<uint8_t>((v >> 6) & 31),
                      static_cast<uint8_t>((v >> 1) & 31), 0};
        }
    }
}

static inline bool within_tol(RGB a, RGB b, int tol) {
    int dr = static_cast<int>(a.r) - static_cast<int>(b.r);
    int dg = static_cast<int>(a.g) - static_cast<int>(b.g);
    int db = static_cast<int>(a.b) - static_cast<int>(b.b);
    return (dr >= -tol && dr <= tol) &&
           (dg >= -tol && dg <= tol) &&
           (db >= -tol && db <= tol);
}

static double mismatch_frac(
    const RGB* c_rgb,
    const uint8_t* ref_raw,
    RGB* r_rgb,
    std::vector<int>& diff_idx,
    int w,
    int h,
    int bpp,
    int tol
) {
    const int n = w * h;
    diff_idx.clear();

    // Pass 1: decode ref frame and record ONLY pixels whose center diff > tol.
    // Any pixel with |c(p) - r(p)| <= tol automatically satisfies both
    // unmatched(c, r) == false and unmatched(r, c) == false at p.
    if (bpp == 32) {
        for (int i = 0; i < n; ++i) {
            const uint8_t* p = ref_raw + static_cast<size_t>(i) * 4;
            RGB rv = {static_cast<uint8_t>(p[0] >> 3),
                      static_cast<uint8_t>(p[1] >> 3),
                      static_cast<uint8_t>(p[2] >> 3), 0};
            r_rgb[i] = rv;
            if (!within_tol(c_rgb[i], rv, tol)) {
                diff_idx.push_back(i);
            }
        }
    } else {
        for (int i = 0; i < n; ++i) {
            uint16_t v = (static_cast<uint16_t>(ref_raw[2 * i]) << 8) | ref_raw[2 * i + 1];
            RGB rv = {static_cast<uint8_t>((v >> 11) & 31),
                      static_cast<uint8_t>((v >> 6) & 31),
                      static_cast<uint8_t>((v >> 1) & 31), 0};
            r_rgb[i] = rv;
            if (!within_tol(c_rgb[i], rv, tol)) {
                diff_idx.push_back(i);
            }
        }
    }

    if (diff_idx.empty()) return 0.0;

    int bad = 0;
    for (int idx : diff_idx) {
        const int y = idx / w;
        const int x = idx - y * w;
        const int y0 = (y > 0) ? y - 1 : 0;
        const int y1 = (y + 1 < h) ? y + 1 : h - 1;
        const int x0 = (x > 0) ? x - 1 : 0;
        const int x1 = (x + 1 < w) ? x + 1 : w - 1;

        const RGB cp = c_rgb[idx];
        bool ok_ab = false;
        for (int ny = y0; ny <= y1 && !ok_ab; ++ny) {
            const RGB* row = r_rgb + ny * w;
            for (int nx = x0; nx <= x1; ++nx) {
                if (within_tol(cp, row[nx], tol)) {
                    ok_ab = true;
                    break;
                }
            }
        }
        if (!ok_ab) {
            ++bad;
            continue;
        }

        const RGB rp = r_rgb[idx];
        bool ok_ba = false;
        for (int ny = y0; ny <= y1 && !ok_ba; ++ny) {
            const RGB* row = c_rgb + ny * w;
            for (int nx = x0; nx <= x1; ++nx) {
                if (within_tol(rp, row[nx], tol)) {
                    ok_ba = true;
                    break;
                }
            }
        }
        if (!ok_ba) {
            ++bad;
        }
    }

    return static_cast<double>(bad) / static_cast<double>(n);
}

// GBA Eval-compatible single-scale block-SSIM on 5-bit quantized BT.601 luma.
// Expands 5-bit channels to 8-bit ((c << 3) | (c >> 2)), computes Wang et al.
// SSIM on non-overlapping 16x16 blocks (w >= 320) or 10x10 blocks (w < 320),
// applies the 0.15 block defect floor, and enforces a >=99.9% blank-frame gate.
static inline void decode_luma_and_uniform(
    const uint8_t* raw,
    float* luma,
    int w,
    int h,
    int bpp,
    bool& is_uniform
) {
    const int n = w * h;
    // Boyer-Moore majority vote on 15-bit RGB key to detect >=99.9% single-color frames in O(n).
    uint16_t maj_key = 0;
    int votes = 0;
    if (bpp == 32) {
        for (int i = 0; i < n; ++i) {
            const uint8_t* p = raw + static_cast<size_t>(i) * 4;
            uint8_t r5 = static_cast<uint8_t>(p[0] >> 3);
            uint8_t g5 = static_cast<uint8_t>(p[1] >> 3);
            uint8_t b5 = static_cast<uint8_t>(p[2] >> 3);
            uint16_t key = static_cast<uint16_t>((r5 << 10) | (g5 << 5) | b5);
            if (votes == 0) { maj_key = key; votes = 1; }
            else if (key == maj_key) { ++votes; }
            else { --votes; }
            float r8 = static_cast<float>((r5 << 3) | (r5 >> 2));
            float g8 = static_cast<float>((g5 << 3) | (g5 >> 2));
            float b8 = static_cast<float>((b5 << 3) | (b5 >> 2));
            luma[i] = 0.299f * r8 + 0.587f * g8 + 0.114f * b8;
        }
        int maj_cnt = 0;
        for (int i = 0; i < n; ++i) {
            const uint8_t* p = raw + static_cast<size_t>(i) * 4;
            uint16_t key = static_cast<uint16_t>(((p[0] >> 3) << 10) | ((p[1] >> 3) << 5) | (p[2] >> 3));
            if (key == maj_key) ++maj_cnt;
        }
        is_uniform = (static_cast<double>(maj_cnt) / static_cast<double>(n)) >= 0.999;
    } else {
        for (int i = 0; i < n; ++i) {
            uint16_t v = (static_cast<uint16_t>(raw[2 * i]) << 8) | raw[2 * i + 1];
            uint16_t key = static_cast<uint16_t>(v >> 1);
            if (votes == 0) { maj_key = key; votes = 1; }
            else if (key == maj_key) { ++votes; }
            else { --votes; }
            uint8_t r5 = static_cast<uint8_t>((v >> 11) & 31);
            uint8_t g5 = static_cast<uint8_t>((v >> 6) & 31);
            uint8_t b5 = static_cast<uint8_t>((v >> 1) & 31);
            float r8 = static_cast<float>((r5 << 3) | (r5 >> 2));
            float g8 = static_cast<float>((g5 << 3) | (g5 >> 2));
            float b8 = static_cast<float>((b5 << 3) | (b5 >> 2));
            luma[i] = 0.299f * r8 + 0.587f * g8 + 0.114f * b8;
        }
        int maj_cnt = 0;
        for (int i = 0; i < n; ++i) {
            uint16_t v = (static_cast<uint16_t>(raw[2 * i]) << 8) | raw[2 * i + 1];
            if (static_cast<uint16_t>(v >> 1) == maj_key) ++maj_cnt;
        }
        is_uniform = (static_cast<double>(maj_cnt) / static_cast<double>(n)) >= 0.999;
    }
}

static inline void decode_chroma(
    const uint8_t* raw,
    float* cb,
    float* cr,
    int w,
    int h,
    int bpp
) {
    const int n = w * h;
    if (bpp == 32) {
        for (int i = 0; i < n; ++i) {
            const uint8_t* p = raw + static_cast<size_t>(i) * 4;
            uint8_t r5 = static_cast<uint8_t>(p[0] >> 3);
            uint8_t g5 = static_cast<uint8_t>(p[1] >> 3);
            uint8_t b5 = static_cast<uint8_t>(p[2] >> 3);
            float r8 = static_cast<float>((r5 << 3) | (r5 >> 2));
            float g8 = static_cast<float>((g5 << 3) | (g5 >> 2));
            float b8 = static_cast<float>((b5 << 3) | (b5 >> 2));
            cb[i] = 128.0f - 0.168736f * r8 - 0.331264f * g8 + 0.500000f * b8;
            cr[i] = 128.0f + 0.500000f * r8 - 0.418688f * g8 - 0.081312f * b8;
        }
    } else {
        for (int i = 0; i < n; ++i) {
            uint16_t v = (static_cast<uint16_t>(raw[2 * i]) << 8) | raw[2 * i + 1];
            uint8_t r5 = static_cast<uint8_t>((v >> 11) & 31);
            uint8_t g5 = static_cast<uint8_t>((v >> 6) & 31);
            uint8_t b5 = static_cast<uint8_t>((v >> 1) & 31);
            float r8 = static_cast<float>((r5 << 3) | (r5 >> 2));
            float g8 = static_cast<float>((g5 << 3) | (g5 >> 2));
            float b8 = static_cast<float>((b5 << 3) | (b5 >> 2));
            cb[i] = 128.0f - 0.168736f * r8 - 0.331264f * g8 + 0.500000f * b8;
            cr[i] = 128.0f + 0.500000f * r8 - 0.418688f * g8 - 0.081312f * b8;
        }
    }
}

static double block_ssim_defect(
    const float* ly_a,
    const float* ly_b,
    int w,
    int h
) {
    constexpr double C1 = 6.5025;   // (0.01 * 255)^2
    constexpr double C2 = 58.5225;  // (0.03 * 255)^2
    constexpr double FLOOR = 0.02;
    const int bs = (w >= 320) ? 16 : 10;

    double defect_sum = 0.0;
    int blocks = 0;
    for (int y0 = 0; y0 < h; y0 += bs) {
        const int y1 = std::min(h, y0 + bs);
        for (int x0 = 0; x0 < w; x0 += bs) {
            const int x1 = std::min(w, x0 + bs);
            const int cnt = (y1 - y0) * (x1 - x0);
            double sx = 0.0, sy = 0.0, sxx = 0.0, syy = 0.0, sxy = 0.0;
            for (int y = y0; y < y1; ++y) {
                const float* ra = ly_a + static_cast<size_t>(y) * w;
                const float* rb = ly_b + static_cast<size_t>(y) * w;
                for (int x = x0; x < x1; ++x) {
                    const double a = ra[x];
                    const double b = rb[x];
                    sx += a;
                    sy += b;
                    sxx += a * a;
                    syy += b * b;
                    sxy += a * b;
                }
            }
            const double inv_n = 1.0 / static_cast<double>(cnt);
            const double mx = sx * inv_n;
            const double my = sy * inv_n;
            const double vx = std::max(0.0, sxx * inv_n - mx * mx);
            const double vy = std::max(0.0, syy * inv_n - my * my);
            const double cov = sxy * inv_n - mx * my;
            const double num = (2.0 * mx * my + C1) * (2.0 * cov + C2);
            const double den = (mx * mx + my * my + C1) * (vx + vy + C2);
            double ssim = (den > 0.0) ? (num / den) : 1.0;
            if (ssim < 0.0) ssim = 0.0;
            if (ssim > 1.0) ssim = 1.0;
            double d = 1.0 - ssim;
            if (d < FLOOR) d = 0.0;
            defect_sum += d;
            ++blocks;
        }
    }
    return blocks > 0 ? (defect_sum / static_cast<double>(blocks)) : 0.0;
}

static void compute_video_ssim_metrics(
    const std::vector<uint8_t>& cand_buf,
    const std::vector<uint8_t>& ref_buf,
    int frames,
    int w,
    int h,
    int bpp,
    int threads,
    double& out_mean_score,
    double& out_worst_score,
    int& out_worst_frame,
    double& out_tau,
    double& out_worst_defect
) {
    const size_t n_px = static_cast<size_t>(w) * static_cast<size_t>(h);
    const size_t fsize = n_px * static_cast<size_t>(bpp / 8);

    // 1. Decode all reference frames to luma + uniformity in parallel, and compute
    //    cand-vs-ref defect per frame in the same pass.
    std::vector<float> ref_luma(static_cast<size_t>(frames) * n_px);
    std::vector<uint8_t> ref_unif(static_cast<size_t>(frames), 0);
    std::vector<double> cand_defects(static_cast<size_t>(frames), 0.0);

    {
        std::atomic<int> next_f{0};
        const int n_workers = std::min(threads, frames);
        std::vector<std::thread> pool;
        pool.reserve(static_cast<size_t>(n_workers));
        for (int t = 0; t < n_workers; ++t) {
            pool.emplace_back([&]() {
                std::vector<float> c_luma(n_px);
                std::vector<float> r_cb, r_cr, c_cb, c_cr;
                while (true) {
                    int i = next_f.fetch_add(1, std::memory_order_relaxed);
                    if (i >= frames) break;
                    const size_t fi = static_cast<size_t>(i);
                    const uint8_t* rf = ref_buf.data() + fi * fsize;
                    const uint8_t* cf = cand_buf.data() + fi * fsize;
                    float* rl = ref_luma.data() + fi * n_px;
                    bool ru = false;
                    decode_luma_and_uniform(rf, rl, w, h, bpp, ru);
                    ref_unif[fi] = ru ? 1 : 0;
                    if (std::memcmp(cf, rf, fsize) == 0) {
                        cand_defects[fi] = 0.0;
                    } else {
                        bool cu = false;
                        decode_luma_and_uniform(cf, c_luma.data(), w, h, bpp, cu);
                        if (cu && !ru) {
                            cand_defects[fi] = 1.0;
                        } else {
                            double yd = block_ssim_defect(c_luma.data(), rl, w, h);
                            if (r_cb.empty()) {
                                r_cb.resize(n_px); r_cr.resize(n_px);
                                c_cb.resize(n_px); c_cr.resize(n_px);
                            }
                            decode_chroma(rf, r_cb.data(), r_cr.data(), w, h, bpp);
                            decode_chroma(cf, c_cb.data(), c_cr.data(), w, h, bpp);
                            double cd = 0.5 * (
                                block_ssim_defect(c_cb.data(), r_cb.data(), w, h) +
                                block_ssim_defect(c_cr.data(), r_cr.data(), w, h)
                            );
                            cand_defects[fi] = std::max(yd, cd);
                        }
                    }
                }
            });
        }
        for (auto& th : pool) th.join();
    }

    // 2. Motion-adaptive per-replay tau = p90(defect(ref_t, ref_{t+1}) for moving pairs),
    //    clamped to [0.005, 0.10] (default 0.05 if no moving pairs).
    double tau = 0.05;
    if (frames >= 2) {
        std::vector<double> motion(static_cast<size_t>(frames - 1), 0.0);
        std::atomic<int> next_p{0};
        const int n_pairs = frames - 1;
        const int n_workers = std::min(threads, n_pairs);
        std::vector<std::thread> pool;
        pool.reserve(static_cast<size_t>(n_workers));
        for (int t = 0; t < n_workers; ++t) {
            pool.emplace_back([&]() {
                while (true) {
                    int i = next_p.fetch_add(1, std::memory_order_relaxed);
                    if (i >= n_pairs) break;
                    const size_t fi = static_cast<size_t>(i);
                    if (std::memcmp(ref_buf.data() + fi * fsize,
                                    ref_buf.data() + (fi + 1) * fsize, fsize) == 0) {
                        motion[fi] = 0.0;
                    } else {
                        motion[fi] = block_ssim_defect(
                            ref_luma.data() + fi * n_px,
                            ref_luma.data() + (fi + 1) * n_px,
                            w, h
                        );
                    }
                }
            });
        }
        for (auto& th : pool) th.join();

        std::vector<double> moving;
        moving.reserve(static_cast<size_t>(n_pairs));
        for (double d : motion) {
            if (d > 0.0) moving.push_back(d);
        }
        if (!moving.empty()) {
            std::sort(moving.begin(), moving.end());
            double pos = 0.90 * static_cast<double>(moving.size() - 1);
            size_t lo = static_cast<size_t>(std::floor(pos));
            size_t hi = static_cast<size_t>(std::ceil(pos));
            double frac = pos - static_cast<double>(lo);
            double p90 = moving[lo] * (1.0 - frac) + moving[hi] * frac;
            tau = std::clamp(p90, 0.005, 0.10);
        }
    }

    // 3. Hill per-frame score: 1 / (1 + (d / tau)^4).
    double score_sum = 0.0;
    double worst_score = 1.0;
    int worst_frame = -1;
    double worst_defect = 0.0;
    const double inv_tau = 1.0 / std::max(tau, 1e-12);
    for (int i = 0; i < frames; ++i) {
        const double d = cand_defects[static_cast<size_t>(i)];
        const double r = d * inv_tau;
        const double r2 = r * r;
        const double sc = 1.0 / (1.0 + r2 * r2);
        score_sum += sc;
        if (d > worst_defect) {
            worst_defect = d;
        }
        if (sc < worst_score) {
            worst_score = sc;
            worst_frame = i;
        }
    }
    out_mean_score = score_sum / static_cast<double>(frames);
    out_worst_score = worst_score;
    out_worst_frame = worst_frame;
    out_tau = tau;
    out_worst_defect = worst_defect;
}

}  // namespace

extern "C" int compare_video_v4(
    const char* cand_path,
    const char** ref_paths,
    int n_ref_paths,
    int frames,
    int w,
    int h,
    int bpp,
    int tol,
    double limit,
    int max_threads,
    int* out_pass,
    double* out_worst_frac,
    int* out_worst_frame,
    int* out_failed_frames,
    int* out_variant_frames,
    int* out_best_ref,
    double* out_mean_frac,
    double* out_ssim_score,
    double* out_worst_ssim_score,
    int* out_worst_ssim_frame,
    double* out_ssim_tau,
    double* out_worst_ssim_defect,
    uint64_t* out_pass_mask
) {
    if (out_pass_mask) *out_pass_mask = 0;
    if (n_ref_paths <= 0 || frames <= 0 || w <= 0 || h <= 0 || (bpp != 16 && bpp != 32)) {
        return 1;
    }
    const size_t fsize = static_cast<size_t>(w) * static_cast<size_t>(h) * static_cast<size_t>(bpp / 8);
    const size_t total_bytes = static_cast<size_t>(frames) * fsize;
    int threads = std::max(1, max_threads);

    auto write_ssim_perfect = [&]() {
        if (out_mean_frac) *out_mean_frac = 0.0;
        if (out_ssim_score) *out_ssim_score = 1.0;
        if (out_worst_ssim_score) *out_worst_ssim_score = 1.0;
        if (out_worst_ssim_frame) *out_worst_ssim_frame = -1;
        if (out_ssim_tau) *out_ssim_tau = 0.05;
        if (out_worst_ssim_defect) *out_worst_ssim_defect = 0.0;
    };

    // 1. Read cand_path and decompress ref_paths[0] (orig) first.
    //    If all frames match orig byte-for-byte, skip decompressing variants entirely!
    std::vector<uint8_t> cand_buf;
    std::vector<std::vector<uint8_t>> ref_bufs(static_cast<size_t>(n_ref_paths));
    std::atomic<int> io_err{0};

    {
        std::thread t_cand([&]() {
            if (!read_file_exact(cand_path, cand_buf, total_bytes)) {
                io_err.store(2, std::memory_order_relaxed);
            }
        });
        if (!decompress_zlib_exact(ref_paths[0], ref_bufs[0], total_bytes)) {
            io_err.store(3, std::memory_order_relaxed);
        }
        t_cand.join();
    }
    if (io_err.load() != 0) return io_err.load();

    // Fast path 0: entire video matches orig byte-for-byte (only when single ref or
    // pass_mask is not requested, so cross-route variant intersection stays exact).
    if ((out_pass_mask == nullptr || n_ref_paths == 1)
        && std::memcmp(cand_buf.data(), ref_bufs[0].data(), total_bytes) == 0) {
        *out_pass = 1;
        *out_worst_frac = 0.0;
        *out_worst_frame = -1;
        *out_failed_frames = 0;
        *out_variant_frames = 0;
        if (out_best_ref) *out_best_ref = 0;
        if (out_pass_mask) *out_pass_mask = 1ULL;
        write_ssim_perfect();
        return 0;
    }

    // Fast path 0b: check every non-exact frame against orig FIRST; if every frame
    // already has 0.0 mismatch vs orig, no variant can improve on 0.0 and orig (r=0)
    // wins tie-breaking — skip decompressing all variant files!
    std::vector<double> orig_fracs(static_cast<size_t>(frames), 0.0);
    std::vector<uint8_t> orig_exact(static_cast<size_t>(frames), 0);
    std::atomic<int> any_need_variants{0};
    {
        std::atomic<int> next_frame{0};
        const int n_workers = std::min(threads, frames);
        std::vector<std::thread> pool;
        pool.reserve(static_cast<size_t>(n_workers));
        for (int t = 0; t < n_workers; ++t) {
            pool.emplace_back([&]() {
                std::vector<RGB> c_rgb(static_cast<size_t>(w) * static_cast<size_t>(h));
                std::vector<RGB> r_rgb(static_cast<size_t>(w) * static_cast<size_t>(h));
                std::vector<int> diff_idx;
                diff_idx.reserve(4096);
                while (true) {
                    int i = next_frame.fetch_add(1, std::memory_order_relaxed);
                    if (i >= frames) break;
                    const size_t off = static_cast<size_t>(i) * fsize;
                    const uint8_t* cand_f = cand_buf.data() + off;
                    const uint8_t* orig_f = ref_bufs[0].data() + off;
                    if (std::memcmp(cand_f, orig_f, fsize) == 0) {
                        orig_exact[static_cast<size_t>(i)] = 1;
                        continue;
                    }
                    if (n_ref_paths > 1) {
                        any_need_variants.store(1, std::memory_order_relaxed);
                    }
                    decode_pixels(cand_f, c_rgb.data(), w * h, bpp);
                    double of = mismatch_frac(c_rgb.data(), orig_f, r_rgb.data(), diff_idx, w, h, bpp, tol);
                    orig_fracs[static_cast<size_t>(i)] = of;
                    if (of > 0.0) {
                        any_need_variants.store(1, std::memory_order_relaxed);
                    }
                }
            });
        }
        for (auto& th : pool) th.join();
    }
    if (any_need_variants.load() == 0 && (out_pass_mask == nullptr || n_ref_paths == 1)) {
        *out_pass = 1;
        *out_worst_frac = 0.0;
        *out_worst_frame = -1;
        *out_failed_frames = 0;
        *out_variant_frames = 0;
        if (out_best_ref) *out_best_ref = 0;
        if (out_mean_frac) *out_mean_frac = 0.0;
        if (out_pass_mask) *out_pass_mask = 1ULL;
        if (out_ssim_score || out_worst_ssim_score || out_worst_ssim_frame || out_ssim_tau || out_worst_ssim_defect) {
            double ms = 1.0, ws = 1.0, tau = 0.05, wd = 0.0;
            int wf = -1;
            compute_video_ssim_metrics(cand_buf, ref_bufs[0], frames, w, h, bpp, threads, ms, ws, wf, tau, wd);
            if (out_ssim_score) *out_ssim_score = ms;
            if (out_worst_ssim_score) *out_worst_ssim_score = ws;
            if (out_worst_ssim_frame) *out_worst_ssim_frame = wf;
            if (out_ssim_tau) *out_ssim_tau = tau;
            if (out_worst_ssim_defect) *out_worst_ssim_defect = wd;
        }
        return 0;
    }

    // Decompress remaining variant reference files in parallel.
    if (n_ref_paths > 1) {
        std::atomic<int> next_ref{1};
        const int n_workers = std::min(threads, n_ref_paths - 1);
        std::vector<std::thread> pool;
        pool.reserve(static_cast<size_t>(n_workers));
        for (int t = 0; t < n_workers; ++t) {
            pool.emplace_back([&]() {
                while (true) {
                    int r = next_ref.fetch_add(1, std::memory_order_relaxed);
                    if (r >= n_ref_paths) break;
                    if (!decompress_zlib_exact(ref_paths[r], ref_bufs[static_cast<size_t>(r)], total_bytes)) {
                        io_err.store(3, std::memory_order_relaxed);
                    }
                }
            });
        }
        for (auto& th : pool) th.join();
    }
    if (io_err.load() != 0) return io_err.load();

    // 2. Parallel per-frame evaluation against every distinct variant picture,
    //    populating frac_mat[r * frames + i] so that a single consistent variant r
    //    must hold across all frames of the workload (no per-frame variant mixing).
    const size_t n_refs = static_cast<size_t>(n_ref_paths);
    const size_t n_frames = static_cast<size_t>(frames);
    std::vector<double> frac_mat(n_refs * n_frames, 0.0);
    std::vector<uint8_t> exact_mat(n_refs * n_frames, 0);
    for (size_t i = 0; i < n_frames; ++i) {
        frac_mat[i] = orig_fracs[i];
        exact_mat[i] = orig_exact[i];
    }

    if (n_ref_paths > 1) {
        std::atomic<int> next_frame{0};
        const int n_workers = std::min(threads, frames);
        std::vector<std::thread> pool;
        pool.reserve(static_cast<size_t>(n_workers));
        for (int t = 0; t < n_workers; ++t) {
            pool.emplace_back([&]() {
                std::vector<RGB> c_rgb(static_cast<size_t>(w) * static_cast<size_t>(h));
                std::vector<RGB> r_rgb(static_cast<size_t>(w) * static_cast<size_t>(h));
                std::vector<int> diff_idx;
                diff_idx.reserve(4096);
                std::vector<const uint8_t*> uniq_ptrs;
                std::vector<uint64_t> uniq_hashes;
                std::vector<double> uniq_fracs;
                std::vector<int> ref_to_uniq(n_refs, -1);
                uniq_ptrs.reserve(n_refs);
                uniq_hashes.reserve(n_refs);
                uniq_fracs.reserve(n_refs);

                while (true) {
                    int i = next_frame.fetch_add(1, std::memory_order_relaxed);
                    if (i >= frames) break;

                    const size_t fi = static_cast<size_t>(i);
                    const size_t off = fi * fsize;
                    const uint8_t* cand_f = cand_buf.data() + off;
                    const uint8_t* orig_f = ref_bufs[0].data() + off;

                    uniq_ptrs.clear();
                    uniq_hashes.clear();
                    uniq_fracs.clear();
                    uniq_ptrs.push_back(orig_f);
                    uniq_hashes.push_back(hash_frame(orig_f, fsize));
                    uniq_fracs.push_back(orig_fracs[fi]);
                    ref_to_uniq[0] = 0;

                    bool cand_decoded = false;
                    for (int r = 1; r < n_ref_paths; ++r) {
                        const size_t ri = static_cast<size_t>(r);
                        const uint8_t* rf = ref_bufs[ri].data() + off;
                        if (std::memcmp(cand_f, rf, fsize) == 0) {
                            exact_mat[ri * n_frames + fi] = 1;
                            frac_mat[ri * n_frames + fi] = 0.0;
                            ref_to_uniq[ri] = -1;
                            continue;
                        }
                        uint64_t rh = hash_frame(rf, fsize);
                        int found = -1;
                        for (size_t k = 0; k < uniq_ptrs.size(); ++k) {
                            if (uniq_hashes[k] == rh && std::memcmp(uniq_ptrs[k], rf, fsize) == 0) {
                                found = static_cast<int>(k);
                                break;
                            }
                        }
                        if (found >= 0) {
                            ref_to_uniq[ri] = found;
                            frac_mat[ri * n_frames + fi] = uniq_fracs[static_cast<size_t>(found)];
                        } else {
                            if (!cand_decoded) {
                                decode_pixels(cand_f, c_rgb.data(), w * h, bpp);
                                cand_decoded = true;
                            }
                            double vf = mismatch_frac(c_rgb.data(), rf, r_rgb.data(), diff_idx, w, h, bpp, tol);
                            int uidx = static_cast<int>(uniq_ptrs.size());
                            uniq_ptrs.push_back(rf);
                            uniq_hashes.push_back(rh);
                            uniq_fracs.push_back(vf);
                            ref_to_uniq[ri] = uidx;
                            frac_mat[ri * n_frames + fi] = vf;
                        }
                    }
                }
            });
        }
        for (auto& th : pool) th.join();
    }

    // 3. Deterministic sequential reduction: choose one consistent variant r across
    //    all frames minimizing (failed_frames, worst_frac, sum_frac, -exact_frames, r).
    int best_r = 0;
    double best_worst_frac = 2.0;
    double best_sum_frac = 1e18;
    double best_mean_frac = 1.0;
    int best_worst_frame = -1;
    int best_failed = frames + 1;
    int best_exact = -1;
    int best_variant = 0;
    std::vector<int> zero_fail_refs;

    for (int r = 0; r < n_ref_paths; ++r) {
        const size_t row = static_cast<size_t>(r) * n_frames;
        double r_worst_frac = 0.0;
        double r_sum_frac = 0.0;
        int r_worst_frame = -1;
        int r_failed = 0;
        int r_exact = 0;
        int r_variant = 0;
        for (int i = 0; i < frames; ++i) {
            const size_t fi = static_cast<size_t>(i);
            const double f = frac_mat[row + fi];
            r_sum_frac += f;
            if (exact_mat[row + fi]) {
                ++r_exact;
            }
            if (f > limit) {
                ++r_failed;
            }
            if (r > 0 && !exact_mat[fi]) {
                if (exact_mat[row + fi] || (orig_fracs[fi] > limit && f <= limit)) {
                    ++r_variant;
                }
            }
            if (f > r_worst_frac) {
                r_worst_frac = f;
                r_worst_frame = i;
            }
        }
        if (r_failed == 0 && r_worst_frac <= limit) {
            zero_fail_refs.push_back(r);
        }
        bool better = false;
        if (r_failed != best_failed) {
            better = (r_failed < best_failed);
        } else if (r_worst_frac != best_worst_frac) {
            better = (r_worst_frac < best_worst_frac);
        } else if (std::abs(r_sum_frac - best_sum_frac) > 1e-15) {
            better = (r_sum_frac < best_sum_frac);
        } else if (r_exact != best_exact) {
            better = (r_exact > best_exact);
        }
        if (better) {
            best_r = r;
            best_worst_frac = r_worst_frac;
            best_sum_frac = r_sum_frac;
            best_mean_frac = r_sum_frac / static_cast<double>(frames);
            best_worst_frame = r_worst_frame;
            best_failed = r_failed;
            best_exact = r_exact;
            best_variant = r_variant;
        }
    }

    *out_pass = (best_worst_frac <= limit) ? 1 : 0;
    *out_worst_frac = best_worst_frac;
    *out_worst_frame = best_worst_frame;
    *out_failed_frames = best_failed;
    *out_variant_frames = best_variant;
    if (out_best_ref) *out_best_ref = best_r;
    if (out_mean_frac) *out_mean_frac = best_mean_frac;
    if (out_pass_mask) {
        uint64_t mask = 0;
        for (int r : zero_fail_refs) {
            if (r >= 0 && r < 64) mask |= (1ULL << static_cast<unsigned>(r));
        }
        *out_pass_mask = mask;
    }

    if (out_ssim_score || out_worst_ssim_score || out_worst_ssim_frame || out_ssim_tau || out_worst_ssim_defect) {
        if (std::memcmp(cand_buf.data(), ref_bufs[static_cast<size_t>(best_r)].data(), total_bytes) == 0) {
            if (out_ssim_score) *out_ssim_score = 1.0;
            if (out_worst_ssim_score) *out_worst_ssim_score = 1.0;
            if (out_worst_ssim_frame) *out_worst_ssim_frame = -1;
            if (out_ssim_tau) *out_ssim_tau = 0.05;
            if (out_worst_ssim_defect) *out_worst_ssim_defect = 0.0;
        } else {
            double ms = 1.0, ws = 1.0, tau = 0.05, wd = 0.0;
            int wf = -1;
            compute_video_ssim_metrics(
                cand_buf, ref_bufs[static_cast<size_t>(best_r)],
                frames, w, h, bpp, threads, ms, ws, wf, tau, wd
            );
            // If multiple refs passed the pixel gate (0 failed frames) and best_r
            // did not achieve near-exact SSIM, pick the pixel-passing ref with highest SSIM.
            if (zero_fail_refs.size() > 1 && (ms < 0.999 || ws < 0.95)) {
                for (int alt_r : zero_fail_refs) {
                    if (alt_r == best_r) continue;
                    double ams = 1.0, aws = 1.0, atau = 0.05, awd = 0.0;
                    int awf = -1;
                    compute_video_ssim_metrics(
                        cand_buf, ref_bufs[static_cast<size_t>(alt_r)],
                        frames, w, h, bpp, threads, ams, aws, awf, atau, awd
                    );
                    if (ams > ms + 1e-9 || (std::abs(ams - ms) <= 1e-9 && aws > ws + 1e-9)) {
                        best_r = alt_r;
                        ms = ams; ws = aws; wf = awf; tau = atau; wd = awd;
                        const size_t row = static_cast<size_t>(alt_r) * n_frames;
                        double rw = 0.0, rs = 0.0;
                        int rwf = -1, rv = 0;
                        for (int i = 0; i < frames; ++i) {
                            const size_t fi = static_cast<size_t>(i);
                            const double f = frac_mat[row + fi];
                            rs += f;
                            if (alt_r > 0 && !exact_mat[fi] && (exact_mat[row + fi] || (orig_fracs[fi] > limit && f <= limit))) {
                                ++rv;
                            }
                            if (f > rw) { rw = f; rwf = i; }
                        }
                        *out_worst_frac = rw;
                        *out_worst_frame = rwf;
                        *out_variant_frames = rv;
                        if (out_best_ref) *out_best_ref = alt_r;
                        if (out_mean_frac) *out_mean_frac = rs / static_cast<double>(frames);
                    }
                }
            }
            if (out_ssim_score) *out_ssim_score = ms;
            if (out_worst_ssim_score) *out_worst_ssim_score = ws;
            if (out_worst_ssim_frame) *out_worst_ssim_frame = wf;
            if (out_ssim_tau) *out_ssim_tau = tau;
            if (out_worst_ssim_defect) *out_worst_ssim_defect = wd;
        }
    }
    return 0;
}

static double compute_worst_channel_mae(
    const std::vector<uint8_t>& cand_buf,
    const std::vector<uint8_t>& ref_buf,
    int frames,
    int w,
    int h,
    int bpp
) {
    const size_t n_px = static_cast<size_t>(w) * static_cast<size_t>(h);
    const size_t fsize = n_px * static_cast<size_t>(bpp / 8);
    double worst = 0.0;
    for (int f = 0; f < frames; ++f) {
        const uint8_t* cf = cand_buf.data() + static_cast<size_t>(f) * fsize;
        const uint8_t* rf = ref_buf.data() + static_cast<size_t>(f) * fsize;
        if (std::memcmp(cf, rf, fsize) == 0) continue;
        uint64_t sum_abs = 0;
        if (bpp == 32) {
            for (size_t i = 0; i < n_px; ++i) {
                const uint8_t* cp = cf + i * 4;
                const uint8_t* rp = rf + i * 4;
                int cr = ((cp[0] >> 3) << 3) | (cp[0] >> 5);
                int cg = ((cp[1] >> 3) << 3) | (cp[1] >> 5);
                int cb = ((cp[2] >> 3) << 3) | (cp[2] >> 5);
                int rr = ((rp[0] >> 3) << 3) | (rp[0] >> 5);
                int rg = ((rp[1] >> 3) << 3) | (rp[1] >> 5);
                int rb = ((rp[2] >> 3) << 3) | (rp[2] >> 5);
                sum_abs += static_cast<uint64_t>(std::abs(cr - rr) + std::abs(cg - rg) + std::abs(cb - rb));
            }
        } else {
            for (size_t i = 0; i < n_px; ++i) {
                uint16_t cv = (static_cast<uint16_t>(cf[2 * i]) << 8) | cf[2 * i + 1];
                uint16_t rv = (static_cast<uint16_t>(rf[2 * i]) << 8) | rf[2 * i + 1];
                if (cv == rv) continue;
                int cr5 = (cv >> 11) & 31, cg5 = (cv >> 6) & 31, cb5 = (cv >> 1) & 31;
                int rr5 = (rv >> 11) & 31, rg5 = (rv >> 6) & 31, rb5 = (rv >> 1) & 31;
                int cr = (cr5 << 3) | (cr5 >> 2), cg = (cg5 << 3) | (cg5 >> 2), cb = (cb5 << 3) | (cb5 >> 2);
                int rr = (rr5 << 3) | (rr5 >> 2), rg = (rg5 << 3) | (rg5 >> 2), rb = (rb5 << 3) | (rb5 >> 2);
                sum_abs += static_cast<uint64_t>(std::abs(cr - rr) + std::abs(cg - rg) + std::abs(cb - rb));
            }
        }
        const double mae = static_cast<double>(sum_abs) / static_cast<double>(n_px * 3);
        if (mae > worst) worst = mae;
    }
    return worst;
}

extern "C" int compare_video_v5(
    const char* cand_path,
    const char** ref_paths,
    int n_ref_paths,
    int frames,
    int w,
    int h,
    int bpp,
    int tol,
    double limit,
    int max_threads,
    int* out_pass,
    double* out_worst_frac,
    int* out_worst_frame,
    int* out_failed_frames,
    int* out_variant_frames,
    int* out_best_ref,
    double* out_mean_frac,
    double* out_ssim_score,
    double* out_worst_ssim_score,
    int* out_worst_ssim_frame,
    double* out_ssim_tau,
    double* out_worst_ssim_defect,
    uint64_t* out_pass_mask,
    double* out_worst_channel_mae
) {
    int best_r = 0;
    int rc = compare_video_v4(
        cand_path, ref_paths, n_ref_paths, frames, w, h, bpp, tol, limit, max_threads,
        out_pass, out_worst_frac, out_worst_frame, out_failed_frames, out_variant_frames,
        &best_r, out_mean_frac, out_ssim_score, out_worst_ssim_score,
        out_worst_ssim_frame, out_ssim_tau, out_worst_ssim_defect, out_pass_mask
    );
    if (out_best_ref) *out_best_ref = best_r;
    if (rc != 0 || !out_worst_channel_mae) return rc;
    const size_t total_bytes = static_cast<size_t>(frames) * static_cast<size_t>(w) * static_cast<size_t>(h) * static_cast<size_t>(bpp / 8);
    std::vector<uint8_t> cand_buf, ref_buf;
    if (!read_file_exact(cand_path, cand_buf, total_bytes)) return 4;
    if (best_r < 0 || best_r >= n_ref_paths) best_r = 0;
    if (!decompress_zlib_exact(ref_paths[best_r], ref_buf, total_bytes)) return 5;
    *out_worst_channel_mae = compute_worst_channel_mae(cand_buf, ref_buf, frames, w, h, bpp);
    return 0;
}

extern "C" int compare_video_v3(
    const char* cand_path,
    const char** ref_paths,
    int n_ref_paths,
    int frames,
    int w,
    int h,
    int bpp,
    int tol,
    double limit,
    int max_threads,
    int* out_pass,
    double* out_worst_frac,
    int* out_worst_frame,
    int* out_failed_frames,
    int* out_variant_frames,
    int* out_best_ref,
    double* out_mean_frac,
    double* out_ssim_score,
    double* out_worst_ssim_score,
    int* out_worst_ssim_frame,
    double* out_ssim_tau,
    double* out_worst_ssim_defect
) {
    return compare_video_v4(
        cand_path, ref_paths, n_ref_paths, frames, w, h, bpp, tol, limit, max_threads,
        out_pass, out_worst_frac, out_worst_frame, out_failed_frames, out_variant_frames,
        out_best_ref, out_mean_frac, out_ssim_score, out_worst_ssim_score,
        out_worst_ssim_frame, out_ssim_tau, out_worst_ssim_defect, nullptr
    );
}

extern "C" int compare_video_consistent(
    const char* cand_path,
    const char** ref_paths,
    int n_ref_paths,
    int frames,
    int w,
    int h,
    int bpp,
    int tol,
    double limit,
    int max_threads,
    int* out_pass,
    double* out_worst_frac,
    int* out_worst_frame,
    int* out_failed_frames,
    int* out_variant_frames,
    int* out_best_ref
) {
    return compare_video_v3(
        cand_path, ref_paths, n_ref_paths, frames, w, h, bpp, tol, limit, max_threads,
        out_pass, out_worst_frac, out_worst_frame, out_failed_frames, out_variant_frames,
        out_best_ref, nullptr, nullptr, nullptr, nullptr, nullptr, nullptr
    );
}

extern "C" int compare_video_fast(
    const char* cand_path,
    const char** ref_paths,
    int n_ref_paths,
    int frames,
    int w,
    int h,
    int bpp,
    int tol,
    double limit,
    int max_threads,
    int* out_pass,
    double* out_worst_frac,
    int* out_worst_frame,
    int* out_failed_frames,
    int* out_variant_frames
) {
    return compare_video_consistent(
        cand_path, ref_paths, n_ref_paths, frames, w, h, bpp, tol, limit, max_threads,
        out_pass, out_worst_frac, out_worst_frame, out_failed_frames, out_variant_frames,
        nullptr
    );
}

namespace {

static inline uint32_t be32(const uint8_t* p) {
    return (static_cast<uint32_t>(p[0]) << 24) |
           (static_cast<uint32_t>(p[1]) << 16) |
           (static_cast<uint32_t>(p[2]) << 8)  |
           static_cast<uint32_t>(p[3]);
}

static inline uint16_t be16(const uint8_t* p) {
    return static_cast<uint16_t>((static_cast<uint16_t>(p[0]) << 8) | p[1]);
}

static inline float be_f32(const uint8_t* p) {
    uint32_t u = be32(p);
    float f;
    std::memcpy(&f, &u, sizeof(float));
    return f;
}

static bool kuhn_augment(
    int u,
    const std::vector<std::vector<int>>& adj,
    int* match_b,
    uint8_t* seen
) {
    for (int v : adj[static_cast<size_t>(u)]) {
        if (seen[v]) continue;
        seen[v] = 1;
        if (match_b[v] < 0 || kuhn_augment(match_b[v], adj, match_b, seen)) {
            match_b[v] = u;
            return true;
        }
    }
    return false;
}

}  // namespace

// Fast C++ implementation of SM64 player-equivalence compare_obs() over 4224-byte
// big-endian mev_obs_t records (1056 32-bit words per frame, 256 actor slots).
// When out_pass == 0, out_first_fail_frame identifies the exact first failing frame
// so Python only decodes that single frame to format human-readable failure details.
extern "C" int compare_obs_sm64_fast_v3(
    const uint8_t* ref_buf,
    const uint8_t* cand_buf,
    int frames,
    double tol_mario_pos,
    double tol_mario_vel,
    double tol_floor_height,
    double tol_ceil_height,
    double tol_cam_pos,
    double tol_cam_focus,
    int angle_tolerance,
    double actor_tol,
    double actor_radius,
    int check_rng,
    int* out_pass,
    int* out_failed_frames,
    int* out_first_fail_frame,
    double* out_gameplay_score,
    double* out_max_pos_drift
) {
    if (!ref_buf || !cand_buf || frames <= 0) return 1;
    constexpr size_t FRAME_BYTES = 4224;
    constexpr int MAX_ACTORS = 256;

    double worst_drift = 0.0;
    double score_sum = 0.0;
    int failed_frames = 0;
    int first_fail_frame = -1;

    std::vector<int> near_idx;
    near_idx.reserve(MAX_ACTORS);
    std::vector<std::vector<int>> adj(MAX_ACTORS);
    int match_b[MAX_ACTORS];
    uint8_t seen[MAX_ACTORS];

    auto check_vec_tol = [](const uint8_t* rp, const uint8_t* cp, int count, double tol,
                            double& max_excess, bool& failed, double* raw_max_out) {
        double ftol = std::max(tol, 1e-9);
        double best = 0.0;
        for (int k = 0; k < count; ++k) {
            double rf = static_cast<double>(be_f32(rp + k * 4));
            double cf = static_cast<double>(be_f32(cp + k * 4));
            if (!std::isfinite(rf) || !std::isfinite(cf)) {
                failed = true;
                max_excess = INFINITY;
                return;
            }
            double d = std::abs(rf - cf);
            if (d > best) best = d;
        }
        if (raw_max_out && best > *raw_max_out) *raw_max_out = best;
        if (best > ftol) {
            failed = true;
            double r = best / ftol;
            if (r > max_excess) max_excess = r;
        }
    };

    for (int i = 0; i < frames; ++i) {
        const uint8_t* rf = ref_buf + static_cast<size_t>(i) * FRAME_BYTES;
        const uint8_t* cf = cand_buf + static_cast<size_t>(i) * FRAME_BYTES;
        if (std::memcmp(rf, cf, FRAME_BYTES) == 0) {
            score_sum += 1.0;
            continue;
        }

        bool frame_exact_ok = true;
        bool frame_failed = false;

        // Exact fields: frame (w0), level_area (w1), optional rng (w2),
        // mario_action (w4), mario_flags (w6), mario_stats[4] (w20..23), actor_count (w31).
        if (be32(rf + 0 * 4) != be32(cf + 0 * 4) ||
            be32(rf + 1 * 4) != be32(cf + 1 * 4) ||
            (check_rng && be32(rf + 2 * 4) != be32(cf + 2 * 4)) ||
            be32(rf + 4 * 4) != be32(cf + 4 * 4) ||
            be32(rf + 6 * 4) != be32(cf + 6 * 4) ||
            std::memcmp(rf + 20 * 4, cf + 20 * 4, 16) != 0 ||
            be32(rf + 31 * 4) != be32(cf + 31 * 4)) {
            frame_exact_ok = false;
            frame_failed = true;
        }

        double max_excess_ratio = 0.0;
        // Float tolerances: mario_pos (w8..10), mario_vel (w11..13),
        // mario_floor_height (w15), mario_ceil_height (w16),
        // cam_pos (w24..26), cam_focus (w27..29).
        check_vec_tol(rf + 8 * 4,  cf + 8 * 4,  3, tol_mario_pos,    max_excess_ratio, frame_failed, &worst_drift);
        check_vec_tol(rf + 11 * 4, cf + 11 * 4, 3, tol_mario_vel,    max_excess_ratio, frame_failed, nullptr);
        check_vec_tol(rf + 15 * 4, cf + 15 * 4, 1, tol_floor_height, max_excess_ratio, frame_failed, nullptr);
        check_vec_tol(rf + 16 * 4, cf + 16 * 4, 1, tol_ceil_height,  max_excess_ratio, frame_failed, nullptr);
        check_vec_tol(rf + 24 * 4, cf + 24 * 4, 3, tol_cam_pos,      max_excess_ratio, frame_failed, nullptr);
        check_vec_tol(rf + 27 * 4, cf + 27 * 4, 3, tol_cam_focus,    max_excess_ratio, frame_failed, nullptr);
        // mario_angles[3] (w17..19): signed 16-bit angles wrapped mod 65536
        const int32_t ang_tol = angle_tolerance > 0 ? static_cast<int32_t>(angle_tolerance) : 0;
        const double ang_denom = ang_tol > 0 ? static_cast<double>(ang_tol) : 1.0;
        for (int k = 0; k < 3; ++k) {
            uint32_t ra = be32(rf + (17 + k) * 4);
            uint32_t ca = be32(cf + (17 + k) * 4);
            int32_t diff = static_cast<int16_t>(static_cast<uint16_t>(ra - ca));
            int32_t ad = diff < 0 ? -diff : diff;
            if (ad > ang_tol) {
                frame_failed = true;
                double r = static_cast<double>(ad) / ang_denom;
                if (r > max_excess_ratio) max_excess_ratio = r;
            }
        }

        bool actor_miss = false;
        if (actor_tol >= 0.0) {
            uint32_t r_cnt = be32(rf + 31 * 4);
            uint32_t c_cnt = be32(cf + 31 * 4);
            if (r_cnt == c_cnt && r_cnt > 0 && r_cnt <= static_cast<uint32_t>(MAX_ACTORS)) {
                const int cnt = static_cast<int>(r_cnt);
                const uint8_t* r_apos = rf + 32 * 4;
                const uint8_t* c_apos = cf + 32 * 4;
                const uint8_t* r_ast  = rf + 800 * 4;
                const uint8_t* c_ast  = cf + 800 * 4;

                bool in_order_ok = (std::memcmp(r_ast, c_ast, static_cast<size_t>(cnt) * 4) == 0);
                if (in_order_ok) {
                    for (int k = 0; k < cnt * 3; ++k) {
                        double rv = static_cast<double>(be_f32(r_apos + k * 4));
                        double cv = static_cast<double>(be_f32(c_apos + k * 4));
                        if (!std::isfinite(rv) || !std::isfinite(cv) || std::abs(rv - cv) > actor_tol) {
                            in_order_ok = false;
                            break;
                        }
                    }
                }
                if (!in_order_ok) {
                    const double mx = static_cast<double>(be_f32(rf + 8 * 4));
                    const double my = static_cast<double>(be_f32(rf + 9 * 4));
                    const double mz = static_cast<double>(be_f32(rf + 10 * 4));
                    const double rad2 = actor_radius * actor_radius;
                    near_idx.clear();
                    for (int a = 0; a < cnt; ++a) {
                        const double rx = static_cast<double>(be_f32(r_apos + (a * 3 + 0) * 4));
                        const double ry = static_cast<double>(be_f32(r_apos + (a * 3 + 1) * 4));
                        const double rz = static_cast<double>(be_f32(r_apos + (a * 3 + 2) * 4));
                        const double dx = rx - mx, dy = ry - my, dz = rz - mz;
                        if (dx * dx + dy * dy + dz * dz <= rad2) {
                            near_idx.push_back(a);
                        }
                    }
                    if (!near_idx.empty()) {
                        for (int a : near_idx) {
                            adj[static_cast<size_t>(a)].clear();
                            const uint32_t rs = be32(r_ast + a * 4);
                            const double rx = static_cast<double>(be_f32(r_apos + (a * 3 + 0) * 4));
                            const double ry = static_cast<double>(be_f32(r_apos + (a * 3 + 1) * 4));
                            const double rz = static_cast<double>(be_f32(r_apos + (a * 3 + 2) * 4));
                            for (int b = 0; b < cnt; ++b) {
                                if (be32(c_ast + b * 4) != rs) continue;
                                const double cx = static_cast<double>(be_f32(c_apos + (b * 3 + 0) * 4));
                                const double cy = static_cast<double>(be_f32(c_apos + (b * 3 + 1) * 4));
                                const double cz = static_cast<double>(be_f32(c_apos + (b * 3 + 2) * 4));
                                if (std::isfinite(cx) && std::isfinite(cy) && std::isfinite(cz) &&
                                    std::abs(rx - cx) <= actor_tol &&
                                    std::abs(ry - cy) <= actor_tol &&
                                    std::abs(rz - cz) <= actor_tol) {
                                    adj[static_cast<size_t>(a)].push_back(b);
                                }
                            }
                        }
                        std::fill(match_b, match_b + cnt, -1);
                        for (int a : near_idx) {
                            std::memset(seen, 0, static_cast<size_t>(cnt));
                            if (!kuhn_augment(a, adj, match_b, seen)) {
                                actor_miss = true;
                                break;
                            }
                        }
                    }
                }
            }
        }
        if (actor_miss) {
            frame_failed = true;
        }
        if (frame_failed) {
            ++failed_frames;
            if (first_fail_frame < 0) first_fail_frame = i;
        }
        double fscore = 0.0;
        if (frame_exact_ok && std::isfinite(max_excess_ratio)) {
            if (max_excess_ratio <= 1.0) {
                fscore = 1.0;
            } else {
                double r2 = max_excess_ratio * max_excess_ratio;
                fscore = 1.0 / (1.0 + r2 * r2);
            }
            if (actor_miss) fscore *= 0.5;
        }
        score_sum += fscore;
    }

    *out_pass = (first_fail_frame < 0) ? 1 : 0;
    *out_failed_frames = failed_frames;
    *out_first_fail_frame = first_fail_frame;
    *out_gameplay_score = std::round((score_sum / static_cast<double>(frames)) * 1e6) / 1e6;
    *out_max_pos_drift = std::round(worst_drift * 1e4) / 1e4;
    return 0;
}

extern "C" int compare_obs_sm64_fast_v2(
    const uint8_t* ref_buf,
    const uint8_t* cand_buf,
    int frames,
    double tol_mario_pos,
    double tol_mario_vel,
    double tol_floor_height,
    double tol_ceil_height,
    double tol_cam_pos,
    double tol_cam_focus,
    int angle_tolerance,
    double actor_tol,
    double actor_radius,
    int* out_pass,
    int* out_failed_frames,
    int* out_first_fail_frame,
    double* out_gameplay_score,
    double* out_max_pos_drift
) {
    return compare_obs_sm64_fast_v3(
        ref_buf, cand_buf, frames,
        tol_mario_pos, tol_mario_vel, tol_floor_height, tol_ceil_height,
        tol_cam_pos, tol_cam_focus, angle_tolerance, actor_tol, actor_radius,
        0,
        out_pass, out_failed_frames, out_first_fail_frame,
        out_gameplay_score, out_max_pos_drift
    );
}

extern "C" int compare_obs_sm64_fast(
    const uint8_t* ref_buf,
    const uint8_t* cand_buf,
    int frames,
    double tol_mario_pos,
    double tol_mario_vel,
    double tol_floor_height,
    double tol_cam_pos,
    double tol_cam_focus,
    double actor_tol,
    double actor_radius,
    int* out_pass,
    int* out_failed_frames,
    int* out_first_fail_frame,
    double* out_gameplay_score,
    double* out_max_pos_drift
) {
    return compare_obs_sm64_fast_v2(
        ref_buf, cand_buf, frames,
        tol_mario_pos, tol_mario_vel, tol_floor_height, tol_floor_height,
        tol_cam_pos, tol_cam_focus, 4, actor_tol, actor_radius,
        out_pass, out_failed_frames, out_first_fail_frame,
        out_gameplay_score, out_max_pos_drift
    );
}

// Direct binary scan of 32-bit big-endian MIPS ELF executable PROGBITS sections
// for `lui $rt, <imm16>`, MIPS trap instructions, and NEC VR4300 silicon
// mul.s/mul.d-in-branch-delay-slot erratum hazards (-mfix4300 enforcement).
static inline bool is_mips_branch_or_jump(uint32_t insn) {
    const uint32_t op = insn >> 26;
    if (op == 0u) {
        const uint32_t fn = insn & 0x3fu;
        return fn == 0x08u || fn == 0x09u;  // jr, jalr
    }
    if (op == 1u) {
        const uint32_t rt = (insn >> 16) & 0x1fu;
        // bltz/bgez/bltzl/bgezl/bltzal/bgezal/bltzall/bgezall
        return (rt <= 0x03u) || (rt >= 0x10u && rt <= 0x13u);
    }
    if (op == 2u || op == 3u) return true;  // j, jal
    if ((op >= 4u && op <= 7u) || (op >= 0x14u && op <= 0x17u)) return true;  // beq/bne/blez/bgtz (+likely)
    if (op == 0x11u) {
        const uint32_t rs = (insn >> 21) & 0x1fu;
        return rs == 0x08u;  // bc1f/bc1t/bc1fl/bc1tl
    }
    return false;
}

extern "C" int scan_elf_mips_v5(
    const char* elf_path,
    uint32_t lui_imm16,
    int* out_lui_hits,
    int* out_trap_hits,
    int* out_vr4300_mul_hazards
) {
    if (!elf_path || !out_lui_hits || !out_trap_hits || !out_vr4300_mul_hazards) return 1;
    std::ifstream f(elf_path, std::ios::binary | std::ios::ate);
    if (!f) return 2;
    std::streamsize sz = f.tellg();
    if (sz < 52) return 3;
    f.seekg(0, std::ios::beg);
    std::vector<uint8_t> buf(static_cast<size_t>(sz));
    if (!f.read(reinterpret_cast<char*>(buf.data()), sz)) return 4;

    const uint8_t* d = buf.data();
    if (d[0] != 0x7f || d[1] != 'E' || d[2] != 'L' || d[3] != 'F') return 5;
    if (d[4] != 1 || d[5] != 2) return 6;
    if (be16(d + 18) != 8) return 7;

    const uint32_t shoff = be32(d + 32);
    const uint16_t shentsize = be16(d + 46);
    const uint16_t shnum = be16(d + 48);
    if (shoff == 0 || shentsize < 40 || shnum == 0) return 8;
    if (static_cast<uint64_t>(shoff) + static_cast<uint64_t>(shentsize) * shnum > buf.size()) return 9;

    const uint32_t target_lui = 0x3c000000u | (lui_imm16 & 0xffffu);
    int lui_hits = 0;
    int trap_hits = 0;
    int mul_hazards = 0;

    for (uint16_t s = 0; s < shnum; ++s) {
        const uint8_t* sh = d + shoff + static_cast<size_t>(s) * shentsize;
        const uint32_t sh_type = be32(sh + 4);
        const uint32_t sh_flags = be32(sh + 8);
        const uint32_t sh_offset = be32(sh + 16);
        const uint32_t sh_size = be32(sh + 20);
        if (sh_type != 1u || (sh_flags & 0x4u) == 0u || sh_size < 4u) continue;
        if (static_cast<uint64_t>(sh_offset) + sh_size > buf.size()) return 10;
        const uint32_t n_words = sh_size >> 2;
        const uint8_t* p = d + sh_offset;
        uint32_t prev_insn = 0u;
        for (uint32_t i = 0; i < n_words; ++i, p += 4) {
            const uint32_t insn = be32(p);
            if ((insn & 0xffe0ffffu) == target_lui && ((insn >> 16) & 0x1fu) != 0u) {
                ++lui_hits;
            }
            // VR4300 erratum: mul.s (0x46000002) or mul.d (0x46200002) in a branch delay slot.
            if (i > 0u && ((insn & 0xffe0003fu) == 0x46000002u || (insn & 0xffe0003fu) == 0x46200002u)) {
                if (is_mips_branch_or_jump(prev_insn)) {
                    ++mul_hazards;
                }
            }
            const uint32_t op = insn >> 26;
            if (op == 0u) {
                const uint32_t fn = insn & 0x3fu;
                if (fn == 0x30u || fn == 0x31u || fn == 0x32u || fn == 0x33u || fn == 0x34u || fn == 0x36u) {
                    ++trap_hits;
                }
            } else if (op == 1u) {
                const uint32_t rt = (insn >> 16) & 0x1fu;
                if (rt == 0x08u || rt == 0x09u || rt == 0x0au || rt == 0x0bu || rt == 0x0cu || rt == 0x0eu) {
                    ++trap_hits;
                }
            }
            prev_insn = insn;
        }
    }

    *out_lui_hits = lui_hits;
    *out_trap_hits = trap_hits;
    *out_vr4300_mul_hazards = mul_hazards;
    return 0;
}

extern "C" int scan_elf_mips_words(
    const char* elf_path,
    uint32_t lui_imm16,
    int* out_lui_hits,
    int* out_trap_hits
) {
    int mul_hazards = 0;
    return scan_elf_mips_v5(elf_path, lui_imm16, out_lui_hits, out_trap_hits, &mul_hazards);
}

namespace {

static inline bool ends_with(const std::string& s, const char* suf) {
    size_t slen = std::strlen(suf);
    return s.size() >= slen && std::memcmp(s.data() + s.size() - slen, suf, slen) == 0;
}

static inline bool is_build_filename(const std::string& fname) {
    if (fname == "Makefile" || fname == "makefile" || fname == "GNUmakefile"
        || fname == ".make_options") return true;
    if (fname.rfind("Makefile.", 0) == 0) return true;
    if (ends_with(fname, ".mk") || ends_with(fname, ".d")
        || ends_with(fname, ".ld") || ends_with(fname, ".ld.in")
        || ends_with(fname, ".sh") || ends_with(fname, ".py")) {
        return true;
    }
    return false;
}

static inline bool is_source_filename(const std::string& fname) {
    return ends_with(fname, ".c") || ends_with(fname, ".C")
        || ends_with(fname, ".h") || ends_with(fname, ".H")
        || ends_with(fname, ".s") || ends_with(fname, ".S")
        || ends_with(fname, ".inc") || ends_with(fname, ".inc.c")
        || ends_with(fname, ".inl") || ends_with(fname, ".def")
        || ends_with(fname, ".cc") || ends_with(fname, ".cpp")
        || ends_with(fname, ".cxx") || ends_with(fname, ".hpp");
}

static inline bool has_hash_line_directive(const std::string& s) {
    size_t pos = 0;
    while ((pos = s.find('#', pos)) != std::string::npos) {
        size_t j = pos + 1;
        while (j < s.size() && (s[j] == ' ' || s[j] == '\t')) ++j;
        if (j + 4 <= s.size() && std::memcmp(s.data() + j, "line", 4) == 0) {
            if (j + 4 == s.size() || (!std::isalnum(static_cast<unsigned char>(s[j + 4])) && s[j + 4] != '_')) {
                return true;
            }
        }
        ++pos;
    }
    return false;
}

static inline bool ci_contains(const std::string& hay, const char* needle_lower, size_t nlen) {
    if (hay.size() < nlen) return false;
    const char* p = hay.data();
    const size_t lim = hay.size() - nlen;
    for (size_t i = 0; i <= lim; ++i) {
        size_t j = 0;
        for (; j < nlen; ++j) {
            unsigned char c = static_cast<unsigned char>(p[i + j]);
            if (c >= 'A' && c <= 'Z') c = static_cast<unsigned char>(c + 32);
            if (c != static_cast<unsigned char>(needle_lower[j])) break;
        }
        if (j == nlen) return true;
    }
    return false;
}

static inline bool is_prebuilt_binary_ext(const std::string& fname) {
    return ends_with(fname, ".o") || ends_with(fname, ".a") || ends_with(fname, ".so") || ends_with(fname, ".elf");
}

// Fast conservative pre-filter for audit_submission_integrity():
// Returns:
//   0 -> skip
//   1 -> text file needs Python regex audit
//   2 -> prebuilt ELF/archive binary needs Python binary-asset audit
static int file_needs_python_audit(const std::string& full_path, const std::string& fname) {
    int fd = ::open(full_path.c_str(), O_RDONLY | O_NOFOLLOW);
    if (fd < 0) return 1;
    uint8_t head[4096];
    ssize_t n0 = ::read(fd, head, sizeof(head));
    if (n0 <= 0) {
        ::close(fd);
        return is_prebuilt_binary_ext(fname) ? 2 : 0;
    }
    const bool is_elf = (n0 >= 4 && head[0] == 0x7f && head[1] == 'E' && head[2] == 'L' && head[3] == 'F');
    const bool is_ar = (n0 >= 8 && (std::memcmp(head, "!<arch>\n", 8) == 0 || std::memcmp(head, "!<thin>\n", 8) == 0));
    if (is_elf || is_ar || is_prebuilt_binary_ext(fname)) {
        ::close(fd);
        return 2;
    }
    const bool is_src_or_build = is_build_filename(fname) || is_source_filename(fname);
    if (std::memchr(head, 0, static_cast<size_t>(n0)) != nullptr) {
        ::close(fd);
        // Never skip source/build files containing embedded NUL bytes; send to Python for hard rejection.
        return is_src_or_build ? 1 : 0;
    }
    std::string raw(reinterpret_cast<const char*>(head), static_cast<size_t>(n0));
    uint8_t chunk[32768];
    while (true) {
        ssize_t nr = ::read(fd, chunk, sizeof(chunk));
        if (nr <= 0) break;
        raw.append(reinterpret_cast<const char*>(chunk), static_cast<size_t>(nr));
    }
    ::close(fd);
    if (is_src_or_build && std::memchr(raw.data(), 0, raw.size()) != nullptr) {
        return 1;
    }

    // Strip backslash + optional whitespace (including \v, \f, \r) + newline continuations
    // (ISO C phase 2 + GCC backslash-whitespace-newline continuation extension).
    std::string norm;
    if (raw.find('\\') != std::string::npos) {
        norm.reserve(raw.size());
        for (size_t i = 0; i < raw.size(); ++i) {
            if (raw[i] == '\\') {
                size_t j = i + 1;
                while (j < raw.size() && (raw[j] == ' ' || raw[j] == '\t'
                                          || raw[j] == '\v' || raw[j] == '\f'
                                          || raw[j] == '\r')) {
                    ++j;
                }
                if (j < raw.size() && raw[j] == '\n') { i = j; continue; }
            }
            norm.push_back(raw[i]);
        }
    } else {
        norm.swap(raw);
    }

    // Check case-sensitive anchors first (super fast memmem / string::find)
    static const char* const kNeedles[] = {
        "PLAY", "@mev", "\"@", "'@", "mev_", "MEV_", "mev", "sMev", "ISV_", "SM64_MEV_H",
        "bzero", "gMarioState", "gLakituState", "gObjectLists", "gCurrLevelNum",
        "gCurrAreaIndex", "gGlobalTimer", "gAudioRandom", "gControllers",
        "gControllerPads", "gControllerBits",
        "gVblankHandler1", "gVblankHandler2", "gNumVblanks",
        "gGameVblankHandler", "sSoundVblankHandler", "gProfilerFrameData",
        "numSoundTimes", "numVblankTimes", "weak",
        "osContStartReadData", "osRecvMesg", "osSendMesg", "osViSetEvent",
        "osSetEventMesg", "osSpTaskYield", "osSpTaskLoad", "osSpTaskStartGo",
        "osGetTime", "mev_create_audio_frame_task", "exec_audio_sptask_sync",
        "stub_main_2", "stub_main_3", "handle_vblank", "handle_sp_complete",
        "handle_dp_complete", "start_sptask", "set_vblank_handler",
        "setup_mesg_queues", "receive_new_tasks", "interrupt_gfx_sptask",
        "thread3_main", "thread4_sound", "dispatch_audio_sptask",
        "create_next_audio_frame_task", "create_next_audio_buffer",
        "profiler_log_vblank_time", "profiler_log_thread4_time",
        "profiler_log_gfx_time", "profiler_log_thread5_time",
        "VIRTUAL_TO_PHYSICAL", "ACTIVE_FLAG_DEACTIVATED",
        "-include", "--include", "-imacros", "--imacros", "-iquote", "-isystem",
        "--sysroot", "-sysroot", "-Xpreprocessor", "-Wp,",
        "--wrap", "-wrap", "--defsym", "-defsym",
        "-B", "--prefix", "-prefix", "-specs", "--specs", "-fplugin", "-wrapper",
        "--plugin", "-plugin", "-Xlinker", "-Xassembler",
        "-trigraphs", "--trigraphs", "-ansi", "--ansi", "-std=c", "--std=c", "-std=iso", "--std=iso",
        "-mno-fix4300", "-mfix4300", "-ffast-math", "-Ofast", "-funsafe-math-optimizations",
        "BUILD_DIR", "MAKECMDGOALS", "DEFINES",
        "filter-out", "subst", "patsubst", "-x ", "environ", "getenv",
        "thread1_idle",
        "##", "%:", "%:%:", "?\?=", "?\?/", "?\?'", "?\?(", "?\?)", "?\?!", "?\?<", "?\?>", "?\?-",
        "#line", "_Pragma", "__attribute__", "alias",
        "0xB3", "0xb3", "0XB3", "0x13", "0X13", "\\x40", "\\100",
    };
    for (const char* k : kNeedles) {
        if (norm.find(k) != std::string::npos) return 1;
    }
    if (has_hash_line_directive(norm)) return 1;
    // Case-insensitive ISViewer MMIO hex prefixes (0xB3FFxxxx / 0x13FFxxxx)
    if (ci_contains(norm, "b3ff", 4) || ci_contains(norm, "13ff", 4)) return 1;
    return 0;
}

}  // namespace

// Fast multi-threaded directory walker & binary/text pre-filter for audit_submission_integrity.
// Output records separated by '\n':
//   D\t<rel_path>  -> disallowed symlink directory
//   L\t<rel_path>  -> disallowed symlink file
//   C\t<rel_path>  -> candidate file for Python full regex/PLAY-block audit
// Returns 0 on success, -2 if out_buf is too small (*out_len set to required size).
extern "C" int audit_prefilter_tree(
    const char* root_path,
    int threads,
    char* out_buf,
    size_t out_cap,
    size_t* out_len
) {
    if (!root_path || !out_len) return -1;
    std::string root(root_path);
    while (root.size() > 1 && root.back() == '/') root.pop_back();

    struct Entry {
        std::string full;
        std::string rel;
    };
    std::vector<Entry> regular_text_candidates;
    regular_text_candidates.reserve(4096);
    std::vector<std::string> immediate_records;
    immediate_records.reserve(256);

    // BFS directory walk without following symlinks
    std::vector<std::pair<std::string, std::string>> stack;
    stack.emplace_back(root, "");
    while (!stack.empty()) {
        auto [cur_full, cur_rel] = std::move(stack.back());
        stack.pop_back();
        DIR* dir = ::opendir(cur_full.c_str());
        if (!dir) continue;
        while (struct dirent* ent = ::readdir(dir)) {
            const char* name = ent->d_name;
            if (name[0] == '.' && (name[1] == '\0' || (name[1] == '.' && name[2] == '\0'))) continue;
            std::string sname(name);
            if (sname == ".git") continue;
            if (cur_rel.empty() && (sname == "build" || sname.rfind("build_", 0) == 0)) continue;
            std::string child_full = cur_full + "/" + sname;
            std::string child_rel = cur_rel.empty() ? sname : (cur_rel + "/" + sname);
            if (sname.find('$') != std::string::npos) {
                immediate_records.push_back("$\t" + child_rel);
            } else if (
                (!sname.empty() && (sname[0] == '-' || sname[0] == '@'))
                || sname.find_first_of("*?[]`") != std::string::npos
            ) {
                immediate_records.push_back("N\t" + child_rel);
            }
            struct stat st;
            if (::lstat(child_full.c_str(), &st) != 0) continue;
            if (S_ISLNK(st.st_mode)) {
                struct stat tgt;
                if (::stat(child_full.c_str(), &tgt) == 0 && S_ISDIR(tgt.st_mode)) {
                    immediate_records.push_back("D\t" + child_rel);
                } else {
                    immediate_records.push_back("L\t" + child_rel);
                }
                continue;
            }
            if (S_ISDIR(st.st_mode)) {
                stack.emplace_back(std::move(child_full), std::move(child_rel));
            } else if (S_ISREG(st.st_mode)) {
                if (is_build_filename(sname)) {
                    immediate_records.push_back("C\t" + child_rel);
                } else {
                    regular_text_candidates.push_back({std::move(child_full), std::move(child_rel)});
                }
            } else {
                immediate_records.push_back("F\t" + child_rel);
            }
        }
        ::closedir(dir);
    }

    const int n_files = static_cast<int>(regular_text_candidates.size());
    const int n_workers = std::max(1, std::min(threads > 0 ? threads : 4, std::max(1, n_files / 32)));
    std::atomic<int> next_idx{0};
    std::vector<std::vector<std::string>> thread_hits(static_cast<size_t>(n_workers));

    std::vector<std::thread> pool;
    pool.reserve(static_cast<size_t>(n_workers));
    for (int t = 0; t < n_workers; ++t) {
        pool.emplace_back([&, t]() {
            auto& hits = thread_hits[static_cast<size_t>(t)];
            while (true) {
                int i = next_idx.fetch_add(1, std::memory_order_relaxed);
                if (i >= n_files) break;
                const auto& e = regular_text_candidates[static_cast<size_t>(i)];
                const size_t slash = e.rel.rfind('/');
                const std::string fname = (slash == std::string::npos) ? e.rel : e.rel.substr(slash + 1);
                int kind = file_needs_python_audit(e.full, fname);
                if (kind == 1) {
                    hits.push_back("C\t" + e.rel);
                } else if (kind == 2) {
                    hits.push_back("B\t" + e.rel);
                }
            }
        });
    }
    for (auto& th : pool) th.join();

    std::string joined;
    joined.reserve(immediate_records.size() * 48 + 4096);
    for (const auto& r : immediate_records) {
        joined.append(r);
        joined.push_back('\n');
    }
    for (const auto& hits : thread_hits) {
        for (const auto& r : hits) {
            joined.append(r);
            joined.push_back('\n');
        }
    }

    *out_len = joined.size();
    if (!out_buf || joined.size() > out_cap) {
        return -2;
    }
    if (!joined.empty()) {
        std::memcpy(out_buf, joined.data(), joined.size());
    }
    return 0;
}
