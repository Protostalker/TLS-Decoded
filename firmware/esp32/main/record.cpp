#include "record.hpp"
#include <algorithm>

#include <cstring>

// Layout (little endian):
//   u8 version(1) u32 boot u32 seq i64 ts i64 uptime_ms u16 duration_ms u8 ok
//   u8 cmd_len cmd   u8 err_len err   u16 raw_len raw
//   [optional, 0.2.0+]  u8 'X' u16 ext_len  ext: TLVs [u8 tag][u8 len][bytes]
//       tag 1 = diag block, tag 2 = scan table; unknown tags are skipped.
//
// The version byte stays 1 on purpose: 0.1.0's decoder reads up to raw and
// ignores trailing bytes, so records written by 0.2.0 still decode after a
// rollback (without diagnostics), and 0.1.0 records decode here with
// has_diag = false.
static constexpr uint8_t kExtMagic = 'X';
static constexpr uint8_t kTagDiag = 1, kTagScan = 2;
static constexpr size_t kMaxTx = 16;

static void put(std::vector<uint8_t> &v, const void *p, size_t n) {
    auto *b = (const uint8_t *)p;
    v.insert(v.end(), b, b + n);
}
static void put8(std::vector<uint8_t> &v, uint8_t x) { v.push_back(x); }
static void put16(std::vector<uint8_t> &v, uint32_t x) {
    uint16_t s = (uint16_t)std::min<uint32_t>(x, 0xFFFF);   // saturate counters
    put(v, &s, 2);
}
static void put32(std::vector<uint8_t> &v, uint32_t x) { put(v, &x, 4); }

static std::vector<uint8_t> encode_ext(const Reading &r) {
    std::vector<uint8_t> ext;
    if (r.has_diag) {
        std::vector<uint8_t> d;
        put8(d, (uint8_t)r.code);
        put8(d, r.diag.attempt);
        put8(d, (uint8_t)r.diag.fmt);
        put8(d, r.diag.echo ? 1 : 0);
        put32(d, r.diag.baud);
        put32(d, r.diag.rx_len);
        int32_t fb = r.diag.first_byte_ms;
        put(d, &fb, 4);
        put16(d, r.diag.errs.frame);
        put16(d, r.diag.errs.parity);
        put16(d, r.diag.errs.brk);
        put16(d, r.diag.errs.fifo_ovf);
        put16(d, r.diag.errs.buf_full);
        uint8_t tl = (uint8_t)std::min(r.diag.tx.size(), kMaxTx);
        put8(d, tl);
        put(d, r.diag.tx.data(), tl);
        put8(ext, kTagDiag);
        put8(ext, (uint8_t)d.size());
        ext.insert(ext.end(), d.begin(), d.end());
    }
    if (!r.scan.empty()) {
        std::vector<uint8_t> s;
        size_t rows = std::min(r.scan.size(), kScanMaxRows);
        put8(s, (uint8_t)rows);
        for (size_t i = 0; i < rows; i++) {
            const ScanEntry &e = r.scan[i];
            put32(s, e.baud);
            put8(s, (uint8_t)e.fmt);
            put8(s, (uint8_t)e.code);
            put16(s, e.rx_len);
            put16(s, e.frame_err);
        }
        put8(ext, kTagScan);
        put8(ext, (uint8_t)s.size());
        ext.insert(ext.end(), s.begin(), s.end());
    }
    return ext;
}

std::vector<uint8_t> reading_encode(const Reading &r, size_t max_total) {
    std::vector<uint8_t> ext = encode_ext(r);
    size_t ext_total = ext.empty() ? 0 : 3 + ext.size();

    std::vector<uint8_t> v;
    v.reserve(64 + r.raw.size() + ext_total);
    uint8_t ver = 1;
    put(v, &ver, 1);
    put(v, &r.boot, 4);
    put(v, &r.seq, 4);
    put(v, &r.ts, 8);
    put(v, &r.uptime_ms, 8);
    put(v, &r.duration_ms, 2);
    uint8_t ok = r.ok ? 1 : 0;
    put(v, &ok, 1);
    uint8_t cl = (uint8_t)std::min<size_t>(r.cmd.size(), 16);
    put(v, &cl, 1);
    put(v, r.cmd.data(), cl);
    uint8_t el = (uint8_t)std::min<size_t>(r.error.size(), 160);
    put(v, &el, 1);
    put(v, r.error.data(), el);
    // The diagnostic section is small and always kept; raw gives way.
    size_t fixed = v.size() + 2 + ext_total;
    size_t room = max_total > fixed ? max_total - fixed : 0;
    uint16_t rl = (uint16_t)std::min(r.raw.size(), room);
    put(v, &rl, 2);
    put(v, r.raw.data(), rl);
    if (!ext.empty() && v.size() + ext_total <= max_total) {
        put8(v, kExtMagic);
        uint16_t xl = (uint16_t)ext.size();
        put(v, &xl, 2);
        v.insert(v.end(), ext.begin(), ext.end());
    }
    return v;
}

static void decode_ext(const uint8_t *p, size_t n, Reading &o) {
    size_t i = 0;
    while (i + 2 <= n) {
        uint8_t tag = p[i], len = p[i + 1];
        i += 2;
        if (i + len > n) return;
        const uint8_t *d = p + i;
        if (tag == kTagDiag && len >= 27) {
            SerialDiag g;
            uint16_t s;
            o.code = errcode_from_u8(d[0]);
            g.attempt = d[1];
            g.fmt = d[2] < kSerFmtCount ? (SerFmt)d[2] : SerFmt::F8N1;
            g.echo = d[3] != 0;
            memcpy(&g.baud, d + 4, 4);
            memcpy(&g.rx_len, d + 8, 4);
            memcpy(&g.first_byte_ms, d + 12, 4);
            memcpy(&s, d + 16, 2); g.errs.frame = s;
            memcpy(&s, d + 18, 2); g.errs.parity = s;
            memcpy(&s, d + 20, 2); g.errs.brk = s;
            memcpy(&s, d + 22, 2); g.errs.fifo_ovf = s;
            memcpy(&s, d + 24, 2); g.errs.buf_full = s;
            uint8_t tl = d[26];
            if (27u + tl <= len) g.tx.assign((const char *)d + 27, tl);
            o.diag = g;
            o.has_diag = true;
        } else if (tag == kTagScan && len >= 1) {
            uint8_t rows = d[0];
            if (1u + rows * 10u > len) { i += len; continue; }
            o.scan.clear();
            for (uint8_t k = 0; k < rows; k++) {
                const uint8_t *e = d + 1 + k * 10;
                ScanEntry s;
                uint16_t u;
                memcpy(&s.baud, e, 4);
                s.fmt = e[4] < kSerFmtCount ? (SerFmt)e[4] : SerFmt::F8N1;
                s.code = errcode_from_u8(e[5]);
                memcpy(&u, e + 6, 2); s.rx_len = u;
                memcpy(&u, e + 8, 2); s.frame_err = u;
                o.scan.push_back(s);
            }
        }
        i += len;
    }
}

bool reading_decode(const uint8_t *p, size_t n, Reading &o) {
    o = Reading();
    size_t i = 0;
    auto take = [&](void *dst, size_t k) {
        if (i + k > n) return false;
        memcpy(dst, p + i, k);
        i += k;
        return true;
    };
    uint8_t ver, ok, cl, el;
    uint16_t rl;
    if (!take(&ver, 1) || ver != 1) return false;
    if (!take(&o.boot, 4) || !take(&o.seq, 4) || !take(&o.ts, 8) || !take(&o.uptime_ms, 8) ||
        !take(&o.duration_ms, 2) || !take(&ok, 1) || !take(&cl, 1)) return false;
    if (i + cl > n) return false;
    o.cmd.assign((const char *)p + i, cl);
    i += cl;
    if (!take(&el, 1) || i + el > n) return false;
    o.error.assign((const char *)p + i, el);
    i += el;
    if (!take(&rl, 2) || i + rl > n) return false;
    o.raw.assign((const char *)p + i, rl);
    i += rl;
    o.ok = ok != 0;
    // Optional trailing diagnostics. Anything malformed there is ignored:
    // the reading itself is still good.
    uint16_t xl;
    if (i + 3 <= n && p[i] == kExtMagic) {
        i += 1;
        take(&xl, 2);
        if (i + xl <= n) decode_ext(p + i, xl, o);
    }
    return true;
}
