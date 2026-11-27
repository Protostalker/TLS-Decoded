#include "net.hpp"

#include <cstring>
#include <ctime>
#include <mutex>
#include "config.hpp"
#include "driver/gpio.h"
#include "esp_eth.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_netif.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "idf_glue.h"
#include "sdkconfig.h"
#include "state.hpp"

static const char *TAG = "net";

static esp_netif_t *s_eth = nullptr, *s_sta = nullptr, *s_ap = nullptr;
static bool s_wifi_inited = false, s_sta_active = false, s_ap_active = false;
static int64_t s_sta_started_us = 0, s_next_reconnect_us = 0;
static int s_reconnect_backoff_s = 2;
static int64_t s_eth_up_since = 0, s_eth_down_since = 0, s_no_ip_since = 0;
static int64_t s_setup_since = 0;
static std::atomic<bool> s_cfg_dirty{true};
static std::function<void(bool)> s_setup_cb;
static std::mutex s_mu;

static int64_t now_us() { return esp_timer_get_time(); }

std::string net_ap_ssid() {
    uint8_t mac[6];
    esp_read_mac(mac, ESP_MAC_WIFI_SOFTAP);
    char b[24];
    snprintf(b, sizeof b, "TLS-Setup-%02X%02X", mac[4], mac[5]);
    return b;
}

const char *net_iface_name() {
    switch ((NetIface)g_rt.iface.load()) {
        case NetIface::Ethernet: return "eth";
        case NetIface::Wifi: return "wifi";
        default: return "none";
    }
}

static void on_event(void *, esp_event_base_t base, int32_t id, void *data) {
    if (base == ETH_EVENT) {
        if (id == ETHERNET_EVENT_CONNECTED) { g_rt.eth_link = true; ESP_LOGI(TAG, "Ethernet link up"); }
        if (id == ETHERNET_EVENT_DISCONNECTED) { g_rt.eth_link = false; g_rt.eth_ip = false; ESP_LOGW(TAG, "Ethernet link down"); }
    } else if (base == WIFI_EVENT) {
        if (id == WIFI_EVENT_STA_DISCONNECTED) {
            g_rt.wifi_ip = false;
            auto *e = (wifi_event_sta_disconnected_t *)data;
            ESP_LOGW(TAG, "WiFi disconnected (reason %d)", e ? e->reason : -1);
            s_next_reconnect_us = now_us() + (int64_t)s_reconnect_backoff_s * 1000000;
            s_reconnect_backoff_s = std::min(s_reconnect_backoff_s * 2, 60);
        }
        if (id == WIFI_EVENT_AP_STACONNECTED) ESP_LOGI(TAG, "Setup hotspot: client connected");
    } else if (base == IP_EVENT) {
        auto *e = (ip_event_got_ip_t *)data;
        if (id == IP_EVENT_ETH_GOT_IP) {
            g_rt.eth_ip = true;
            ESP_LOGI(TAG, "Ethernet IP " IPSTR, IP2STR(&e->ip_info.ip));
        } else if (id == IP_EVENT_ETH_LOST_IP) {
            g_rt.eth_ip = false;
        } else if (id == IP_EVENT_STA_GOT_IP) {
            g_rt.wifi_ip = true;
            s_reconnect_backoff_s = 2;
            ESP_LOGI(TAG, "WiFi IP " IPSTR, IP2STR(&e->ip_info.ip));
        } else if (id == IP_EVENT_STA_LOST_IP) {
            g_rt.wifi_ip = false;
        }
    }
}

static void on_time_sync(struct timeval *) {
    g_rt.time_synced = true;
    g_rt.time_from_server = false;
    ESP_LOGI(TAG, "SNTP time synced");
}

static void wifi_ensure_init() {
    if (s_wifi_inited) return;
#if CONFIG_TLS_EDGE_BOARD_QEMU
    return;   // QEMU has no WiFi radio; esp_wifi_start() would crash in PHY init
#endif
    s_sta = esp_netif_create_default_wifi_sta();
    s_ap = esp_netif_create_default_wifi_ap();
    wifi_init_config_t c = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&c));
    esp_wifi_set_storage(WIFI_STORAGE_RAM);   // creds live in our own config
    esp_wifi_set_mode(WIFI_MODE_STA);
    ESP_ERROR_CHECK(esp_wifi_start());
    esp_wifi_set_ps(WIFI_PS_NONE);
    s_wifi_inited = true;
}

static void apply_mode() {
    wifi_mode_t m = s_ap_active ? WIFI_MODE_APSTA : WIFI_MODE_STA;
    esp_wifi_set_mode(m);
}

static void sta_connect(const Config &c) {
    wifi_ensure_init();
    if (!s_wifi_inited) return;
    wifi_config_t w = {};
    strncpy((char *)w.sta.ssid, c.wifi_ssid.c_str(), sizeof(w.sta.ssid) - 1);
    strncpy((char *)w.sta.password, c.wifi_pass.c_str(), sizeof(w.sta.password) - 1);
    w.sta.threshold.authmode = c.wifi_pass.empty() ? WIFI_AUTH_OPEN : WIFI_AUTH_WPA_PSK;
    w.sta.pmf_cfg.capable = true;
    esp_wifi_disconnect();
    esp_wifi_set_config(WIFI_IF_STA, &w);
    esp_wifi_connect();
    s_sta_active = true;
    s_sta_started_us = now_us();
    ESP_LOGI(TAG, "WiFi connecting to '%s'%s", c.wifi_ssid.c_str(), c.wifi_trial ? " (trial, will revert if it fails)" : "");
}

static void sta_stop() {
    if (!s_sta_active) return;
    if (!s_wifi_inited) { s_sta_active = false; return; }
    esp_wifi_disconnect();
    s_sta_active = false;
    g_rt.wifi_ip = false;
    ESP_LOGI(TAG, "WiFi backup disconnected (Ethernet is back)");
}

static void ap_start() {
    wifi_ensure_init();
    if (!s_wifi_inited) { ESP_LOGW(TAG, "No WiFi on this build; setup hotspot unavailable (use the USB console)"); return; }
    Config c = cfg_get();
    wifi_config_t a = {};
    std::string ssid = net_ap_ssid();
    strncpy((char *)a.ap.ssid, ssid.c_str(), sizeof(a.ap.ssid) - 1);
    a.ap.ssid_len = (uint8_t)ssid.size();
    std::string pass = c.ap_pass.size() >= 8 ? c.ap_pass : std::string(CONFIG_TLS_EDGE_SETUP_AP_PASS);
    strncpy((char *)a.ap.password, pass.c_str(), sizeof(a.ap.password) - 1);
    a.ap.authmode = WIFI_AUTH_WPA2_PSK;
    a.ap.max_connection = 2;
    a.ap.channel = 1;
    s_ap_active = true;
    apply_mode();
    esp_wifi_set_config(WIFI_IF_AP, &a);
    ESP_LOGW(TAG, "Setup hotspot '%s' up (password '%s'), open http://192.168.4.1/", ssid.c_str(), pass.c_str());
}

static void ap_stop() {
    if (!s_ap_active || !s_wifi_inited) { s_ap_active = false; return; }
    s_ap_active = false;
    apply_mode();
}

void net_on_setup_change(std::function<void(bool)> cb) { s_setup_cb = std::move(cb); }

void net_enter_setup(const char *reason) {
    std::lock_guard<std::mutex> l(s_mu);
    if (g_rt.setup_mode) return;
    ESP_LOGW(TAG, "Entering setup mode: %s", reason);
    ap_start();
    g_rt.setup_mode = true;
    s_setup_since = now_us();
    if (s_setup_cb) s_setup_cb(true);
}

void net_exit_setup() {
    std::lock_guard<std::mutex> l(s_mu);
    if (!g_rt.setup_mode) return;
    ESP_LOGI(TAG, "Leaving setup mode");
    ap_stop();
    g_rt.setup_mode = false;
    if (s_setup_cb) s_setup_cb(false);
}

void net_config_changed() { s_cfg_dirty = true; }

std::vector<std::pair<std::string, int>> net_wifi_scan() {
    std::vector<std::pair<std::string, int>> out;
    if (!s_wifi_inited) return out;
    wifi_scan_config_t sc = {};
    if (esp_wifi_scan_start(&sc, true) != ESP_OK) return out;
    uint16_t n = 20;
    wifi_ap_record_t recs[20];
    if (esp_wifi_scan_get_ap_records(&n, recs) != ESP_OK) return out;
    for (int i = 0; i < n; i++) {
        std::string s((const char *)recs[i].ssid);
        if (s.empty()) continue;
        bool dup = false;
        for (auto &p : out) if (p.first == s) dup = true;
        if (!dup) out.emplace_back(s, recs[i].rssi);
    }
    return out;
}

static void update_route_info() {
    NetIface f = g_rt.eth_ip ? NetIface::Ethernet : g_rt.wifi_ip ? NetIface::Wifi : NetIface::None;
    g_rt.iface = (int)f;
    esp_netif_t *n = f == NetIface::Ethernet ? s_eth : f == NetIface::Wifi ? s_sta : nullptr;
    esp_netif_ip_info_t ip;
    if (n && esp_netif_get_ip_info(n, &ip) == ESP_OK) {
        char b[16];
        snprintf(b, sizeof b, IPSTR, IP2STR(&ip.ip));
        rt_set_ip(b);
    } else {
        rt_set_ip("");
    }
    if (g_rt.wifi_ip) {
        wifi_ap_record_t ap;
        if (esp_wifi_sta_get_ap_info(&ap) == ESP_OK) g_rt.wifi_rssi = ap.rssi;
    } else {
        g_rt.wifi_rssi = 0;
    }
}

static void net_task(void *) {
    Config c = cfg_get();
    const int64_t boot = now_us();
    int64_t btn_down_since = 0;
    if (CONFIG_TLS_EDGE_BUTTON_GPIO >= 0) {
        gpio_reset_pin((gpio_num_t)CONFIG_TLS_EDGE_BUTTON_GPIO);
        gpio_set_direction((gpio_num_t)CONFIG_TLS_EDGE_BUTTON_GPIO, GPIO_MODE_INPUT);
    }
    for (;;) {
        vTaskDelay(pdMS_TO_TICKS(1000));
        int64_t t = now_us();
        if (s_cfg_dirty.exchange(false)) {
            Config nc = cfg_get();
            bool creds_changed = nc.wifi_ssid != c.wifi_ssid || nc.wifi_pass != c.wifi_pass || nc.net_mode != c.net_mode;
            c = nc;
            if (creds_changed && s_sta_active) { s_sta_active = false; if (s_wifi_inited) esp_wifi_disconnect(); }
        }

        // Ethernet up/down timers for the auto-mode hysteresis.
        if (g_rt.eth_ip) { if (!s_eth_up_since) s_eth_up_since = t; s_eth_down_since = 0; }
        else { if (!s_eth_down_since) s_eth_down_since = t; s_eth_up_since = 0; }

        bool have_creds = !c.wifi_ssid.empty();
        bool eth_board = s_eth != nullptr;
        bool want_sta = false;
        if (have_creds) {
            if (c.net_mode == "wifi" || !eth_board) want_sta = true;
            else if (c.net_mode == "auto") {
                bool eth_down_long = s_eth_down_since && (t - s_eth_down_since) > 15 * 1000000LL && (t - boot) > 10 * 1000000LL;
                bool eth_up_long = s_eth_up_since && (t - s_eth_up_since) > 30 * 1000000LL;
                want_sta = s_sta_active ? !eth_up_long : eth_down_long;
            }
        }

        if (want_sta && !s_sta_active) {
            sta_connect(c);
        } else if (!want_sta && s_sta_active) {
            sta_stop();
        } else if (s_wifi_inited && want_sta && s_sta_active && !g_rt.wifi_ip && s_next_reconnect_us && t > s_next_reconnect_us) {
            s_next_reconnect_us = 0;
            esp_wifi_connect();
        }

        // WiFi credential trial (pushed from the cloud): revert if no IP in 90 s.
        if (c.wifi_trial && s_sta_active) {
            if (g_rt.wifi_ip) {
                cfg_update([](Config &x) { x.wifi_trial = false; x.wifi_prev_ssid.clear(); x.wifi_prev_pass.clear(); });
                c = cfg_get();
                ESP_LOGI(TAG, "New WiFi network confirmed");
            } else if (t - s_sta_started_us > 90 * 1000000LL && !c.wifi_prev_ssid.empty()) {
                ESP_LOGW(TAG, "New WiFi '%s' never connected; reverting to '%s'", c.wifi_ssid.c_str(), c.wifi_prev_ssid.c_str());
                rt_set_error("cloud-pushed WiFi '" + c.wifi_ssid + "' failed; reverted");
                cfg_update([](Config &x) {
                    x.wifi_ssid = x.wifi_prev_ssid; x.wifi_pass = x.wifi_prev_pass;
                    x.wifi_prev_ssid.clear(); x.wifi_prev_pass.clear(); x.wifi_trial = false;
                });
                c = cfg_get();
                s_sta_active = false;
            }
        }

        update_route_info();

        // Setup-mode triggers / exit.
        if (g_rt.net_up()) s_no_ip_since = 0; else if (!s_no_ip_since) s_no_ip_since = t;
        if (!g_rt.setup_mode && s_no_ip_since && t - s_no_ip_since > 120 * 1000000LL)
            net_enter_setup("no network for 2 minutes");
        if (CONFIG_TLS_EDGE_BUTTON_GPIO >= 0) {
            if (gpio_get_level((gpio_num_t)CONFIG_TLS_EDGE_BUTTON_GPIO) == 0) {
                if (!btn_down_since) btn_down_since = t;
                if (t - btn_down_since > 5 * 1000000LL && !g_rt.setup_mode) net_enter_setup("button held 5 s");
            } else {
                btn_down_since = 0;
            }
        }
        if (g_rt.setup_mode && g_rt.net_up() && c.cloud_configured() && g_rt.upload_ok_since_boot &&
            t - s_setup_since > 15 * 60 * 1000000LL) {
            wifi_sta_list_t sl;
            if (!s_wifi_inited || esp_wifi_ap_get_sta_list(&sl) != ESP_OK || sl.num == 0) net_exit_setup();
        }
    }
}

void net_init() {
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    esp_event_handler_register(ETH_EVENT, ESP_EVENT_ANY_ID, on_event, nullptr);
    esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, on_event, nullptr);
    esp_event_handler_register(IP_EVENT, ESP_EVENT_ANY_ID, on_event, nullptr);

    s_eth = glue_eth_start();
    Config c = cfg_get();
    // WiFi driver costs ~40 KB RAM; only bring it up if it can be used.
    if (!s_eth || c.net_mode != "eth" || !c.wifi_ssid.empty() || !c.cloud_configured()) wifi_ensure_init();
    glue_sntp_start(on_time_sync);
    xTaskCreate(net_task, "net", 4096, nullptr, 5, nullptr);
}
