// Host unit test for main/ringbuf.cpp. Simulates NOR flash: writes can only
// clear bits (1->0), erase sets a sector to 0xFF. Also simulates torn writes.
//   g++ -std=c++17 -O1 -fsanitize=address,undefined -I../main test_ringbuf.cpp ../main/ringbuf.cpp -o t && ./t
#include <cassert>
#include <cstdio>
#include <cstring>
#include <string>
#include <vector>
#include "ringbuf.hpp"

struct RamFlash : FlashIO {
    std::vector<uint8_t> m;
    long writes_left = -1;   // >=0: fail (tear) after this many bytes written
    uint32_t erases = 0;
    explicit RamFlash(size_t n) : m(n, 0xFF) {}
    size_t size() const override { return m.size(); }
    bool read(uint32_t off, void *d, size_t n) override { memcpy(d, &m[off], n); return true; }
    bool write(uint32_t off, const void *s, size_t n) override {
        auto *p = (const uint8_t *)s;
        for (size_t i = 0; i < n; i++) {
            if (writes_left == 0) return false;
            if (writes_left > 0) writes_left--;
            if ((m[off + i] & p[i]) != p[i]) { fprintf(stderr, "NOR violation at %u\n", off + (unsigned)i); abort(); }
            m[off + i] &= p[i];
        }
        return true;
    }
    bool erase_sector(uint32_t s) override { memset(&m[s * kSector], 0xFF, kSector); erases++; return true; }
};

static std::vector<uint8_t> rec(uint32_t id, size_t len) {
    std::vector<uint8_t> v(len);
    for (size_t i = 0; i < len; i++) v[i] = (uint8_t)(id * 31 + i);
    memcpy(v.data(), &id, 4);
    return v;
}
static uint32_t id_of(const RbItem &it) { uint32_t id; memcpy(&id, it.payload.data(), 4); return id; }

int main() {
    // 1. basic append/peek/ack, persists across "reboot"
    {
        RamFlash f(8 * 4096);
        RingBuf rb(&f);
        assert(rb.init());
        for (uint32_t i = 1; i <= 10; i++) assert(rb.append(rec(i, 700).data(), 700));
        assert(rb.pending() == 10);
        auto items = rb.peek(4, 100000);
        assert(items.size() == 4 && id_of(items[0]) == 1 && id_of(items[3]) == 4);
        for (auto &it : items) rb.ack(it);
        assert(rb.pending() == 6);
        RingBuf rb2(&f);
        assert(rb2.init());
        assert(rb2.pending() == 6);
        auto again = rb2.peek(100, 1 << 20);
        assert(again.size() == 6 && id_of(again[0]) == 5 && id_of(again[5]) == 10);
        assert(again[2].payload == rec(7, 700));
        // byte cap: always returns at least one
        assert(rb2.peek(100, 10).size() == 1);
        printf("ok basic + reboot\n");
    }
    // 2. wrap-around many times with steady acking; wear spread evenly
    {
        RamFlash f(6 * 4096);
        RingBuf rb(&f);
        assert(rb.init());
        uint32_t next_ack = 1;
        for (uint32_t i = 1; i <= 2000; i++) {
            assert(rb.append(rec(i, 300 + (i % 500)).data(), 300 + (i % 500)));
            if (i % 3 == 0) {
                for (auto &it : rb.peek(3, 1 << 20)) { assert(id_of(it) == next_ack); next_ack++; rb.ack(it); }
            }
        }
        assert(rb.dropped() == 0);
        assert(rb.pending() == 2000 - (next_ack - 1));
        RingBuf rb2(&f);
        assert(rb2.init());
        assert(rb2.pending() == rb.pending());
        auto rest = rb2.peek(100, 1 << 20);
        assert(!rest.empty() && id_of(rest[0]) == next_ack);
        printf("ok wrap x2000, erases=%u\n", f.erases);
    }
    // 3. full buffer drops oldest, keeps newest, counts drops
    {
        RamFlash f(4 * 4096);
        RingBuf rb(&f);
        assert(rb.init());
        for (uint32_t i = 1; i <= 100; i++) assert(rb.append(rec(i, 1000).data(), 1000));
        assert(rb.dropped() > 0);
        auto all = rb.peek(1000, 1 << 24);
        assert(id_of(all.back()) == 100);
        assert(all.size() == rb.pending());
        for (size_t i = 1; i < all.size(); i++) assert(id_of(all[i]) == id_of(all[i - 1]) + 1);
        assert(rb.pending() + rb.dropped() == 100);
        RingBuf rb2(&f);
        assert(rb2.init() && rb2.pending() == rb.pending());
        printf("ok overflow: kept %u dropped %u\n", rb.pending(), rb.dropped());
    }
    // 4. torn write (power cut mid-record) -> record ignored, sector sealed, next appends fine
    {
        RamFlash f(8 * 4096);
        RingBuf rb(&f);
        assert(rb.init());
        for (uint32_t i = 1; i <= 3; i++) assert(rb.append(rec(i, 500).data(), 500));
        f.writes_left = 200;   // tear inside the payload of record 4
        assert(!rb.append(rec(4, 500).data(), 500));
        f.writes_left = -1;
        RingBuf rb2(&f);       // "reboot"
        assert(rb2.init());
        assert(rb2.pending() == 3);
        assert(rb2.append(rec(5, 500).data(), 500));
        auto all = rb2.peek(10, 1 << 20);
        assert(all.size() == 4 && id_of(all[3]) == 5);
        // tear in the header itself (payload complete, header partially written)
        f.writes_left = 500 + 2;
        rb2.append(rec(6, 500).data(), 500);
        f.writes_left = -1;
        RingBuf rb3(&f);
        assert(rb3.init());
        assert(rb3.pending() == 4);
        printf("ok torn writes\n");
    }
    // 5. corruption of a payload byte -> skipped, counted
    {
        RamFlash f(8 * 4096);
        RingBuf rb(&f);
        assert(rb.init());
        for (uint32_t i = 1; i <= 3; i++) assert(rb.append(rec(i, 400).data(), 400));
        f.m[8 + 12 + 412 + 12 + 50] &= 0x0F;   // flip bits inside record 2's payload
        RingBuf rb2(&f);
        assert(rb2.init());
        assert(rb2.pending() == 2 && rb2.corrupt() == 1);
        auto all = rb2.peek(10, 1 << 20);
        assert(all.size() == 2 && id_of(all[0]) == 1 && id_of(all[1]) == 3);
        printf("ok corruption\n");
    }
    // 6. too-large payload rejected
    {
        RamFlash f(4 * 4096);
        RingBuf rb(&f);
        assert(rb.init());
        std::vector<uint8_t> big(RingBuf::kMaxPayload + 1, 1);
        assert(!rb.append(big.data(), big.size()));
        assert(rb.append(big.data(), RingBuf::kMaxPayload));
        printf("ok size limit\n");
    }
    printf("ALL RINGBUF TESTS PASSED\n");
}
