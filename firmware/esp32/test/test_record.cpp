// Host unit test for main/record.cpp (reading serialization) and the pure
// serial diagnostics helpers (main/serial_diag.cpp).
//   g++ -std=c++17 -fsanitize=address,undefined -I../main test_record.cpp ../main/record.cpp ../main/serial_diag.cpp -o t && ./t
#include <cassert>
#include <cstdio>
#include <cstring>
#include "record.hpp"

// ---- 0.1.0 codec, verbatim, to prove old<->new compatibility ----------------
namespace v010 {
static void put(std::vector<uint8_t> &v, const void *p, size_t n) { auto *b = (const uint8_t *)p; v.insert(v.end(), b, b + n); }
std::vector<uint8_t> encode(const Reading &r, size_t max_total) {
    std::vector<uint8_t> v; uint8_t ver = 1; put(v, &ver, 1); put(v, &r.boot, 4); put(v, &r.seq, 4); put(v, &r.ts, 8);
    put(v, &r.uptime_ms, 8); put(v, &r.duration_ms, 2); uint8_t ok = r.ok ? 1 : 0; put(v, &ok, 1);
    uint8_t cl = (uint8_t)std::min<size_t>(r.cmd.size(), 16); put(v, &cl, 1); put(v, r.cmd.data(), cl);
    uint8_t el = (uint8_t)std::min<size_t>(r.error.size(), 120); put(v, &el, 1); put(v, r.error.data(), el);
    size_t room = max_total > v.size() + 2 ? max_total - v.size() - 2 : 0; uint16_t rl = (uint16_t)std::min(r.raw.size(), room);
    put(v, &rl, 2); put(v, r.raw.data(), rl); return v;
}
bool decode(const uint8_t *p, size_t n, Reading &o) {
    size_t i = 0; auto take = [&](void *dst, size_t k) { if (i + k > n) return false; memcpy(dst, p + i, k); i += k; return true; };
    uint8_t ver, ok, cl, el; uint16_t rl;
    if (!take(&ver, 1) || ver != 1) return false;
    if (!take(&o.boot, 4) || !take(&o.seq, 4) || !take(&o.ts, 8) || !take(&o.uptime_ms, 8) || !take(&o.duration_ms, 2) || !take(&ok, 1) || !take(&cl, 1)) return false;
    if (i + cl > n) return false;
    o.cmd.assign((const char *)p + i, cl); i += cl;
    if (!take(&el, 1) || i + el > n) return false;
    o.error.assign((const char *)p + i, el); i += el;
    if (!take(&rl, 2) || i + rl > n) return false;
    o.raw.assign((const char *)p + i, rl); o.ok = ok != 0; return true;
}
}  // namespace v010

static Reading base() {
    Reading r; r.boot = 7; r.seq = 42; r.ts = 1795000000; r.uptime_ms = 123456; r.duration_ms = 900; r.ok = true;
    r.cmd = "I20100"; r.error = ""; r.raw = std::string("\x01I20100\r\nTANK\x03", 15);
    return r;
}

static Reading with_diag() {
    Reading r = base();
    r.ok = false; r.raw = std::string("\x01I20100", 7); r.error = errcode_message(ErrCode::Loopback);
    r.has_diag = true; r.code = ErrCode::Loopback;
    r.diag.tx = std::string("\x01I20100", 7); r.diag.rx_len = 7; r.diag.first_byte_ms = 0;
    r.diag.errs.frame = 3; r.diag.errs.parity = 1; r.diag.errs.brk = 2; r.diag.errs.fifo_ovf = 0; r.diag.errs.buf_full = 70000;
    r.diag.echo = true; r.diag.baud = 9600; r.diag.fmt = SerFmt::F7E1; r.diag.attempt = 3;
    return r;
}

static void test_roundtrip_plain() {
    Reading r = base();
    auto v = reading_encode(r, 4000); Reading o;
    assert(reading_decode(v.data(), v.size(), o));
    assert(o.boot == 7 && o.seq == 42 && o.ts == r.ts && o.raw == r.raw && o.cmd == "I20100" && o.ok && !o.has_diag);
    // A reading without diagnostics is byte-identical to the 0.1.0 encoding.
    assert(v == v010::encode(r, 4000));
    r.raw = std::string(5000, 'x'); v = reading_encode(r, 4000); assert(v.size() == 4000);
    assert(reading_decode(v.data(), v.size(), o)); assert(o.raw.size() == 4000 - (v.size() - o.raw.size()));
    assert(!reading_decode(v.data(), 10, o));
}

static void test_old_to_new() {
    // A record written by 0.1.0 (still in the ring buffer after the OTA).
    Reading r = base(); r.ok = false; r.error = "no response (check null-modem wiring)"; r.raw.clear();
    auto v = v010::encode(r, 4076); Reading o;
    assert(reading_decode(v.data(), v.size(), o));
    assert(!o.has_diag && o.scan.empty() && o.error == r.error && !o.ok && o.raw.empty());
}

static void test_new_roundtrip_and_rollback() {
    Reading r = with_diag();
    auto v = reading_encode(r, 4076); Reading o;
    assert(reading_decode(v.data(), v.size(), o));
    assert(o.has_diag && o.code == ErrCode::Loopback && o.diag.tx == r.diag.tx && o.diag.rx_len == 7);
    assert(o.diag.first_byte_ms == 0 && o.diag.echo && o.diag.baud == 9600 && o.diag.fmt == SerFmt::F7E1 && o.diag.attempt == 3);
    assert(o.diag.errs.frame == 3 && o.diag.errs.parity == 1 && o.diag.errs.brk == 2 && o.diag.errs.buf_full == 0xFFFF);  // saturated
    assert(o.raw == r.raw && o.error == r.error);
    // Rollback: 0.1.0 still decodes a 0.2.0 record (ignores the trailer).
    Reading old;
    assert(v010::decode(v.data(), v.size(), old));
    assert(old.raw == r.raw && old.cmd == r.cmd && old.seq == r.seq && old.error == r.error);
}

static void test_size_limits() {
    // Diag block fits its budget even with the longest command.
    Reading r = with_diag(); r.raw.clear(); r.error.clear();
    r.diag.tx = std::string(40, 'I');   // truncated to 16
    Reading p = r; p.has_diag = false;
    size_t diag_bytes = reading_encode(r, 4076).size() - reading_encode(p, 4076).size();
    assert(diag_bytes <= kDiagMaxBytes);

    // A full scan table fits its budget.
    Reading s = base(); s.cmd = "scan"; s.raw.clear();
    for (int i = 0; i < 20; i++) { ScanEntry e; e.baud = 19200; e.fmt = SerFmt::F7O1; e.code = ErrCode::Garbled; e.rx_len = 99999; e.frame_err = 5; s.scan.push_back(e); }
    Reading q = s; q.scan.clear();
    size_t scan_bytes = reading_encode(s, 4076).size() - reading_encode(q, 4076).size();
    assert(scan_bytes <= kScanMaxBytes + 3);
    Reading so; auto sv = reading_encode(s, 4076);
    assert(reading_decode(sv.data(), sv.size(), so));
    assert(so.scan.size() == kScanMaxRows && so.scan[0].rx_len == 0xFFFF && so.scan[14].fmt == SerFmt::F7O1 && so.scan[3].code == ErrCode::Garbled);

    // Max-size response + max error + diag + scan still fits one ring-buffer
    // record (4076 bytes); raw gives way, diagnostics are kept.
    Reading big = with_diag(); big.scan = s.scan; big.error = std::string(300, 'e'); big.raw = std::string(3800, 'R');
    auto bv = reading_encode(big, 4076);
    assert(bv.size() <= 4076);
    Reading bo; assert(reading_decode(bv.data(), bv.size(), bo));
    assert(bo.has_diag && bo.scan.size() == kScanMaxRows && bo.raw.size() > 3600 && bo.error.size() == 160);

    // Garbage in the trailer never breaks the reading itself.
    auto g = reading_encode(base(), 4076);
    g.push_back('X'); g.push_back(200); g.push_back(0); g.push_back(1); g.push_back(250);
    Reading go; assert(reading_decode(g.data(), g.size(), go)); assert(!go.has_diag && go.raw == base().raw);
}

static void test_classify() {
    UartErrs none, fe; fe.frame = 2; UartErrs brk; brk.brk = 1;
    assert(classify_exchange(0, false, false, none) == ErrCode::NoData);
    assert(classify_exchange(0, false, false, brk) == ErrCode::LineNoise);
    assert(classify_exchange(7, true, false, none) == ErrCode::Loopback);
    assert(classify_exchange(7, true, false, fe) == ErrCode::Loopback);
    assert(classify_exchange(500, false, true, fe) == ErrCode::Garbled);
    assert(classify_exchange(500, false, false, none) == ErrCode::NoEtx);
    assert(classify_exchange(500, false, true, none) == ErrCode::Ok);
    std::string tx("\x01I20100", 7);
    assert(rx_is_echo(tx, tx) && rx_is_echo(tx, tx + "more"));
    assert(!rx_is_echo(tx, std::string("\x01\r\nI20100", 9)) && !rx_is_echo(tx, "\x01I2"));
    // every failure class has its own distinct message, all short enough for a record
    for (int a = 1; a < kErrCodeCount; a++) {
        assert(strlen(errcode_message((ErrCode)a)) > 0 && strlen(errcode_message((ErrCode)a)) <= 120);
        for (int b = a + 1; b < kErrCodeCount; b++) assert(strcmp(errcode_message((ErrCode)a), errcode_message((ErrCode)b)) != 0);
    }
    assert(to_hex(std::string("\x01I2", 3)) == "01 49 32");
    assert(printable(std::string("\x01" "AB\r\n\x03\xff", 7)) == ".AB\r\n..");
    SerFmt f; assert(serfmt_parse("7e1", f) && f == SerFmt::F7E1 && serfmt_parse("8-N-1", f) && f == SerFmt::F8N1 && !serfmt_parse("9N1", f));
    assert(uart_desc(9600, SerFmt::F8N1) == "9600-8-N-1" && uart_desc(1200, SerFmt::F7O1) == "1200-7-O-1");
    std::vector<ScanEntry> rows(3); rows[0].code = ErrCode::NoData; rows[1].code = ErrCode::Ok; rows[2].code = ErrCode::Ok;
    assert(scan_best(rows) == 1); rows[1].code = rows[2].code = ErrCode::Garbled; assert(scan_best(rows) == -1);
}

int main() {
    test_roundtrip_plain();
    test_old_to_new();
    test_new_roundtrip_and_rollback();
    test_size_limits();
    test_classify();
    puts("record ok");
}
