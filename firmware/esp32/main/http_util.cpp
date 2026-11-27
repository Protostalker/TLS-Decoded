#include "http_util.hpp"
#include <cstring>

#include "config.hpp"
#include "esp_crt_bundle.h"
#include "esp_http_client.h"
#include "esp_log.h"
#include "esp_task_wdt.h"
#include "sdkconfig.h"

static const char *TAG = "http";
static constexpr size_t kMaxBody = 16 * 1024;

#if CONFIG_TLS_EDGE_PIN_CA
extern const char server_ca_pem_start[] asm("_binary_server_ca_pem_start");
#endif

void http_apply_tls(esp_http_client_config_t *c) {
#if CONFIG_TLS_EDGE_PIN_CA
    c->cert_pem = server_ca_pem_start;
#else
    c->crt_bundle_attach = esp_crt_bundle_attach;
#endif
}

bool url_allowed(const std::string &url) {
    if (url.rfind("https://", 0) == 0) return true;
#if CONFIG_TLS_EDGE_ALLOW_PLAIN_HTTP
    if (url.rfind("http://", 0) == 0) return true;
#endif
    return false;
}

Headers device_headers() {
    Config c = cfg_get();
    return {{"X-Device-Id", c.device_id}, {"X-Device-Token", c.token}};
}

HttpResult http_request(const char *method, const std::string &url, const Headers &headers,
                        const std::string &body, int timeout_ms) {
    HttpResult r;
    if (!url_allowed(url)) { r.error = "URL must be https://"; return r; }
    esp_http_client_config_t c = {};
    c.url = url.c_str();
    c.timeout_ms = timeout_ms;
    c.buffer_size = 2048;
    c.buffer_size_tx = 1024;
    c.keep_alive_enable = false;
    http_apply_tls(&c);
    esp_http_client_handle_t h = esp_http_client_init(&c);
    if (!h) { r.error = "client init failed"; return r; }
    esp_http_client_set_method(h, strcmp(method, "POST") == 0 ? HTTP_METHOD_POST : HTTP_METHOD_GET);
    for (auto &kv : headers) esp_http_client_set_header(h, kv.first.c_str(), kv.second.c_str());
    if (!body.empty()) esp_http_client_set_header(h, "Content-Type", "application/json");

    esp_err_t err = esp_http_client_open(h, (int)body.size());
    if (err != ESP_OK) {
        r.error = std::string("connect: ") + esp_err_to_name(err);
        esp_http_client_cleanup(h);
        return r;
    }
    size_t sent = 0;
    while (sent < body.size()) {
        int n = esp_http_client_write(h, body.data() + sent, (int)(body.size() - sent));
        if (n <= 0) { r.error = "write failed"; esp_http_client_cleanup(h); return r; }
        sent += (size_t)n;
        esp_task_wdt_reset();
    }
    if (esp_http_client_fetch_headers(h) < 0) {
        r.error = "no response headers";
        esp_http_client_cleanup(h);
        return r;
    }
    r.status = esp_http_client_get_status_code(h);
    char buf[512];
    for (;;) {
        int n = esp_http_client_read(h, buf, sizeof buf);
        if (n <= 0) break;
        if (r.body.size() + (size_t)n <= kMaxBody) r.body.append(buf, (size_t)n);
        esp_task_wdt_reset();
    }
    esp_http_client_close(h);
    esp_http_client_cleanup(h);
    if (r.status >= 400) ESP_LOGW(TAG, "%s %s -> %d %.120s", method, url.c_str(), r.status, r.body.c_str());
    return r;
}
