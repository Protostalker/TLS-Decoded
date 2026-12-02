#include "uplink.hpp"

#include <sys/time.h>
#include <cstring>
#include <algorithm>
#include <ctime>
#include "cJSON.h"
#include "config.hpp"
#include "esp_app_desc.h"
#include "esp_log.h"
#include "esp_system.h"
#include "esp_task_wdt.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "health.hpp"
#include "http_util.hpp"
#include "mbedtls/base64.h"
#include "net.hpp"
#include "ota.hpp"
#include "polldiag.hpp"
#include "state.hpp"
#include "store.hpp"

static const char *TAG = "uplink";
static constexpr size_t kBatchMax = 8;
static constexpr size_t kBatchBytes = 10 * 1024;

static size_t s_batch_limit = kBatchMax;   // shrinks to 1 after a 4xx on a batch

static std::string b64(const std::string &in) {
    size_t olen = 0;
    mbedtls_base64_encode(nullptr, 0, &olen, (const unsigned char *)in.data(), in.size());
    std::string out(olen, '\0');
    if (mbedtls_base64_encode((unsigned char *)out.data(), olen, &olen, (const unsigned char *)in.data(), in.size()) != 0)
        return "";
    out.resize(olen);
    return out;
}

// 0.2.0 diagnostics: facts only (bytes, counters, timings). The cloud and
// the UI interpret them. 0.1.0 clouds ignore the extra fields.
static void add_diag(cJSON *o, const Reading &r) {
    cJSON_AddStringToObject(o, "error_code", errcode_name(r.code));
    cJSON *d = cJSON_AddObjectToObject(o, "diag");
    cJSON_AddStringToObject(d, "tx_hex", to_hex(r.diag.tx).c_str());
    cJSON_AddNumberToObject(d, "rx_len", r.diag.rx_len);
    cJSON_AddStringToObject(d, "rx_head_hex", to_hex(r.raw, 64).c_str());
    cJSON_AddNumberToObject(d, "first_byte_ms", r.diag.first_byte_ms);
    cJSON_AddNumberToObject(d, "frame_err", r.diag.errs.frame);
    cJSON_AddNumberToObject(d, "parity_err", r.diag.errs.parity);
    cJSON_AddNumberToObject(d, "break_cnt", r.diag.errs.brk);
    cJSON_AddNumberToObject(d, "fifo_ovf", r.diag.errs.fifo_ovf);
    cJSON_AddNumberToObject(d, "buf_full", r.diag.errs.buf_full);
    cJSON_AddBoolToObject(d, "echo", r.diag.echo);
    cJSON_AddStringToObject(d, "uart", uart_desc(r.diag.baud, r.diag.fmt).c_str());
    cJSON_AddNumberToObject(d, "attempt", r.diag.attempt);
    if (!r.scan.empty()) {
        cJSON *a = cJSON_AddArrayToObject(d, "scan");
        for (auto &e : r.scan) {
            cJSON *x = cJSON_CreateObject();
            cJSON_AddStringToObject(x, "uart", uart_desc(e.baud, e.fmt).c_str());
            cJSON_AddNumberToObject(x, "baud", e.baud);
            cJSON_AddStringToObject(x, "format", serfmt_name(e.fmt));
            cJSON_AddNumberToObject(x, "rx_len", e.rx_len);
            cJSON_AddStringToObject(x, "error_code", errcode_name(e.code));
            cJSON_AddNumberToObject(x, "frame_err", e.frame_err);
            cJSON_AddItemToArray(a, x);
        }
        int best = scan_best(r.scan);
        if (best >= 0) {
            cJSON_AddStringToObject(d, "best", uart_desc(r.scan[best].baud, r.scan[best].fmt).c_str());
            cJSON_AddNumberToObject(d, "best_baud", r.scan[best].baud);
            cJSON_AddStringToObject(d, "best_format", serfmt_name(r.scan[best].fmt));
        } else {
            cJSON_AddNullToObject(d, "best");
        }
    }
}

enum class UpResult { Ok, Transient, AuthFail, Rejected };

static UpResult upload_once(const Config &c, size_t *sent_out) {
    auto items = store_peek(s_batch_limit, kBatchBytes);
    std::vector<Reading> recs;
    std::vector<RbItem> valid;
    for (auto &it : items) {
        Reading r;
        if (reading_decode(it.payload.data(), it.payload.size(), r)) { recs.push_back(std::move(r)); valid.push_back(it); }
        else store_ack(it);   // undecodable record: drop it rather than wedge the queue
    }

    cJSON *root = cJSON_CreateObject();
    cJSON_AddNumberToObject(root, "boot", g_rt.boot_count);
    cJSON_AddNumberToObject(root, "uptime_ms", (double)(esp_timer_get_time() / 1000));
    cJSON_AddStringToObject(root, "fw_version", esp_app_get_description()->version);
    cJSON_AddNumberToObject(root, "config_version", c.config_version);
    cJSON *hb = health_heartbeat_json();
    ota_add_report(hb);
    cJSON_AddItemToObject(root, "heartbeat", hb);
    cJSON *arr = cJSON_AddArrayToObject(root, "readings");
    for (auto &r : recs) {
        cJSON *o = cJSON_CreateObject();
        cJSON_AddNumberToObject(o, "boot", r.boot);
        cJSON_AddNumberToObject(o, "seq", r.seq);
        if (r.ts) cJSON_AddNumberToObject(o, "ts", (double)r.ts);
        cJSON_AddNumberToObject(o, "uptime_ms", (double)r.uptime_ms);
        cJSON_AddStringToObject(o, "cmd", r.cmd.c_str());
        cJSON_AddBoolToObject(o, "ok", r.ok);
        if (!r.raw.empty()) cJSON_AddStringToObject(o, "raw_b64", b64(r.raw).c_str());
        if (!r.error.empty()) cJSON_AddStringToObject(o, "error", r.error.c_str());
        cJSON_AddNumberToObject(o, "duration_ms", r.duration_ms);
        if (r.has_diag) add_diag(o, r);
        cJSON_AddItemToArray(arr, o);
    }
    char *json = cJSON_PrintUnformatted(root);
    cJSON_Delete(root);
    if (!json) return UpResult::Transient;
    std::string body(json);
    cJSON_free(json);

    std::string url = c.cloud_url + "/ingest/device/" + c.device_id;
    HttpResult hr = http_request("POST", url, device_headers(), body);
    *sent_out = recs.size();

    if (hr.status == 401 || hr.status == 403) {
        rt_set_error("cloud rejected device credentials (HTTP " + std::to_string(hr.status) + "): re-enter token");
        return UpResult::AuthFail;
    }
    if (hr.status >= 400 && hr.status < 500) {
        rt_set_error("cloud rejected upload: HTTP " + std::to_string(hr.status) + " " + hr.body.substr(0, 80));
        if (valid.size() > 1) { s_batch_limit = 1; return UpResult::Transient; }   // find the bad one
        for (auto &it : valid) store_ack(it);   // a single bad record: drop it, don't retry forever
        return UpResult::Rejected;
    }
    if (hr.status < 200 || hr.status >= 300) {
        rt_set_error(hr.status < 0 ? "upload failed: " + hr.error : "upload failed: HTTP " + std::to_string(hr.status));
        return UpResult::Transient;
    }

    cJSON *resp = cJSON_Parse(hr.body.c_str());
    if (!resp) return UpResult::Transient;
    const cJSON *acked = cJSON_GetObjectItemCaseSensitive(resp, "acked");
    const cJSON *a;
    cJSON_ArrayForEach(a, acked) {
        const cJSON *ab = cJSON_GetObjectItemCaseSensitive(a, "boot");
        const cJSON *as = cJSON_GetObjectItemCaseSensitive(a, "seq");
        if (!cJSON_IsNumber(ab) || !cJSON_IsNumber(as)) continue;
        for (size_t i = 0; i < recs.size(); i++)
            if (recs[i].boot == (uint32_t)ab->valuedouble && recs[i].seq == (uint32_t)as->valuedouble) store_ack(valid[i]);
    }
    const cJSON *st = cJSON_GetObjectItemCaseSensitive(resp, "server_time");
    if (cJSON_IsNumber(st) && !g_rt.time_synced && st->valuedouble > 1.6e9) {
        // SNTP not working yet (UDP 123 blocked?): borrow the server's clock.
        struct timeval tv = {(time_t)st->valuedouble, 0};
        settimeofday(&tv, nullptr);
        g_rt.time_synced = true;
        g_rt.time_from_server = true;
        ESP_LOGI(TAG, "Clock set from server time");
    }
    const cJSON *cv = cJSON_GetObjectItemCaseSensitive(resp, "config_version");
    const cJSON *cfgj = cJSON_GetObjectItemCaseSensitive(resp, "config");
    if (cJSON_IsObject(cfgj) && cJSON_IsNumber(cv)) {
        // Baud/format changes are applied by the poll task before its next
        // exchange (it owns the UART).
        if (cfg_apply_cloud(cfgj, cv->valueint)) net_config_changed();
    }
    const cJSON *act;
    cJSON_ArrayForEach(act, cJSON_GetObjectItemCaseSensitive(resp, "actions")) {
        if (!cJSON_IsString(act)) continue;
        if (strcmp(act->valuestring, "ota_check") == 0) g_rt.req_ota_check = true;
        if (strcmp(act->valuestring, "reboot") == 0) g_rt.req_reboot = true;
        if (strcmp(act->valuestring, "poll_now") == 0 && !pd_request_poll())
            ESP_LOGI(TAG, "poll_now from cloud ignored (a poll was requested < 10 s ago)");
        if (strcmp(act->valuestring, "serial_scan") == 0 && !pd_request_scan())
            ESP_LOGI(TAG, "serial_scan from cloud ignored (one is already queued or running)");
    }
    cJSON_Delete(resp);
    ota_report_delivered();
    s_batch_limit = kBatchMax;
    return UpResult::Ok;
}

static void uplink_task(void *) {
    esp_task_wdt_add(nullptr);
    int backoff_s = 0;
    int64_t last_ota_check = 0;
    const int64_t boot = esp_timer_get_time();
    for (;;) {
        Config c = cfg_get();
        uint32_t wait_s = backoff_s ? (uint32_t)backoff_s : c.upload_interval_s;
        // Wake early for new data / requests; feed the watchdog meanwhile.
        for (uint32_t waited = 0; waited < wait_s; waited++) {
            if (ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(1000)) && !backoff_s) break;
            esp_task_wdt_reset();
            if (g_rt.req_upload_now.exchange(false) || g_rt.req_ota_check || g_rt.req_reboot) break;
        }
        esp_task_wdt_reset();
        c = cfg_get();
        if (!c.cloud_configured() || !g_rt.net_up()) continue;

        // Drain the buffer in batches; at least one call per cycle (heartbeat).
        bool ok_any = false;
        for (int batch = 0; batch < 12; batch++) {
            size_t sent = 0;
            UpResult r = upload_once(c, &sent);
            esp_task_wdt_reset();
            if (r == UpResult::Ok || r == UpResult::Rejected) {
                ok_any = ok_any || r == UpResult::Ok;
                backoff_s = 0;
                if (r == UpResult::Ok) {
                    g_rt.uploads_ok++;
                    g_rt.last_upload_ok_us = esp_timer_get_time();
                    g_rt.upload_ok_since_boot = true;
                }
                if (store_pending() == 0 || sent == 0) break;
                continue;
            }
            g_rt.uploads_fail++;
            if (r == UpResult::AuthFail) backoff_s = 300;
            else backoff_s = backoff_s ? std::min(backoff_s * 2, 300) : 5;
            ESP_LOGW(TAG, "upload failed, retry in %ds (%u buffered)", backoff_s, (unsigned)store_pending());
            break;
        }

        // Firmware check: shortly after boot, then every ota_check_interval_s.
        int64_t now = esp_timer_get_time();
        bool due = (now - boot > 120 * 1000000LL && last_ota_check == 0) ||
                   (last_ota_check && now - last_ota_check > (int64_t)c.ota_check_interval_s * 1000000LL);
        bool forced = ok_any && g_rt.req_ota_check.exchange(false);
        if (ok_any && (forced || due) && !ota_pending_verify()) {
            last_ota_check = now;
            std::string err;
            if (!ota_check_and_apply(err, forced) && !err.empty()) rt_set_error("OTA: " + err);
        }

        if (g_rt.req_reboot && ok_any) {
            ESP_LOGW(TAG, "Reboot requested by the cloud");
            vTaskDelay(pdMS_TO_TICKS(500));
            esp_restart();
        }
    }
}

void uplink_start() {
    xTaskCreate(uplink_task, "uplink", 8192, nullptr, 4, &g_rt.uplink_task);
}
