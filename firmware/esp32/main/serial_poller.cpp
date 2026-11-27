#include "serial_poller.hpp"

#include <cstring>
#include "driver/uart.h"
#include "esp_log.h"
#include "esp_task_wdt.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "sdkconfig.h"

static const char *TAG = "serial";
static constexpr uart_port_t PORT = UART_NUM_2;
static constexpr uint8_t SOH = 0x01, ETX = 0x03;
static constexpr size_t MAX_RESPONSE = 3800;   // fits one ring-buffer record
static constexpr uint32_t IDLE_GAP_MS = 1500;  // silence after data = done (no ETX)

void serial_init(uint32_t baud) {
    uart_config_t c = {};
    c.baud_rate = (int)baud;
    c.data_bits = UART_DATA_8_BITS;
    c.parity = UART_PARITY_DISABLE;
    c.stop_bits = UART_STOP_BITS_1;
    c.flow_ctrl = UART_HW_FLOWCTRL_DISABLE;
    c.source_clk = UART_SCLK_DEFAULT;
    ESP_ERROR_CHECK(uart_driver_install(PORT, 8192, 0, 0, nullptr, 0));
    ESP_ERROR_CHECK(uart_param_config(PORT, &c));
    ESP_ERROR_CHECK(uart_set_pin(PORT, CONFIG_TLS_EDGE_UART_TX_GPIO, CONFIG_TLS_EDGE_UART_RX_GPIO,
                                 UART_PIN_NO_CHANGE, UART_PIN_NO_CHANGE));
    ESP_LOGI(TAG, "UART2 %lu-8-N-1, RX=GPIO%d TX=GPIO%d", (unsigned long)baud,
             CONFIG_TLS_EDGE_UART_RX_GPIO, CONFIG_TLS_EDGE_UART_TX_GPIO);
}

void serial_set_baud(uint32_t baud) { uart_set_baudrate(PORT, baud); }

static SerialResult once(const std::string &cmd, uint32_t timeout_ms) {
    SerialResult r;
    int64_t t0 = esp_timer_get_time();
    uart_flush_input(PORT);
    uint8_t soh = SOH;
    uart_write_bytes(PORT, (const char *)&soh, 1);
    uart_write_bytes(PORT, cmd.data(), cmd.size());
    uart_wait_tx_done(PORT, pdMS_TO_TICKS(500));

    uint8_t buf[256];
    bool got_etx = false;
    int64_t deadline = t0 + (int64_t)timeout_ms * 1000;
    int64_t last_rx = 0;
    while (esp_timer_get_time() < deadline) {
        int n = uart_read_bytes(PORT, buf, sizeof buf, pdMS_TO_TICKS(100));
        if (n > 0) {
            last_rx = esp_timer_get_time();
            size_t room = MAX_RESPONSE - r.raw.size();
            r.raw.append((const char *)buf, std::min<size_t>((size_t)n, room));
            if (memchr(buf, ETX, n)) { got_etx = true; break; }
            if (r.raw.size() >= MAX_RESPONSE) break;
        } else if (last_rx && esp_timer_get_time() - last_rx > (int64_t)IDLE_GAP_MS * 1000) {
            break;
        }
        esp_task_wdt_reset();
    }
    r.duration_ms = (uint32_t)((esp_timer_get_time() - t0) / 1000);
    if (r.raw.empty()) {
        r.error = "no response (check null-modem wiring: swap pins 2/3; baud 9600-8-N-1; console port)";
    } else if (!got_etx) {
        r.error = "response ended without ETX (partial or truncated)";
        r.ok = r.raw.size() > 32;   // keep it; the cloud decoder decides
    } else {
        r.ok = true;
    }
    return r;
}

SerialResult serial_exchange(const std::string &cmd, uint32_t timeout_ms, int attempts) {
    SerialResult r;
    for (int a = 1; a <= attempts; a++) {
        r = once(cmd, timeout_ms);
        if (r.ok) break;
        ESP_LOGW(TAG, "%s attempt %d/%d: %s", cmd.c_str(), a, attempts, r.error.c_str());
        vTaskDelay(pdMS_TO_TICKS(1000 * a));
    }
    if (r.ok) ESP_LOGI(TAG, "%s -> %u bytes in %lu ms", cmd.c_str(), (unsigned)r.raw.size(), (unsigned long)r.duration_ms);
    return r;
}
