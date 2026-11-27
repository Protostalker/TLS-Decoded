#pragma once
#include <string>
#include <utility>
#include <vector>
#include "esp_http_client.h"

struct HttpResult {
    int status = -1;        // -1 = transport error
    std::string body;
    std::string error;
};

using Headers = std::vector<std::pair<std::string, std::string>>;

// Blocking HTTPS request. Validates the server against the Mozilla CA
// bundle, or the pinned CA if CONFIG_TLS_EDGE_PIN_CA. Body capped at 16 KB.
HttpResult http_request(const char *method, const std::string &url, const Headers &headers,
                        const std::string &body, int timeout_ms = 20000);

// Fill an esp_http_client_config_t's TLS fields (shared with OTA).
void http_apply_tls(esp_http_client_config_t *cfg);
Headers device_headers();   // X-Device-Id / X-Device-Token
bool url_allowed(const std::string &url);
