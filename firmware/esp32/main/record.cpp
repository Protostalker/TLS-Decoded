#include "record.hpp"
#include <algorithm>

#include <cstring>

// Layout (little endian):
//   u8 version(1) u32 boot u32 seq i64 ts i64 uptime_ms u16 duration_ms u8 ok
//   u8 cmd_len cmd   u8 err_len err   u16 raw_len raw
static void put(std::vector<uint8_t> &v, const void *p, size_t n) {
    auto *b = (const uint8_t *)p;
    v.insert(v.end(), b, b + n);
}

std::vector<uint8_t> reading_encode(const Reading &r, size_t max_total) {
    std::vector<uint8_t> v;
    v.reserve(64 + r.raw.size());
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
    uint8_t el = (uint8_t)std::min<size_t>(r.error.size(), 120);
    put(v, &el, 1);
    put(v, r.error.data(), el);
    size_t room = max_total > v.size() + 2 ? max_total - v.size() - 2 : 0;
    uint16_t rl = (uint16_t)std::min(r.raw.size(), room);
    put(v, &rl, 2);
    put(v, r.raw.data(), rl);
    return v;
}

bool reading_decode(const uint8_t *p, size_t n, Reading &o) {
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
    o.ok = ok != 0;
    return true;
}
