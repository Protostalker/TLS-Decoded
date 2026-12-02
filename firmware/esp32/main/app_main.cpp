// TLS-Decoded edge device: polls a Veeder-Root TLS console over serial and
// uploads the raw responses to the TLS-Decoded cloud. Firmware stays dumb
// on purpose: all decoding happens server-side (cloud-api tls_decode.py).
//
//   poll task   : every poll_interval_s, send each configured I-report,
//                 store the raw response in the flash ring buffer
//   uplink task : POST buffered readings + heartbeat, apply cloud config,
//                 check for firmware updates
//   net task    : Ethernet primary, WiFi backup, setup hotspot
//   console     : USB serial setup commands (type "help")
//   webui       : LAN status page (read-only, plus Poll now / Serial scan when
//                 local_actions is on), setup form on the hotspot
#include <sys/time.h>
#include <ctime>
#include <algorithm>
#include <mutex>
#include "config.hpp"
#include "console.hpp"
#include "esp_app_desc.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_random.h"
#include "esp_task_wdt.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "health.hpp"
#include "net.hpp"
#include "polldiag.hpp"
#include "nvs_flash.h"
#include "ota.hpp"
#include "serial_poller.hpp"
#include "state.hpp"
#include "store.hpp"
#include "uplink.hpp"
#include "webui.hpp"

static const char *TAG = "main";

Runtime g_rt;
static std::mutex s_str_mu;
static std::string s_ip, s_err;

void rt_set_ip(const std::string &ip) { std::lock_guard<std::mutex> l(s_str_mu); s_ip = ip; }
std::string rt_ip() { std::lock_guard<std::mutex> l(s_str_mu); return s_ip; }
void rt_set_error(const std::string &e) {
    ESP_LOGW(TAG, "%s", e.c_str());
    std::lock_guard<std::mutex> l(s_str_mu);
    s_err = e;
}
std::string rt_error() { std::lock_guard<std::mutex> l(s_str_mu); return s_err; }
std::string rt_mac() {
    uint8_t m[6];
    esp_read_mac(m, ESP_MAC_ETH);
    char b[18];
    snprintf(b, sizeof b, "%02X:%02X:%02X:%02X:%02X:%02X", m[0], m[1], m[2], m[3], m[4], m[5]);
    return b;
}
void rt_kick_uplink() { if (g_rt.uplink_task) xTaskNotifyGive(g_rt.uplink_task); }

static int64_t unix_now() {
    struct timeval tv;
    gettimeofday(&tv, nullptr);
    return tv.tv_sec;
}

static Reading make_reading(const std::string &cmd, const SerialResult &s) {
    Reading r;
    r.boot = g_rt.boot_count;
    r.seq = ++g_rt.seq;
    r.ts = g_rt.time_synced ? unix_now() : 0;
    r.uptime_ms = esp_timer_get_time() / 1000;
    r.duration_ms = (uint16_t)std::min<uint32_t>(s.duration_ms, 65535);
    r.ok = s.ok;
    r.cmd = cmd;
    r.error = s.error;
    r.raw = s.raw;
    r.has_diag = true;
    r.code = s.code;
    r.diag = s.diag;
    return r;
}

// requested = triggered by Poll now (LAN page, console or cloud): upload
// right away so the result shows up within seconds.
static void poll_once(bool requested) {
    Config c = cfg_get();
    serial_configure(c.serial_baud, c.serial_format);   // picks up cloud/console changes
    for (auto &cmd : c.commands) {
        SerialResult s = serial_exchange(cmd, c.serial_timeout_ms);
        Reading r = make_reading(cmd, s);
        if (!store_append(r)) rt_set_error("could not write reading to flash buffer");
        pd_record_poll(r);
        if (s.ok) {
            g_rt.polls_ok++;
            g_rt.last_serial_ok_us = esp_timer_get_time();
            if (!g_rt.serial_ok_since_boot.exchange(true) && nvs_get_u32_or("ser_ever", 0) == 0)
                nvs_set_u32_now("ser_ever", 1);   // from now on, OTA self-test requires a serial read
        } else {
            g_rt.polls_fail++;
            rt_set_error(std::string("console: ") + errcode_name(s.code) + ": " + s.error);
        }
        esp_task_wdt_reset();
    }
    if (requested) g_rt.req_upload_now = true;
    rt_kick_uplink();
}

// Serial scan (diagnostic): the first configured command at every baud x
// format. Runs in the poll task, so scheduled polls pause meanwhile, and
// never changes settings on its own (the admin applies a result from the
// cloud). The result is uploaded as a reading with cmd "scan".
static void run_scan() {
    Config c = cfg_get();
    serial_configure(c.serial_baud, c.serial_format);
    const std::string cmd = c.commands.empty() ? std::string("I20100") : c.commands[0];
    int64_t t0 = esp_timer_get_time();
    std::string best_raw;
    std::vector<ScanEntry> rows = serial_scan(cmd, best_raw, pd_scan_progress);
    int best = scan_best(rows);

    SerialResult s;
    s.duration_ms = (uint32_t)((esp_timer_get_time() - t0) / 1000);
    s.ok = best >= 0;
    s.raw = best_raw;
    s.code = best >= 0 ? ErrCode::Ok : ErrCode::NoData;
    s.error = best >= 0 ? "" : "Serial scan: no baud/format got a clean reply";
    s.diag.tx = std::string(1, '\x01') + cmd;
    s.diag.baud = best >= 0 ? rows[best].baud : c.serial_baud;
    s.diag.fmt = best >= 0 ? rows[best].fmt : c.serial_format;
    s.diag.rx_len = (uint32_t)best_raw.size();
    s.diag.attempt = 1;
    Reading r = make_reading("scan", s);
    r.scan = rows;
    if (!store_append(r)) rt_set_error("could not write scan result to flash buffer");
    pd_scan_finished(rows, best);
    ESP_LOGI(TAG, "Serial scan finished: %s", best >= 0 ? uart_desc(rows[best].baud, rows[best].fmt).c_str() : "no clean reply");
    g_rt.req_upload_now = true;
    rt_kick_uplink();
}

static void poll_task(void *) {
    esp_task_wdt_add(nullptr);
    vTaskDelay(pdMS_TO_TICKS(5000));   // first poll soon after boot (helps the OTA self-test)
    bool requested = false;
    for (;;) {
        if (pd_take_scan_request()) run_scan();
        else poll_once(requested);
        requested = false;
        // Sleep until the next slot. With a synced clock, align to wall-clock
        // multiples of the interval (same idea as the PC poller's aligned
        // polls), so readings from different stations line up.
        Config c = cfg_get();
        int64_t interval = c.poll_interval_s;
        int64_t wait = interval;
        if (g_rt.time_synced) {
            int64_t now = unix_now();
            wait = interval - (now % interval);
            if (wait < 10) wait += interval;
        }
        for (int64_t i = 0; i < wait * 4; i++) {
            vTaskDelay(pdMS_TO_TICKS(250));
            esp_task_wdt_reset();
            if (g_rt.req_poll_now.exchange(false)) { requested = true; break; }
            if (pd_scan_queued()) break;
        }
    }
}

static void quick_boot_clear(void *) {
    vTaskDelay(pdMS_TO_TICKS(10000));
    nvs_set_u32_now("qboot", 0);
    vTaskDelete(nullptr);
}

extern "C" void app_main(void) {
    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        nvs_flash_erase();
        err = nvs_flash_init();
    }
    ESP_ERROR_CHECK(err);

    // Boot counter, part of every reading's (boot, seq) idempotency key in
    // the cloud. If NVS was ever wiped, restarting at 1 would collide with
    // keys the cloud already has and new readings would be discarded as
    // duplicates, so a fresh NVS starts from a random base instead.
    uint32_t prev_boot = nvs_get_u32_or("boot", 0);
    if (prev_boot == 0) prev_boot = 1000000u + (esp_random() % 1000000000u);
    g_rt.boot_count = prev_boot + 1;
    nvs_set_u32_now("boot", g_rt.boot_count);
    // Three power cycles within 10 s each = force the setup hotspot
    // (the WT32-ETH01 has no usable button).
    uint32_t qboot = nvs_get_u32_or("qboot", 0) + 1;
    nvs_set_u32_now("qboot", qboot);
    xTaskCreate(quick_boot_clear, "qboot", 2048, nullptr, 1, nullptr);

    ESP_LOGI(TAG, "TLS-Decoded edge %s, boot #%u, reset: %s", esp_app_get_description()->version,
             (unsigned)g_rt.boot_count, health_reset_reason());

    cfg_init();
    store_init();
    ota_boot_checks();
    serial_init(cfg_get().serial_baud, cfg_get().serial_format);
    net_init();
    webui_start();
    console_start();
    health_start();
    xTaskCreate(poll_task, "poll", 6144, nullptr, 5, &g_rt.poll_task);
    uplink_start();

    if (qboot >= 3) {
        nvs_set_u32_now("qboot", 0);
        net_enter_setup("3 quick power cycles");
    } else if (!cfg_get().cloud_configured()) {
        net_enter_setup("cloud not configured yet");
    }
}
