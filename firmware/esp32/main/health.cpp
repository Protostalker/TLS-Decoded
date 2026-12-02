#include "health.hpp"

#include <cstdio>
#include "cJSON.h"
#include "config.hpp"
#include "esp_app_desc.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "net.hpp"
#include "polldiag.hpp"
#include "serial_poller.hpp"
#include "state.hpp"
#include "store.hpp"

static const char *TAG = "health";

const char *health_reset_reason() {
    switch (esp_reset_reason()) {
        case ESP_RST_POWERON: return "power_on";
        case ESP_RST_SW: return "software";
        case ESP_RST_PANIC: return "panic";
        case ESP_RST_INT_WDT: return "int_watchdog";
        case ESP_RST_TASK_WDT: return "task_watchdog";
        case ESP_RST_WDT: return "watchdog";
        case ESP_RST_DEEPSLEEP: return "deep_sleep";
        case ESP_RST_BROWNOUT: return "brownout";
        case ESP_RST_EXT: return "external";
        default: return "other";
    }
}

cJSON *health_heartbeat_json() {
    cJSON *h = cJSON_CreateObject();
    int64_t now = esp_timer_get_time();
    cJSON_AddStringToObject(h, "fw", esp_app_get_description()->version);
    cJSON_AddNumberToObject(h, "uptime_ms", (double)(now / 1000));
    cJSON_AddNumberToObject(h, "free_heap", esp_get_free_heap_size());
    cJSON_AddNumberToObject(h, "min_free_heap", esp_get_minimum_free_heap_size());
    cJSON_AddNumberToObject(h, "largest_block", heap_caps_get_largest_free_block(MALLOC_CAP_8BIT));
    cJSON_AddNumberToObject(h, "buffer_depth", store_pending());
    cJSON_AddNumberToObject(h, "buffer_dropped", store_dropped());
    cJSON_AddNumberToObject(h, "buffer_corrupt", store_corrupt());
    cJSON_AddStringToObject(h, "net", net_iface_name());
    {
        EthInfo e = net_eth_info();
        cJSON *eo = cJSON_AddObjectToObject(h, "eth");
        cJSON_AddStringToObject(eo, "state", e.state.c_str());
        cJSON_AddBoolToObject(eo, "started", e.started);
        cJSON_AddStringToObject(eo, "ip_mode", e.mode.c_str());
        if (!e.ip_source.empty()) cJSON_AddStringToObject(eo, "ip_source", e.ip_source.c_str());
        if (e.phy_id) { char b[12]; snprintf(b, sizeof b, "0x%08lX", (unsigned long)e.phy_id); cJSON_AddStringToObject(eo, "phy_id", b); }
        cJSON_AddNumberToObject(eo, "phy_addr", e.phy_addr);
        cJSON_AddNumberToObject(eo, "start_attempts", e.attempts);
        cJSON_AddNumberToObject(eo, "restarts", e.restarts);
        if (e.parks) cJSON_AddNumberToObject(eo, "no_traffic_parks", e.parks);
        if (e.traffic_restarts) cJSON_AddNumberToObject(eo, "no_traffic_restarts", e.traffic_restarts);
        if (!e.err.empty()) cJSON_AddStringToObject(eo, "error", e.err.c_str());
        if (e.trial) cJSON_AddBoolToObject(eo, "ip_trial", true);
        if (!e.reverted.empty()) cJSON_AddStringToObject(eo, "ip_reverted", e.reverted.c_str());
    }
    cJSON_AddBoolToObject(h, "eth_link", g_rt.eth_link);
    cJSON_AddStringToObject(h, "ip", rt_ip().c_str());
    if (g_rt.wifi_rssi) cJSON_AddNumberToObject(h, "rssi", g_rt.wifi_rssi);
    cJSON_AddStringToObject(h, "mac", rt_mac().c_str());
    cJSON_AddStringToObject(h, "reset_reason", health_reset_reason());
    cJSON_AddBoolToObject(h, "time_synced", g_rt.time_synced);
    cJSON_AddStringToObject(h, "time_source", g_rt.time_from_server ? "server" : g_rt.time_synced ? "sntp" : "none");
    cJSON_AddNumberToObject(h, "polls_ok", g_rt.polls_ok);
    cJSON_AddNumberToObject(h, "polls_fail", g_rt.polls_fail);
    cJSON_AddNumberToObject(h, "uploads_ok", g_rt.uploads_ok);
    cJSON_AddNumberToObject(h, "uploads_fail", g_rt.uploads_fail);
    int64_t s = g_rt.last_serial_ok_us;
    if (s) cJSON_AddNumberToObject(h, "last_serial_ok_age_s", (double)((now - s) / 1000000));
    int64_t u = g_rt.last_upload_ok_us;
    if (u) cJSON_AddNumberToObject(h, "last_upload_ok_age_s", (double)((now - u) / 1000000));
    cJSON_AddBoolToObject(h, "setup_mode", g_rt.setup_mode);
    // serial diagnostics (0.2.0)
    cJSON_AddStringToObject(h, "uart", uart_desc(serial_baud(), serial_format()).c_str());
    cJSON_AddItemToObject(h, "uart_errs", pd_uart_errs_json(serial_uart_totals()));
    const char *ec = pd_last_error_code();
    if (ec[0]) cJSON_AddStringToObject(h, "last_error_code", ec);
    cJSON_AddBoolToObject(h, "local_actions", cfg_get().local_actions);
    if (pd_scan_busy()) cJSON_AddBoolToObject(h, "scan_running", true);
    std::string e = rt_error();
    if (!e.empty()) cJSON_AddStringToObject(h, "last_error", e.c_str());
    return h;
}

// Soft watchdog for the failure modes the hardware watchdogs don't catch:
// a wedged network stack (no successful upload for 12 h while we think we
// have a link) and slow heap exhaustion.
static void health_task(void *) {
    int low_heap_minutes = 0;
    for (;;) {
        vTaskDelay(pdMS_TO_TICKS(60 * 1000));
        int64_t now = esp_timer_get_time();
        int64_t last = g_rt.last_upload_ok_us;
        Config c = cfg_get();
        if (c.cloud_configured() && g_rt.net_up() && now > 12LL * 3600 * 1000000 &&
            (last == 0 || now - last > 12LL * 3600 * 1000000)) {
            ESP_LOGE(TAG, "No successful upload for 12 h despite a link; restarting");
            esp_restart();
        }
        if (esp_get_free_heap_size() < 20 * 1024) {
            if (++low_heap_minutes >= 5) { ESP_LOGE(TAG, "Heap below 20 KB for 5 min; restarting"); esp_restart(); }
        } else {
            low_heap_minutes = 0;
        }
    }
}

void health_start() { xTaskCreate(health_task, "health", 3072, nullptr, 2, nullptr); }
