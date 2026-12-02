// Serial diagnostics: plain data + pure helpers, no ESP-IDF dependencies
// (host-testable, see test/test_record.cpp).
//
// The firmware only captures facts (bytes, counters, timings). The error
// code is a coarse classification of those facts so the LAN page and the
// cloud can show a specific hint; interpretation beyond that is done by
// the cloud and the UI.
#pragma once
#include <cstdint>
#include <string>
#include <vector>

// Console port data format. 8-N-1 is the TLS default; some console ports
// are configured 7-E-1.
enum class SerFmt : uint8_t { F8N1 = 0, F7E1 = 1, F7O1 = 2 };
static constexpr int kSerFmtCount = 3;

const char *serfmt_name(SerFmt f);                        // "8N1"
bool serfmt_parse(const std::string &s, SerFmt &out);     // "8N1" | "7E1" | "7O1" (case-insensitive)
std::string uart_desc(uint32_t baud, SerFmt f);           // "9600-8-N-1"

// Result classification of one exchange (spec 3.2). Values are stored in
// the flash ring buffer, so never renumber.
enum class ErrCode : uint8_t { Ok = 0, NoData = 1, LineNoise = 2, Loopback = 3, Garbled = 4, NoEtx = 5 };
static constexpr int kErrCodeCount = 6;

const char *errcode_name(ErrCode c);       // "no_data"
const char *errcode_message(ErrCode c);    // human hint, <= 120 chars
ErrCode errcode_from_u8(uint8_t v);        // unknown values -> NoData

// UART line-error counts (from the driver's event queue).
struct UartErrs {
    uint32_t frame = 0, parity = 0, brk = 0, fifo_ovf = 0, buf_full = 0;
    uint32_t total() const { return frame + parity + brk + fifo_ovf + buf_full; }
    void add(const UartErrs &o) {
        frame += o.frame; parity += o.parity; brk += o.brk; fifo_ovf += o.fifo_ovf; buf_full += o.buf_full;
    }
};

// Facts about one exchange (spec 3.1).
struct SerialDiag {
    std::string tx;              // exact bytes sent (SOH + command), max 16 kept
    uint32_t rx_len = 0;         // bytes received, before truncation
    int32_t first_byte_ms = -1;  // end of TX -> first RX byte, -1 = nothing received
    UartErrs errs;
    bool echo = false;           // RX starts with exactly the TX bytes
    uint32_t baud = 0;
    SerFmt fmt = SerFmt::F8N1;
    uint8_t attempt = 0;         // 1..3
};

// One row of a serial scan (spec 3.5).
struct ScanEntry {
    uint32_t baud = 0;
    SerFmt fmt = SerFmt::F8N1;
    uint32_t rx_len = 0;
    ErrCode code = ErrCode::NoData;
    uint32_t frame_err = 0;
};

// Fixed scan list. Never sends anything but the first configured I-report.
extern const uint32_t kScanBauds[5];
extern const SerFmt kScanFormats[3];

// True if `rx` starts with exactly `tx`.
bool rx_is_echo(const std::string &tx, const std::string &rx);

// Classify an exchange. Order matters: no bytes first, then echo (a
// loopback jumper hears our own command), then framing errors, then a
// missing ETX.
ErrCode classify_exchange(uint32_t rx_len, bool echo, bool got_etx, const UartErrs &e);

// Hex helpers for JSON ("01 49 32 30").
std::string to_hex(const std::string &bytes, size_t max_bytes = SIZE_MAX);
// Printable view of raw console bytes: keeps printable ASCII, CR, LF, TAB;
// everything else becomes '.'. Safe to put in JSON as-is.
std::string printable(const std::string &bytes, size_t max_bytes = SIZE_MAX);
// Index of the first scan entry with code Ok, or -1.
int scan_best(const std::vector<ScanEntry> &rows);
