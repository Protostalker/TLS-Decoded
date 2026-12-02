#include "config.hpp"

#include <cstring>
#include <mutex>
#include "cJSON.h"
#include "esp_log.h"
#include "nvs.h"
#include "nvs_flash.h"
#include "sdkconfig.h"

static const char *TAG = "config";
static const char *NS = "cfg";
static const char *NS_RT = "rt";
static std::mutex s_mu;
static Config s_cfg;

static std::string get_s(nvs_handle_t h, const char *k, const std::string &def) {
    size_t len = 0;
    if (nvs_get_str(h, k, nullptr, &len) != ESP_OK || len == 0) return def;
    std::string v(len, '\0');
    if (nvs_get_str(h, k, v.data(), &len) != ESP_OK) return def;
    v.resize(len - 1);
    return v;
}

static uint32_t get_u(nvs_handle_t h, const char *k, uint32_t def) {
    uint32_t v;
    return nvs_get_u32(h, k, &v) == ESP_OK ? v : def;
}

static std::string join(const std::vector<std::string> &v) {
    std::string out;
    for (auto &s : v) { if (!out.empty()) out += ','; out += s; }
    return out;
}

static std::vector<std::string> split(const std::string &s) {
    std::vector<std::string> out;
    size_t start = 0;
    while (start <= s.size()) {
        size_t c = s.find(',', start);
        std::string part = s.substr(start, c == std::string::npos ? std::string::npos : c - start);
        if (!part.empty()) out.push_back(part);
        if (c == std::string::npos) break;
        start = c + 1;
    }
    return out;
}

static void load_locked() {
    Config c;
    c.cloud_url = CONFIG_TLS_EDGE_DEFAULT_CLOUD_URL;
    c.ap_pass = CONFIG_TLS_EDGE_SETUP_AP_PASS;
    nvs_handle_t h;
    if (nvs_open(NS, NVS_READONLY, &h) == ESP_OK) {
        c.cloud_url = get_s(h, "cloud_url", c.cloud_url);
        c.device_id = get_s(h, "device_id", "");
        c.token = get_s(h, "token", "");
        c.config_version = (int32_t)get_u(h, "cfg_ver", 0);
        c.net_mode = get_s(h, "net_mode", "auto");
        c.wifi_ssid = get_s(h, "wifi_ssid", "");
        c.wifi_pass = get_s(h, "wifi_pass", "");
        c.wifi_prev_ssid = get_s(h, "wifi_pssid", "");
        c.wifi_prev_pass = get_s(h, "wifi_ppass", "");
        c.wifi_trial = get_u(h, "wifi_trial", 0) != 0;
        c.ap_pass = get_s(h, "ap_pass", c.ap_pass);
        c.eth_ip.mode = get_s(h, "ip_mode", "dhcp");
        c.eth_ip.ip = get_s(h, "st_ip", "");
        c.eth_ip.mask = get_s(h, "st_mask", "");
        c.eth_ip.gw = get_s(h, "st_gw", "");
        c.eth_ip.dns = get_s(h, "st_dns", "");
        c.eth_ip_prev = get_s(h, "ip_prev", "");
        c.eth_ip_trial = get_u(h, "ip_trial", 0) != 0;
        {
            std::string err;
            if (!ip_settings_normalize(c.eth_ip, err)) { ESP_LOGW(TAG, "stored IP settings invalid (%s); using DHCP", err.c_str()); c.eth_ip.mode = "dhcp"; }
        }
        c.poll_interval_s = get_u(h, "poll_s", c.poll_interval_s);
        c.upload_interval_s = get_u(h, "upload_s", c.upload_interval_s);
        c.ota_check_interval_s = get_u(h, "ota_s", c.ota_check_interval_s);
        auto cmds = split(get_s(h, "commands", ""));
        if (!cmds.empty()) c.commands = cmds;
        c.serial_baud = get_u(h, "baud", c.serial_baud);
        c.serial_timeout_ms = get_u(h, "ser_to", c.serial_timeout_ms);
        SerFmt f;
        if (serfmt_parse(get_s(h, "ser_fmt", "8N1"), f)) c.serial_format = f;
        c.local_actions = get_u(h, "loc_act", 0) != 0;
        nvs_close(h);
    }
    while (!c.cloud_url.empty() && c.cloud_url.back() == '/') c.cloud_url.pop_back();
    s_cfg = c;
}

static void save_locked() {
    nvs_handle_t h;
    if (nvs_open(NS, NVS_READWRITE, &h) != ESP_OK) { ESP_LOGE(TAG, "nvs_open failed"); return; }
    const Config &c = s_cfg;
    nvs_set_str(h, "cloud_url", c.cloud_url.c_str());
    nvs_set_str(h, "device_id", c.device_id.c_str());
    nvs_set_str(h, "token", c.token.c_str());
    nvs_set_u32(h, "cfg_ver", (uint32_t)c.config_version);
    nvs_set_str(h, "net_mode", c.net_mode.c_str());
    nvs_set_str(h, "wifi_ssid", c.wifi_ssid.c_str());
    nvs_set_str(h, "wifi_pass", c.wifi_pass.c_str());
    nvs_set_str(h, "wifi_pssid", c.wifi_prev_ssid.c_str());
    nvs_set_str(h, "wifi_ppass", c.wifi_prev_pass.c_str());
    nvs_set_u32(h, "wifi_trial", c.wifi_trial ? 1 : 0);
    nvs_set_str(h, "ap_pass", c.ap_pass.c_str());
    nvs_set_str(h, "ip_mode", c.eth_ip.mode.c_str());
    nvs_set_str(h, "st_ip", c.eth_ip.ip.c_str());
    nvs_set_str(h, "st_mask", c.eth_ip.mask.c_str());
    nvs_set_str(h, "st_gw", c.eth_ip.gw.c_str());
    nvs_set_str(h, "st_dns", c.eth_ip.dns.c_str());
    nvs_set_str(h, "ip_prev", c.eth_ip_prev.c_str());
    nvs_set_u32(h, "ip_trial", c.eth_ip_trial ? 1 : 0);
    nvs_set_u32(h, "poll_s", c.poll_interval_s);
    nvs_set_u32(h, "upload_s", c.upload_interval_s);
    nvs_set_u32(h, "ota_s", c.ota_check_interval_s);
    nvs_set_str(h, "commands", join(c.commands).c_str());
    nvs_set_u32(h, "baud", c.serial_baud);
    nvs_set_u32(h, "ser_to", c.serial_timeout_ms);
    nvs_set_str(h, "ser_fmt", serfmt_name(c.serial_format));
    nvs_set_u32(h, "loc_act", c.local_actions ? 1 : 0);
    esp_err_t err = nvs_commit(h);
    nvs_close(h);
    if (err != ESP_OK) ESP_LOGE(TAG, "nvs_commit: %s", esp_err_to_name(err));
}

void cfg_init() {
    std::lock_guard<std::mutex> l(s_mu);
    load_locked();
    ESP_LOGI(TAG, "cloud=%s device=%s token=%s net=%s wifi=%s poll=%us upload=%us",
             s_cfg.cloud_url.c_str(), s_cfg.device_id.empty() ? "(unset)" : s_cfg.device_id.c_str(),
             s_cfg.token.empty() ? "(unset)" : "(set)", s_cfg.net_mode.c_str(),
             s_cfg.wifi_ssid.empty() ? "(none)" : s_cfg.wifi_ssid.c_str(),
             (unsigned)s_cfg.poll_interval_s, (unsigned)s_cfg.upload_interval_s);
}

Config cfg_get() {
    std::lock_guard<std::mutex> l(s_mu);
    return s_cfg;
}

void cfg_update(const std::function<void(Config &)> &fn) {
    std::lock_guard<std::mutex> l(s_mu);
    fn(s_cfg);
    while (!s_cfg.cloud_url.empty() && s_cfg.cloud_url.back() == '/') s_cfg.cloud_url.pop_back();
    save_locked();
}

void cfg_factory_reset() {
    nvs_handle_t h;
    if (nvs_open(NS, NVS_READWRITE, &h) == ESP_OK) { nvs_erase_all(h); nvs_commit(h); nvs_close(h); }
    std::lock_guard<std::mutex> l(s_mu);
    load_locked();
}

bool is_inquiry_command(const char *c) {
    // "I20100" style (I + 5 digits) or the 3-digit short form ("200").
    // Read-only reports only: setup/control commands start with 'S' and
    // are never accepted from anywhere.
    size_t n = strlen(c);
    auto digits = [&](size_t from) {
        for (size_t i = from; i < n; i++) if (c[i] < '0' || c[i] > '9') return false;
        return true;
    };
    if (n == 6 && (c[0] == 'I' || c[0] == 'i')) return digits(1);
    if (n == 3) return digits(0);
    return false;
}

static uint32_t clamp_u(int v, uint32_t lo, uint32_t hi, uint32_t cur) {
    if (v < (int)lo || v > (int)hi) return cur;
    return (uint32_t)v;
}

bool cfg_apply_cloud(const cJSON *j, int32_t version) {
    bool net_changed = false;
    cfg_update([&](Config &c) {
        const cJSON *it;
        if ((it = cJSON_GetObjectItemCaseSensitive(j, "poll_interval_s")) && cJSON_IsNumber(it))
            c.poll_interval_s = clamp_u(it->valueint, 30, 86400, c.poll_interval_s);
        if ((it = cJSON_GetObjectItemCaseSensitive(j, "upload_interval_s")) && cJSON_IsNumber(it))
            c.upload_interval_s = clamp_u(it->valueint, 10, 86400, c.upload_interval_s);
        if ((it = cJSON_GetObjectItemCaseSensitive(j, "ota_check_interval_s")) && cJSON_IsNumber(it))
            c.ota_check_interval_s = clamp_u(it->valueint, 300, 7 * 86400, c.ota_check_interval_s);
        if ((it = cJSON_GetObjectItemCaseSensitive(j, "serial_baud")) && cJSON_IsNumber(it))
            c.serial_baud = clamp_u(it->valueint, 1200, 115200, c.serial_baud);
        if ((it = cJSON_GetObjectItemCaseSensitive(j, "serial_timeout_ms")) && cJSON_IsNumber(it))
            c.serial_timeout_ms = clamp_u(it->valueint, 1000, 60000, c.serial_timeout_ms);
        if ((it = cJSON_GetObjectItemCaseSensitive(j, "serial_format")) && cJSON_IsString(it) && it->valuestring) {
            SerFmt f;
            if (serfmt_parse(it->valuestring, f)) c.serial_format = f;
        }
        if ((it = cJSON_GetObjectItemCaseSensitive(j, "local_actions")) && (cJSON_IsBool(it) || cJSON_IsNumber(it)))
            c.local_actions = cJSON_IsBool(it) ? cJSON_IsTrue(it) : it->valueint != 0;
        if ((it = cJSON_GetObjectItemCaseSensitive(j, "commands")) && cJSON_IsArray(it)) {
            std::vector<std::string> cmds;
            const cJSON *e;
            cJSON_ArrayForEach(e, it) {
                // Read-only inquiry reports only: Ixxxxx or 3 digits. Never 'S'.
                if (cJSON_IsString(e) && e->valuestring && is_inquiry_command(e->valuestring))
                    cmds.emplace_back(e->valuestring);
            }
            if (!cmds.empty()) c.commands = cmds;
        }
        if ((it = cJSON_GetObjectItemCaseSensitive(j, "net_mode")) && cJSON_IsString(it)) {
            std::string m = it->valuestring;
            if ((m == "auto" || m == "eth" || m == "wifi") && m != c.net_mode) { c.net_mode = m; net_changed = true; }
        }
        const cJSON *ssid = cJSON_GetObjectItemCaseSensitive(j, "wifi_ssid");
        const cJSON *pass = cJSON_GetObjectItemCaseSensitive(j, "wifi_pass");
        if (cJSON_IsString(ssid) && ssid->valuestring[0]) {
            std::string ns = ssid->valuestring;
            std::string np = cJSON_IsString(pass) ? pass->valuestring : "";
            if (ns != c.wifi_ssid || np != c.wifi_pass) {
                // Trial: keep the old creds so net.cpp can revert if the new
                // network never gives us an IP. Avoids bricking remote config.
                if (!c.wifi_ssid.empty()) {
                    c.wifi_prev_ssid = c.wifi_ssid;
                    c.wifi_prev_pass = c.wifi_pass;
                    c.wifi_trial = true;
                }
                c.wifi_ssid = ns;
                c.wifi_pass = np;
                net_changed = true;
            }
        }
        // Ethernet addressing. Any of the keys present = the cloud's full
        // set (missing ones keep their value). A change is on trial: net.cpp
        // reverts it if the cloud can't be reached with the new settings.
        static const char *ip_keys[] = {"eth_ip_mode", "static_ip", "static_mask", "static_gw", "static_dns"};
        bool any_ip = false;
        for (auto k : ip_keys) if (cJSON_GetObjectItemCaseSensitive(j, k)) any_ip = true;
        if (any_ip) {
            IpSettings n = c.eth_ip;
            std::string *dst[] = {&n.mode, &n.ip, &n.mask, &n.gw, &n.dns};
            for (int i = 0; i < 5; i++) {
                const cJSON *v = cJSON_GetObjectItemCaseSensitive(j, ip_keys[i]);
                if (cJSON_IsString(v) && v->valuestring) *dst[i] = v->valuestring;
                else if (cJSON_IsNull(v)) dst[i]->clear();
            }
            if (n.mode.empty()) n.mode = "dhcp";
            std::string err;
            if (!ip_settings_normalize(n, err)) {
                ESP_LOGW(TAG, "Cloud IP settings rejected: %s", err.c_str());
            } else if (n != c.eth_ip) {
                if (!c.eth_ip_trial) c.eth_ip_prev = ip_settings_pack(c.eth_ip);   // keep the last known-good
                c.eth_ip = n;
                c.eth_ip_trial = true;
                net_changed = true;
            }
        }
        c.config_version = version;
    });
    ESP_LOGI(TAG, "Applied cloud config v%ld%s", (long)version, net_changed ? " (network changed)" : "");
    return net_changed;
}

uint32_t nvs_get_u32_or(const char *key, uint32_t def) {
    nvs_handle_t h;
    uint32_t v = def;
    if (nvs_open(NS_RT, NVS_READONLY, &h) == ESP_OK) { nvs_get_u32(h, key, &v); nvs_close(h); }
    return v;
}

void nvs_set_u32_now(const char *key, uint32_t v) {
    nvs_handle_t h;
    if (nvs_open(NS_RT, NVS_READWRITE, &h) == ESP_OK) { nvs_set_u32(h, key, v); nvs_commit(h); nvs_close(h); }
}

std::string nvs_get_str_or(const char *key, const std::string &def) {
    nvs_handle_t h;
    std::string v = def;
    if (nvs_open(NS_RT, NVS_READONLY, &h) == ESP_OK) { v = get_s(h, key, def); nvs_close(h); }
    return v;
}

void nvs_set_str_now(const char *key, const std::string &v) {
    nvs_handle_t h;
    if (nvs_open(NS_RT, NVS_READWRITE, &h) == ESP_OK) { nvs_set_str(h, key, v.c_str()); nvs_commit(h); nvs_close(h); }
}
