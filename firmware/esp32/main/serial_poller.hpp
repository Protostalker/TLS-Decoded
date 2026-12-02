// TLS console serial exchange on UART2 (via MAX3232): SOH + command, read
// until ETX. Raw bytes are returned untouched; the cloud decodes them.
// Every exchange also records diagnostics (serial_diag.hpp): bytes sent,
// first-byte latency, UART line errors from the driver's event queue, echo.
//
// Only the poll task calls serial_exchange / serial_scan / serial_configure,
// so the port is never used by two tasks at once.
#pragma once
#include <cstdint>
#include <functional>
#include <string>
#include <vector>
#include "serial_diag.hpp"

struct SerialResult {
    bool ok = false;
    std::string raw;
    std::string error;       // human message (errcode_message), empty when ok
    ErrCode code = ErrCode::NoData;
    uint32_t duration_ms = 0;
    SerialDiag diag;
};

void serial_init(uint32_t baud, SerFmt fmt);
// Apply line settings now (no-op if unchanged). Poll task only.
void serial_configure(uint32_t baud, SerFmt fmt);
uint32_t serial_baud();
SerFmt serial_format();

SerialResult serial_exchange(const std::string &cmd, uint32_t timeout_ms, int attempts = 3);

// Try `cmd` once at every baud x format in the fixed scan list: 3 s for a
// first byte, up to 15 s for a clean reply in progress, and a quiet line
// before each combination. Always restores the configured settings.
// `best_raw` receives the response of the first combination that answered
// cleanly. `progress(done, total)` is called after each combination.
std::vector<ScanEntry> serial_scan(const std::string &cmd, std::string &best_raw,
                                   const std::function<void(const std::vector<ScanEntry> &, int total)> &progress);

// Cumulative UART line-error counters since boot (any task).
UartErrs serial_uart_totals();
