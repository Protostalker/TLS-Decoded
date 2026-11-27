// One console exchange, as stored in the ring buffer and uploaded.
#pragma once
#include <cstdint>
#include <string>
#include <vector>

struct Reading {
    uint32_t boot = 0;
    uint32_t seq = 0;
    int64_t ts = 0;          // unix seconds UTC, 0 = clock not synced yet
    int64_t uptime_ms = 0;
    uint16_t duration_ms = 0;
    bool ok = false;
    std::string cmd;
    std::string error;
    std::string raw;         // raw bytes from the console, SOH..ETX
};

std::vector<uint8_t> reading_encode(const Reading &r, size_t max_total);
bool reading_decode(const uint8_t *p, size_t n, Reading &out);
