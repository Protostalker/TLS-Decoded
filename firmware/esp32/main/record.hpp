// One console exchange, as stored in the ring buffer and uploaded.
#pragma once
#include <cstdint>
#include <string>
#include <vector>
#include "serial_diag.hpp"

struct Reading {
    uint32_t boot = 0;
    uint32_t seq = 0;
    int64_t ts = 0;          // unix seconds UTC, 0 = clock not synced yet
    int64_t uptime_ms = 0;
    uint16_t duration_ms = 0;
    bool ok = false;
    std::string cmd;         // the I-report, or "scan" for a serial scan result
    std::string error;
    std::string raw;         // raw bytes from the console, SOH..ETX

    // 0.2.0 diagnostics (optional trailing section, see record.cpp)
    bool has_diag = false;
    ErrCode code = ErrCode::Ok;
    SerialDiag diag;
    std::vector<ScanEntry> scan;   // only for cmd == "scan"
};

// Size limits of the optional diagnostic section. The diag block is at
// most kDiagMaxBytes; a full scan table at most kScanMaxBytes.
static constexpr size_t kDiagMaxBytes = 64;
static constexpr size_t kScanMaxRows = 15;
static constexpr size_t kScanMaxBytes = 3 + kScanMaxRows * 10;   // tag + len + count + rows

std::vector<uint8_t> reading_encode(const Reading &r, size_t max_total);
bool reading_decode(const uint8_t *p, size_t n, Reading &out);
