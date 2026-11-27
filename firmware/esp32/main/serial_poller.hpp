// TLS console serial exchange on UART2 (via MAX3232): SOH + command, read
// until ETX. Raw bytes are returned untouched; the cloud decodes them.
#pragma once
#include <cstdint>
#include <string>

struct SerialResult {
    bool ok = false;
    std::string raw;
    std::string error;
    uint32_t duration_ms = 0;
};

void serial_init(uint32_t baud);
void serial_set_baud(uint32_t baud);
SerialResult serial_exchange(const std::string &cmd, uint32_t timeout_ms, int attempts = 3);
