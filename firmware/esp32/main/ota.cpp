#include "ota.hpp"

#include <algorithm>
#include <cstring>
#include "cJSON.h"
#include "config.hpp"
#include "esp_app_desc.h"
#include "esp_https_ota.h"
#include "esp_log.h"
#include "esp_ota_ops.h"
#include "esp_partition.h"
#include "esp_system.h"
#include "esp_task_wdt.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "http_util.hpp"
#include "mbedtls/sha256.h"
#include "sdkconfig.h"
#include "state.hpp"

static const char *TAG = "ota";
static bool s_pending_verify = false;

// NVS (namespace "rt"):
//   ota_from / ota_to : set just before rebooting into a new image
//   ota_res / ota_err : result to report in the next heartbeat(s)
static void set_result(const std::string &res, const std::string &from, const std::string &to, const std::string &err) {
    nvs_set_str_now("ota_res", res);
    nvs_set_str_now("ota_rfrom", from);
    nvs_set_str_now("ota_rto", to);
    nvs_set_str_now("ota_err", err);
}

bool ota_pending_verify() { return s_pending_verify; }

static void selftest_task(void *) {
    const int64_t t0 = esp_timer_get_time();
    const bool need_serial = nvs_get_u32_or("ser_ever", 0) != 0;
    ESP_LOGW(TAG, "New firmware pending verification: need network + upload%s within %ds",
             need_serial ? " + serial read" : "", CONFIG_TLS_EDGE_SELFTEST_DEADLINE_S);
    for (;;) {
        vTaskDelay(pdMS_TO_TICKS(2000));
        bool passed = g_rt.net_up() && g_rt.upload_ok_since_boot && (!need_serial || g_rt.serial_ok_since_boot);
#if CONFIG_TLS_EDGE_TEST_NEVER_VALIDATE
        passed = false;   // rollback test build
#endif
        if (passed) {
            esp_ota_mark_app_valid_cancel_rollback();
            s_pending_verify = false;
            std::string from = nvs_get_str_or("ota_from", "");
            set_result("updated", from, esp_app_get_description()->version, "");
            nvs_set_str_now("ota_to", "");
            ESP_LOGI(TAG, "Self-test passed; firmware %s marked valid", esp_app_get_description()->version);
            vTaskDelete(nullptr);
        }
        if (esp_timer_get_time() - t0 > (int64_t)CONFIG_TLS_EDGE_SELFTEST_DEADLINE_S * 1000000LL) {
            // Result is recorded by the old image on its next boot (running != ota_to).
            nvs_set_str_now("ota_err", "self-test failed: net/upload/serial not all OK in time");
            ESP_LOGE(TAG, "Self-test failed (net=%d upload=%d serial=%d); rolling back",
                     (int)g_rt.net_up(), (int)g_rt.upload_ok_since_boot.load(), (int)g_rt.serial_ok_since_boot.load());
            esp_ota_mark_app_invalid_rollback_and_reboot();
        }
    }
}

void ota_boot_checks() {
    const esp_partition_t *running = esp_ota_get_running_partition();
    esp_ota_img_states_t st;
    const char *ver = esp_app_get_description()->version;
    std::string to = nvs_get_str_or("ota_to", "");
    std::string from = nvs_get_str_or("ota_from", "");
    bool pending = esp_ota_get_state_partition(running, &st) == ESP_OK && st == ESP_OTA_IMG_PENDING_VERIFY;
    ESP_LOGI(TAG, "Running %s from %s%s", ver, running->label, pending ? " (pending verify)" : "");

    if (!to.empty()) {
        if (to == ver) {
            if (!pending) {   // valid already (e.g. rollback disabled)
                set_result("updated", from, to, "");
                nvs_set_str_now("ota_to", "");
            }
        } else {
            // We expected to be running `to` but we're not: the bootloader
            // rolled back (crash, watchdog, or failed self-test).
            std::string err = nvs_get_str_or("ota_err", "");
            set_result("rolled_back", from, to, err.empty() ? "new image did not validate (crash/watchdog/self-test)" : err);
            nvs_set_str_now("ota_to", "");
            nvs_set_str_now("ota_bad", to);   // don't retry it on every scheduled check
            ESP_LOGW(TAG, "Previous update to %s was rolled back", to.c_str());
        }
    }
    if (pending) {
        s_pending_verify = true;
        xTaskCreate(selftest_task, "selftest", 3072, nullptr, 3, nullptr);
    }
}

void ota_add_report(cJSON *hb) {
    std::string res = nvs_get_str_or("ota_res", "");
    if (res.empty()) {
        if (s_pending_verify) {
            cJSON *o = cJSON_AddObjectToObject(hb, "ota");
            cJSON_AddStringToObject(o, "result", "pending_verify");
            cJSON_AddStringToObject(o, "to", esp_app_get_description()->version);
        }
        return;
    }
    cJSON *o = cJSON_AddObjectToObject(hb, "ota");
    cJSON_AddStringToObject(o, "result", res.c_str());
    cJSON_AddStringToObject(o, "from", nvs_get_str_or("ota_rfrom", "").c_str());
    cJSON_AddStringToObject(o, "to", nvs_get_str_or("ota_rto", "").c_str());
    std::string err = nvs_get_str_or("ota_err", "");
    if (!err.empty()) cJSON_AddStringToObject(o, "error", err.c_str());
}

void ota_report_delivered() {
    if (!nvs_get_str_or("ota_res", "").empty()) {
        nvs_set_str_now("ota_res", "");
        nvs_set_str_now("ota_err", "");
    }
}

static esp_err_t add_auth_headers(esp_http_client_handle_t h) {
    for (auto &kv : device_headers()) esp_http_client_set_header(h, kv.first.c_str(), kv.second.c_str());
    return ESP_OK;
}

static bool partition_sha_matches(const esp_partition_t *p, size_t size, const std::string &expect_hex) {
    mbedtls_sha256_context ctx;
    mbedtls_sha256_init(&ctx);
    mbedtls_sha256_starts(&ctx, 0);
    std::string buf(4096, '\0');
    for (size_t off = 0; off < size; off += buf.size()) {
        size_t n = std::min(buf.size(), size - off);
        if (esp_partition_read(p, off, buf.data(), n) != ESP_OK) { mbedtls_sha256_free(&ctx); return false; }
        mbedtls_sha256_update(&ctx, (const unsigned char *)buf.data(), n);
        esp_task_wdt_reset();
    }
    unsigned char out[32];
    mbedtls_sha256_finish(&ctx, out);
    mbedtls_sha256_free(&ctx);
    char hex[65];
    for (int i = 0; i < 32; i++) snprintf(hex + i * 2, 3, "%02x", out[i]);
    return strcasecmp(hex, expect_hex.c_str()) == 0;
}

bool ota_check_and_apply(std::string &err, bool forced) {
    Config c = cfg_get();
    const char *cur = esp_app_get_description()->version;
    HttpResult r = http_request("GET", c.cloud_url + "/ingest/firmware/latest?version=" + cur, device_headers(), "");
    if (r.status != 200) { err = r.status < 0 ? r.error : "latest: HTTP " + std::to_string(r.status); return false; }
    cJSON *j = cJSON_Parse(r.body.c_str());
    if (!j) { err = "latest: bad JSON"; return false; }
    bool update = cJSON_IsTrue(cJSON_GetObjectItemCaseSensitive(j, "update"));
    const cJSON *jv = cJSON_GetObjectItemCaseSensitive(j, "version");
    const cJSON *ju = cJSON_GetObjectItemCaseSensitive(j, "url");
    const cJSON *js = cJSON_GetObjectItemCaseSensitive(j, "sha256");
    const cJSON *jz = cJSON_GetObjectItemCaseSensitive(j, "size");
    if (!update || !cJSON_IsString(jv) || !cJSON_IsString(ju) || !cJSON_IsString(js) || !cJSON_IsNumber(jz)) {
        cJSON_Delete(j);
        ESP_LOGI(TAG, "Firmware %s is current", cur);
        return false;
    }
    std::string ver = jv->valuestring, url = ju->valuestring, sha = js->valuestring;
    size_t size = (size_t)jz->valuedouble;
    cJSON_Delete(j);
    if (url.rfind("http", 0) != 0) url = c.cloud_url + url;
    if (!forced && ver == nvs_get_str_or("ota_bad", "")) {
        ESP_LOGW(TAG, "Skipping %s: it was rolled back on this device before (retry with an explicit check)", ver.c_str());
        return false;
    }

    const esp_partition_t *target = esp_ota_get_next_update_partition(nullptr);
    if (!target || size > target->size) { err = "image larger than OTA slot"; return false; }
    ESP_LOGW(TAG, "Updating %s -> %s (%u bytes) into %s", cur, ver.c_str(), (unsigned)size, target->label);

    esp_http_client_config_t hc = {};
    hc.url = url.c_str();
    hc.timeout_ms = 30000;
    hc.keep_alive_enable = true;
    hc.buffer_size = 4096;
    http_apply_tls(&hc);
    esp_https_ota_config_t oc = {};
    oc.http_config = &hc;
    oc.http_client_init_cb = add_auth_headers;

    esp_https_ota_handle_t h = nullptr;
    esp_err_t e = esp_https_ota_begin(&oc, &h);
    if (e != ESP_OK) { err = std::string("begin: ") + esp_err_to_name(e); return false; }
    esp_app_desc_t desc;
    if (esp_https_ota_get_img_desc(h, &desc) == ESP_OK && ver != desc.version) {
        esp_https_ota_abort(h);
        err = "image version " + std::string(desc.version) + " != advertised " + ver;
        return false;
    }
    while ((e = esp_https_ota_perform(h)) == ESP_ERR_HTTPS_OTA_IN_PROGRESS) esp_task_wdt_reset();
    if (e != ESP_OK || !esp_https_ota_is_complete_data_received(h)) {
        esp_https_ota_abort(h);
        err = std::string("download: ") + esp_err_to_name(e);
        return false;
    }
    if ((size_t)esp_https_ota_get_image_len_read(h) != size || !partition_sha_matches(target, size, sha)) {
        esp_https_ota_abort(h);
        err = "sha256/size mismatch; update discarded";
        return false;
    }
    e = esp_https_ota_finish(h);   // validates image (+ signature under secure boot), sets boot slot
    if (e != ESP_OK) { err = std::string("finish: ") + esp_err_to_name(e); return false; }
    nvs_set_str_now("ota_from", cur);
    nvs_set_str_now("ota_to", ver);
    nvs_set_str_now("ota_err", "");
    nvs_set_str_now("ota_bad", "");
    ESP_LOGW(TAG, "Update written; rebooting into %s", ver.c_str());
    vTaskDelay(pdMS_TO_TICKS(500));
    esp_restart();
    return true;
}
