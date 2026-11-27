// Local web UI.
//   On the station LAN (Ethernet/WiFi STA): read-only status page and
//   /status.json for on-site troubleshooting. No settings, no secrets.
//   On the setup hotspot (192.168.4.1, setup mode only): the setup form
//   (cloud URL, device ID, token, WiFi, network mode) plus a tiny DNS
//   server so phones pop the page up automatically (captive portal).
#include "webui.hpp"

#include <arpa/inet.h>
#include <lwip/sockets.h>
#include <cstring>
#include <string>
#include "cJSON.h"
#include "config.hpp"
#include "esp_app_desc.h"
#include "esp_http_server.h"
#include "esp_log.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "health.hpp"
#include "net.hpp"
#include "state.hpp"
#include "store.hpp"

static const char *TAG = "webui";
static httpd_handle_t s_httpd = nullptr;
static TaskHandle_t s_dns_task = nullptr;
static volatile bool s_dns_run = false;

static std::string esc(const std::string &s) {
    std::string o;
    for (char c : s) {
        switch (c) {
            case '&': o += "&amp;"; break;
            case '<': o += "&lt;"; break;
            case '>': o += "&gt;"; break;
            case '"': o += "&quot;"; break;
            default: o += c;
        }
    }
    return o;
}

// Was this request received on the setup hotspot interface?
static bool from_ap(httpd_req_t *req) {
    if (!g_rt.setup_mode) return false;
    int fd = httpd_req_to_sockfd(req);
    struct sockaddr_in6 a = {};
    socklen_t len = sizeof a;
    if (getsockname(fd, (struct sockaddr *)&a, &len) != 0) return false;
    uint32_t ip4 = 0;
    if (a.sin6_family == AF_INET6) memcpy(&ip4, &a.sin6_addr.un.u32_addr[3], 4);
    else ip4 = ((struct sockaddr_in *)&a)->sin_addr.s_addr;
    return ip4 == htonl(0xC0A80401);   // 192.168.4.1
}

static const char *PAGE_HEAD =
    "<!doctype html><html><head><meta name=viewport content='width=device-width,initial-scale=1'>"
    "<title>TLS edge</title><style>body{font-family:system-ui,sans-serif;background:#0f1117;color:#e2e8f0;"
    "max-width:640px;margin:0 auto;padding:16px}h1{font-size:18px}td{padding:4px 8px;font-size:14px;vertical-align:top}"
    "td:first-child{color:#94a3b8}input,select{width:100%;padding:8px;margin:4px 0 12px;background:#161b27;color:#e2e8f0;"
    "border:1px solid #2d3348;border-radius:6px;box-sizing:border-box}button{background:#3b82f6;color:#fff;border:0;"
    "padding:10px 16px;border-radius:6px;font-weight:600}.bad{color:#fca5a5}.ok{color:#86efac}small{color:#94a3b8}</style></head><body>";

static std::string row(const char *k, const std::string &v, const char *cls = "") {
    return std::string("<tr><td>") + k + "</td><td class='" + cls + "'>" + esc(v) + "</td></tr>";
}

static esp_err_t send_status_page(httpd_req_t *req) {
    Config c = cfg_get();
    int64_t up = esp_timer_get_time() / 1000000;
    int64_t ls = g_rt.last_serial_ok_us, lu = g_rt.last_upload_ok_us, now = esp_timer_get_time();
    auto age = [&](int64_t t) { return t ? std::to_string((now - t) / 1000000) + " s ago" : std::string("never"); };
    std::string h = PAGE_HEAD;
    h += "<h1>TLS-Decoded edge device</h1><table>";
    h += row("Firmware", esp_app_get_description()->version);
    h += row("Device", c.device_id.empty() ? "(not configured)" : c.device_id, c.device_id.empty() ? "bad" : "");
    h += row("Cloud", c.cloud_url);
    h += row("Network", std::string(net_iface_name()) + "  " + rt_ip() + (g_rt.eth_link ? "  (Ethernet link up)" : "  (no Ethernet link)"));
    h += row("Uptime", std::to_string(up / 3600) + " h " + std::to_string((up / 60) % 60) + " m, boot #" + std::to_string(g_rt.boot_count) +
             ", last reset: " + health_reset_reason());
    h += row("Last console read", age(ls), ls ? "ok" : "bad");
    h += row("Last upload", age(lu), lu ? "ok" : "bad");
    h += row("Buffered readings", std::to_string(store_pending()) + (store_dropped() ? "  (dropped " + std::to_string(store_dropped()) + ")" : ""));
    h += row("Polls ok / failed", std::to_string(g_rt.polls_ok) + " / " + std::to_string(g_rt.polls_fail));
    h += row("Clock", g_rt.time_synced ? (g_rt.time_from_server ? "set from cloud" : "SNTP") : "not synced");
    std::string e = rt_error();
    if (!e.empty()) h += row("Last error", e, "bad");
    h += "</table><p><small>Read-only. Settings are changed from the cloud admin page (Admin &rarr; Devices), "
         "over USB serial, or from the setup hotspot.</small></p><script>setTimeout(()=>location.reload(),30000)</script></body></html>";
    httpd_resp_set_type(req, "text/html");
    return httpd_resp_send(req, h.c_str(), h.size());
}

static esp_err_t send_setup_page(httpd_req_t *req, const char *msg) {
    Config c = cfg_get();
    std::string h = PAGE_HEAD;
    h += "<h1>TLS-Decoded edge setup</h1>";
    if (msg) h += std::string("<p class=ok>") + msg + "</p>";
    h += "<p><small>Firmware " + esc(esp_app_get_description()->version) + ". Get the device ID and token from the cloud: "
         "Admin &rarr; Devices &rarr; Create device. Leave the token or WiFi password blank to keep the saved one.</small></p>";
    h += "<form method=post action=/setup>";
    h += "Cloud URL<input name=cloud_url value='" + esc(c.cloud_url) + "'>";
    h += "Device ID<input name=device_id value='" + esc(c.device_id) + "' placeholder='tlsd-xxxxxxxx'>";
    h += std::string("Token<input name=token type=password placeholder='") + (c.token.empty() ? "required" : "(saved, leave blank to keep)") + "'>";
    h += "Network<select name=net_mode>";
    for (auto m : {std::pair<const char *, const char *>{"auto", "Ethernet, WiFi as backup"}, {"eth", "Ethernet only"}, {"wifi", "WiFi only"}})
        h += std::string("<option value=") + m.first + (c.net_mode == m.first ? " selected" : "") + ">" + m.second + "</option>";
    h += "</select>WiFi network<input name=wifi_ssid list=ssids value='" + esc(c.wifi_ssid) + "'><datalist id=ssids>";
    for (auto &n : net_wifi_scan()) h += "<option value='" + esc(n.first) + "'>" + std::to_string(n.second) + " dBm</option>";
    h += "</datalist>WiFi password<input name=wifi_pass type=password placeholder='";
    h += c.wifi_pass.empty() ? "" : "(saved, leave blank to keep)";
    h += "'><button type=submit>Save and reboot</button></form></body></html>";
    httpd_resp_set_type(req, "text/html");
    return httpd_resp_send(req, h.c_str(), h.size());
}

static esp_err_t h_root(httpd_req_t *req) {
    return from_ap(req) ? send_setup_page(req, nullptr) : send_status_page(req);
}

static esp_err_t h_status_json(httpd_req_t *req) {
    cJSON *j = health_heartbeat_json();
    Config c = cfg_get();
    cJSON_AddStringToObject(j, "device_id", c.device_id.c_str());
    cJSON_AddStringToObject(j, "cloud_url", c.cloud_url.c_str());
    char *s = cJSON_PrintUnformatted(j);
    cJSON_Delete(j);
    httpd_resp_set_type(req, "application/json");
    esp_err_t r = httpd_resp_sendstr(req, s ? s : "{}");
    cJSON_free(s);
    return r;
}

static std::string url_decode(const std::string &in) {
    std::string o;
    for (size_t i = 0; i < in.size(); i++) {
        if (in[i] == '+') o += ' ';
        else if (in[i] == '%' && i + 2 < in.size()) { o += (char)strtol(in.substr(i + 1, 2).c_str(), nullptr, 16); i += 2; }
        else o += in[i];
    }
    return o;
}

static std::string form_get(const std::string &body, const char *key) {
    std::string k = std::string(key) + "=";
    size_t p = 0;
    while (p < body.size()) {
        size_t amp = body.find('&', p);
        std::string part = body.substr(p, amp == std::string::npos ? std::string::npos : amp - p);
        if (part.rfind(k, 0) == 0) return url_decode(part.substr(k.size()));
        if (amp == std::string::npos) break;
        p = amp + 1;
    }
    return "";
}

static void reboot_later(void *) {
    vTaskDelay(pdMS_TO_TICKS(2000));
    esp_restart();
}

static esp_err_t h_setup_post(httpd_req_t *req) {
    if (!from_ap(req)) { httpd_resp_send_err(req, HTTPD_403_FORBIDDEN, "Setup is only available on the setup hotspot"); return ESP_FAIL; }
    if (req->content_len > 2048) { httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "too large"); return ESP_FAIL; }
    std::string body(req->content_len, '\0');
    int got = 0;
    while (got < (int)req->content_len) {
        int n = httpd_req_recv(req, body.data() + got, req->content_len - got);
        if (n <= 0) return ESP_FAIL;
        got += n;
    }
    std::string url = form_get(body, "cloud_url"), id = form_get(body, "device_id"), tok = form_get(body, "token");
    std::string mode = form_get(body, "net_mode"), ssid = form_get(body, "wifi_ssid"), pass = form_get(body, "wifi_pass");
    cfg_update([&](Config &c) {
        if (!url.empty()) c.cloud_url = url;
        if (!id.empty()) c.device_id = id;
        if (!tok.empty()) c.token = tok;
        if (mode == "auto" || mode == "eth" || mode == "wifi") c.net_mode = mode;
        if (ssid != c.wifi_ssid) { c.wifi_ssid = ssid; c.wifi_pass = pass; }
        else if (!pass.empty()) c.wifi_pass = pass;
        c.wifi_trial = false;
    });
    ESP_LOGI(TAG, "Setup saved from hotspot; rebooting");
    send_setup_page(req, "Saved. Rebooting in 2 seconds; the hotspot will close if the network and cloud work.");
    xTaskCreate(reboot_later, "reboot", 2048, nullptr, 5, nullptr);
    return ESP_OK;
}

// Captive portal: any unknown path on the hotspot redirects to the form.
static esp_err_t h_404(httpd_req_t *req, httpd_err_code_t) {
    if (from_ap(req)) {
        httpd_resp_set_status(req, "302 Found");
        httpd_resp_set_hdr(req, "Location", "http://192.168.4.1/");
        return httpd_resp_send(req, nullptr, 0);
    }
    httpd_resp_send_err(req, HTTPD_404_NOT_FOUND, "Not found");
    return ESP_FAIL;
}

// Minimal DNS responder: answers every A query with 192.168.4.1.
static void dns_task(void *) {
    int s = socket(AF_INET, SOCK_DGRAM, 0);
    struct sockaddr_in a = {};
    a.sin_family = AF_INET;
    a.sin_port = htons(53);
    a.sin_addr.s_addr = htonl(0xC0A80401);
    struct timeval tv = {1, 0};
    setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
    if (bind(s, (struct sockaddr *)&a, sizeof a) != 0) { ESP_LOGW(TAG, "DNS bind failed"); close(s); s_dns_task = nullptr; vTaskDelete(nullptr); }
    uint8_t buf[512];
    while (s_dns_run) {
        struct sockaddr_in from;
        socklen_t fl = sizeof from;
        int n = recvfrom(s, buf, sizeof buf - 16, 0, (struct sockaddr *)&from, &fl);
        if (n < 12) continue;
        // Find end of the question name.
        int p = 12;
        while (p < n && buf[p]) p += buf[p] + 1;
        p += 5;   // zero byte + qtype + qclass
        if (p > n) continue;
        buf[2] = 0x81; buf[3] = 0x80;          // response, recursion available, no error
        buf[6] = 0; buf[7] = 1;                // 1 answer
        buf[8] = buf[9] = buf[10] = buf[11] = 0;
        const uint8_t ans[] = {0xC0, 0x0C, 0, 1, 0, 1, 0, 0, 0, 30, 0, 4, 192, 168, 4, 1};
        memcpy(buf + p, ans, sizeof ans);
        sendto(s, buf, p + sizeof ans, 0, (struct sockaddr *)&from, fl);
    }
    close(s);
    s_dns_task = nullptr;
    vTaskDelete(nullptr);
}

static void on_setup_change(bool on) {
    if (on && !s_dns_task) {
        s_dns_run = true;
        xTaskCreate(dns_task, "dns", 3072, nullptr, 3, &s_dns_task);
    } else if (!on) {
        s_dns_run = false;
    }
}

void webui_start() {
    httpd_config_t c = HTTPD_DEFAULT_CONFIG();
    c.max_uri_handlers = 8;
    c.stack_size = 8192;
    c.lru_purge_enable = true;
    if (httpd_start(&s_httpd, &c) != ESP_OK) { ESP_LOGE(TAG, "httpd start failed"); return; }
    httpd_uri_t u_root = {.uri = "/", .method = HTTP_GET, .handler = h_root, .user_ctx = nullptr};
    httpd_uri_t u_json = {.uri = "/status.json", .method = HTTP_GET, .handler = h_status_json, .user_ctx = nullptr};
    httpd_uri_t u_setup = {.uri = "/setup", .method = HTTP_POST, .handler = h_setup_post, .user_ctx = nullptr};
    httpd_register_uri_handler(s_httpd, &u_root);
    httpd_register_uri_handler(s_httpd, &u_json);
    httpd_register_uri_handler(s_httpd, &u_setup);
    httpd_register_err_handler(s_httpd, HTTPD_404_NOT_FOUND, h_404);
    net_on_setup_change(on_setup_change);
    if (g_rt.setup_mode) on_setup_change(true);
}
