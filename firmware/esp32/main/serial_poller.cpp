#include "serial_poller.hpp"

#include <atomic>
#include <cstring>
#include "driver/uart.h"
#include "esp_log.h"
#include "esp_task_wdt.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "sdkconfig.h"

static const char *TAG = "serial";
static constexpr uart_port_t PORT = UART_NUM_2;
static constexpr uint8_t SOH = 0x01, ETX = 0x03;
static constexpr size_t MAX_RESPONSE = 3800;   // fits one ring-buffer record
static constexpr uint32_t IDLE_GAP_MS = 1500;  // silence after data = done (no ETX)
static constexpr uint32_t SCAN_TIMEOUT_MS = 3000;       // no first byte within this = no answer
static constexpr uint32_t SCAN_MAX_MS = 15000;          // a clean reply may take longer at 1200 baud
static constexpr uint32_t QUIET_MS = 150;               // line silence required before sending
static constexpr uint32_t SCAN_IDLE_GAP_MS = 4000;      // scan: tolerate pauses inside a slow reply
static constexpr uint32_t SCAN_QUIET_AFTER_DATA_MS = 3000;   // after a combination that got bytes
static constexpr uint32_t SCAN_QUIET_MS = 300;          // after one that got nothing
static constexpr int EVQ_DEPTH = 32;

static QueueHandle_t s_evq = nullptr;
static uint32_t s_baud = 0;
static SerFmt s_fmt = SerFmt::F8N1;

// Cumulative line errors since boot, read by the web/heartbeat tasks.
static std::atomic<uint32_t> s_tot_frame{0}, s_tot_parity{0}, s_tot_brk{0}, s_tot_ovf{0}, s_tot_full{0};

static void apply_line(uint32_t baud, SerFmt fmt) {
    uart_word_length_t bits = fmt == SerFmt::F8N1 ? UART_DATA_8_BITS : UART_DATA_7_BITS;
    uart_parity_t par = fmt == SerFmt::F7E1 ? UART_PARITY_EVEN : fmt == SerFmt::F7O1 ? UART_PARITY_ODD : UART_PARITY_DISABLE;
    uart_set_baudrate(PORT, baud);
    uart_set_word_length(PORT, bits);
    uart_set_parity(PORT, par);
    uart_set_stop_bits(PORT, UART_STOP_BITS_1);
    s_baud = baud;
    s_fmt = fmt;
}

void serial_init(uint32_t baud, SerFmt fmt) {
    uart_config_t c = {};
    c.baud_rate = (int)baud;
    c.data_bits = UART_DATA_8_BITS;
    c.parity = UART_PARITY_DISABLE;
    c.stop_bits = UART_STOP_BITS_1;
    c.flow_ctrl = UART_HW_FLOWCTRL_DISABLE;
    c.source_clk = UART_SCLK_DEFAULT;
    // With an event queue so each exchange can count framing/parity/break/
    // overflow errors (the key signal for baud, format and level problems).
    ESP_ERROR_CHECK(uart_driver_install(PORT, 8192, 0, EVQ_DEPTH, &s_evq, 0));
    ESP_ERROR_CHECK(uart_param_config(PORT, &c));
    ESP_ERROR_CHECK(uart_set_pin(PORT, CONFIG_TLS_EDGE_UART_TX_GPIO, CONFIG_TLS_EDGE_UART_RX_GPIO,
                                 UART_PIN_NO_CHANGE, UART_PIN_NO_CHANGE));
    apply_line(baud, fmt);
    ESP_LOGI(TAG, "UART2 %s, RX=GPIO%d TX=GPIO%d", uart_desc(baud, fmt).c_str(),
             CONFIG_TLS_EDGE_UART_RX_GPIO, CONFIG_TLS_EDGE_UART_TX_GPIO);
}

void serial_configure(uint32_t baud, SerFmt fmt) {
    if (baud == s_baud && fmt == s_fmt) return;
    apply_line(baud, fmt);
    ESP_LOGI(TAG, "UART2 now %s", uart_desc(baud, fmt).c_str());
}

uint32_t serial_baud() { return s_baud; }
SerFmt serial_format() { return s_fmt; }

UartErrs serial_uart_totals() {
    UartErrs e;
    e.frame = s_tot_frame; e.parity = s_tot_parity; e.brk = s_tot_brk; e.fifo_ovf = s_tot_ovf; e.buf_full = s_tot_full;
    return e;
}

// Count line errors queued by the driver since the last call. Data events
// are discarded (we read the ring buffer directly); draining often keeps
// the queue from filling up and dropping error events.
static void drain_events(UartErrs *e) {
    if (!s_evq) return;
    uart_event_t ev;
    while (xQueueReceive(s_evq, &ev, 0) == pdTRUE) {
        if (!e) continue;
        switch (ev.type) {
            case UART_FRAME_ERR: e->frame++; break;
            case UART_PARITY_ERR: e->parity++; break;
            case UART_BREAK: e->brk++; break;
            case UART_FIFO_OVF: e->fifo_ovf++; break;   // the driver already reset the HW FIFO
            case UART_BUFFER_FULL: e->buf_full++; break;
            default: break;
        }
    }
}

// Wait until the console has been silent for quiet_ms (discarding whatever
// arrives), at most max_ms. Without this, the tail of a reply that was
// still coming in (a slow baud, or the previous attempt timing out) would
// be read as the start of the next exchange, and a stray ETX in it could
// even pass for a complete answer.
static void settle_line(uint32_t quiet_ms, uint32_t max_ms) {
    uint8_t buf[128];
    int64_t start = esp_timer_get_time(), last = start;
    while (esp_timer_get_time() - start < (int64_t)max_ms * 1000) {
        int n = uart_read_bytes(PORT, buf, sizeof buf, pdMS_TO_TICKS(50));
        int64_t now = esp_timer_get_time();
        if (n > 0) last = now;
        else if (now - last >= (int64_t)quiet_ms * 1000) break;
        esp_task_wdt_reset();
    }
    uart_flush_input(PORT);
    drain_events(nullptr);
}

// One exchange. timeout_ms bounds the wait for a reply; once bytes are
// flowing, max_ms (if larger) lets a slow but healthy reply finish. The
// 1.5 s idle gap after data ends it either way.
static SerialResult once(const std::string &cmd, uint32_t timeout_ms, uint32_t max_ms = 0,
                         uint32_t idle_gap_ms = IDLE_GAP_MS) {
    SerialResult r;
    r.diag.tx = std::string(1, (char)SOH) + cmd;
    r.diag.baud = s_baud;
    r.diag.fmt = s_fmt;
    settle_line(QUIET_MS, 3000);   // also drops stale bytes and events from before this exchange
    int64_t t0 = esp_timer_get_time();
    uart_write_bytes(PORT, r.diag.tx.data(), r.diag.tx.size());
    uart_wait_tx_done(PORT, pdMS_TO_TICKS(500));
    int64_t tx_end = esp_timer_get_time();

    uint8_t buf[256];
    bool got_etx = false;
    int64_t deadline = t0 + (int64_t)timeout_ms * 1000;
    int64_t last_rx = 0;
    while (esp_timer_get_time() < deadline) {
        // Short read timeout: returns whatever arrived, so first_byte_ms
        // is accurate to ~20 ms and the event queue is drained often.
        int n = uart_read_bytes(PORT, buf, sizeof buf, pdMS_TO_TICKS(20));
        drain_events(&r.diag.errs);
        if (n > 0) {
            int64_t now = esp_timer_get_time();
            if (r.diag.first_byte_ms < 0) {
                r.diag.first_byte_ms = (int32_t)((now - tx_end) / 1000);
                if (max_ms > timeout_ms) deadline = t0 + (int64_t)max_ms * 1000;
            }
            last_rx = now;
            r.diag.rx_len += (uint32_t)n;
            size_t room = MAX_RESPONSE - r.raw.size();
            r.raw.append((const char *)buf, std::min<size_t>((size_t)n, room));
            if (memchr(buf, ETX, n)) { got_etx = true; break; }
            if (r.raw.size() >= MAX_RESPONSE) break;
        } else if (last_rx && esp_timer_get_time() - last_rx > (int64_t)idle_gap_ms * 1000) {
            break;
        }
        esp_task_wdt_reset();
    }
    vTaskDelay(pdMS_TO_TICKS(20));
    drain_events(&r.diag.errs);
    r.duration_ms = (uint32_t)((esp_timer_get_time() - t0) / 1000);

    r.diag.echo = rx_is_echo(r.diag.tx, r.raw);
    r.code = classify_exchange(r.diag.rx_len, r.diag.echo, got_etx, r.diag.errs);
    r.error = errcode_message(r.code);
    if (r.code == ErrCode::Ok) r.ok = true;
    else if (r.code == ErrCode::NoEtx) r.ok = r.raw.size() > 32;   // keep it; the cloud decoder decides

    s_tot_frame += r.diag.errs.frame;
    s_tot_parity += r.diag.errs.parity;
    s_tot_brk += r.diag.errs.brk;
    s_tot_ovf += r.diag.errs.fifo_ovf;
    s_tot_full += r.diag.errs.buf_full;
    return r;
}

SerialResult serial_exchange(const std::string &cmd, uint32_t timeout_ms, int attempts) {
    SerialResult r;
    for (int a = 1; a <= attempts; a++) {
        r = once(cmd, timeout_ms);
        r.diag.attempt = (uint8_t)a;
        if (r.ok) break;
        ESP_LOGW(TAG, "%s attempt %d/%d: %s (%u bytes, frame=%u parity=%u break=%u)", cmd.c_str(), a, attempts,
                 errcode_name(r.code), (unsigned)r.diag.rx_len, (unsigned)r.diag.errs.frame,
                 (unsigned)r.diag.errs.parity, (unsigned)r.diag.errs.brk);
        if (a < attempts) {
            for (int s = 0; s < a; s++) { vTaskDelay(pdMS_TO_TICKS(1000)); esp_task_wdt_reset(); }
        }
    }
    if (r.ok) ESP_LOGI(TAG, "%s -> %u bytes in %lu ms", cmd.c_str(), (unsigned)r.raw.size(), (unsigned long)r.duration_ms);
    return r;
}

namespace {
// Restores the configured line settings on every exit path of a scan.
struct RestoreLine {
    uint32_t baud;
    SerFmt fmt;
    ~RestoreLine() {
        apply_line(baud, fmt);
        uart_flush_input(PORT);
        drain_events(nullptr);
        ESP_LOGI(TAG, "scan done, UART2 restored to %s", uart_desc(baud, fmt).c_str());
    }
};
}  // namespace

std::vector<ScanEntry> serial_scan(const std::string &cmd, std::string &best_raw,
                                   const std::function<void(const std::vector<ScanEntry> &, int)> &progress) {
    RestoreLine restore{s_baud, s_fmt};
    std::vector<ScanEntry> rows;
    best_raw.clear();
    const int total = (int)(sizeof kScanBauds / sizeof kScanBauds[0]) * kSerFmtCount;
    uint32_t prev_rx = 1;   // assume the line may be busy before the first combination
    ESP_LOGI(TAG, "serial scan: %s at %d combinations", cmd.c_str(), total);
    for (uint32_t baud : kScanBauds) {
        for (SerFmt fmt : kScanFormats) {
            apply_line(baud, fmt);
            // The previous combination's reply must be completely over, or its
            // tail would be read as this combination's answer.
            settle_line(prev_rx ? SCAN_QUIET_AFTER_DATA_MS : SCAN_QUIET_MS, 20000);
            SerialResult r = once(cmd, SCAN_TIMEOUT_MS, SCAN_MAX_MS, SCAN_IDLE_GAP_MS);
            prev_rx = r.diag.rx_len;
            // A scan hit must be a whole reply: SOH first, ETX last.
            if (r.code == ErrCode::Ok && (r.raw.empty() || (uint8_t)r.raw[0] != SOH)) r.code = ErrCode::Garbled;
            ScanEntry e;
            e.baud = baud;
            e.fmt = fmt;
            e.rx_len = r.diag.rx_len;
            e.code = r.code;
            e.frame_err = r.diag.errs.frame;
            rows.push_back(e);
            if (r.code == ErrCode::Ok && best_raw.empty()) best_raw = r.raw;
            ESP_LOGI(TAG, "  %-12s %-10s %4u bytes, %u framing errors", uart_desc(baud, fmt).c_str(),
                     errcode_name(r.code), (unsigned)e.rx_len, (unsigned)e.frame_err);
            esp_task_wdt_reset();
            if (progress) progress(rows, total);
        }
    }
    return rows;
}
