#include "serial_diag.hpp"

#include <cctype>
#include <cstdio>

const uint32_t kScanBauds[5] = {1200, 2400, 4800, 9600, 19200};
const SerFmt kScanFormats[3] = {SerFmt::F8N1, SerFmt::F7E1, SerFmt::F7O1};

const char *serfmt_name(SerFmt f) {
    switch (f) {
        case SerFmt::F7E1: return "7E1";
        case SerFmt::F7O1: return "7O1";
        default: return "8N1";
    }
}

bool serfmt_parse(const std::string &s, SerFmt &out) {
    std::string u;
    for (char c : s) if (c != '-') u += (char)toupper((unsigned char)c);
    if (u == "8N1") { out = SerFmt::F8N1; return true; }
    if (u == "7E1") { out = SerFmt::F7E1; return true; }
    if (u == "7O1") { out = SerFmt::F7O1; return true; }
    return false;
}

std::string uart_desc(uint32_t baud, SerFmt f) {
    const char *n = serfmt_name(f);
    char b[24];
    snprintf(b, sizeof b, "%lu-%c-%c-%c", (unsigned long)baud, n[0], n[1], n[2]);
    return b;
}

const char *errcode_name(ErrCode c) {
    switch (c) {
        case ErrCode::Ok: return "ok";
        case ErrCode::NoData: return "no_data";
        case ErrCode::LineNoise: return "line_noise";
        case ErrCode::Loopback: return "loopback";
        case ErrCode::Garbled: return "garbled";
        case ErrCode::NoEtx: return "no_etx";
    }
    return "no_data";
}

const char *errcode_message(ErrCode c) {
    switch (c) {
        case ErrCode::Ok: return "";
        case ErrCode::NoData:
            return "No data from console. Check DB9: crossover (2/3), right port, MAX3232 output level, handshake lines.";
        case ErrCode::LineNoise:
            return "Line activity but no valid bytes. Likely baud/format mismatch or weak RS-232 levels.";
        case ErrCode::Loopback:
            return "Heard our own command echoed (2-3 loopback jumper or shorted cable). ESP32 and MAX3232 path is OK.";
        case ErrCode::Garbled:
            return "Data received with framing errors. Check baud/format and RS-232 levels.";
        case ErrCode::NoEtx:
            return "Response ended without ETX (partial or truncated).";
    }
    return "";
}

ErrCode errcode_from_u8(uint8_t v) {
    return v < kErrCodeCount ? (ErrCode)v : ErrCode::NoData;
}

bool rx_is_echo(const std::string &tx, const std::string &rx) {
    return !tx.empty() && rx.size() >= tx.size() && rx.compare(0, tx.size(), tx) == 0;
}

ErrCode classify_exchange(uint32_t rx_len, bool echo, bool got_etx, const UartErrs &e) {
    if (rx_len == 0) return e.total() ? ErrCode::LineNoise : ErrCode::NoData;
    if (echo) return ErrCode::Loopback;
    if (e.frame > 0) return ErrCode::Garbled;
    if (!got_etx) return ErrCode::NoEtx;
    return ErrCode::Ok;
}

std::string to_hex(const std::string &bytes, size_t max_bytes) {
    static const char *H = "0123456789ABCDEF";
    size_t n = bytes.size() < max_bytes ? bytes.size() : max_bytes;
    std::string o;
    o.reserve(n * 3);
    for (size_t i = 0; i < n; i++) {
        if (i) o += ' ';
        uint8_t b = (uint8_t)bytes[i];
        o += H[b >> 4];
        o += H[b & 15];
    }
    return o;
}

std::string printable(const std::string &bytes, size_t max_bytes) {
    size_t n = bytes.size() < max_bytes ? bytes.size() : max_bytes;
    std::string o;
    o.reserve(n);
    for (size_t i = 0; i < n; i++) {
        uint8_t b = (uint8_t)bytes[i];
        o += (b == '\r' || b == '\n' || b == '\t' || (b >= 32 && b < 127)) ? (char)b : '.';
    }
    return o;
}

int scan_best(const std::vector<ScanEntry> &rows) {
    for (size_t i = 0; i < rows.size(); i++)
        if (rows[i].code == ErrCode::Ok) return (int)i;
    return -1;
}
