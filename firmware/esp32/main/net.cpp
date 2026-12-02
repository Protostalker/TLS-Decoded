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
#include "netcfg.hpp"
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

// Ethernet bring-up / addressing state (written by the net task, read by
// the web/heartbeat/console through net_eth_info()).
#if CONFIG_TLS_EDGE_BOARD_WIFI_ONLY
static constexpr bool kEthBoard = false;
#else
static constexpr bool kEthBoard = true;
#endif
static constexpr int kEthStartTries = 6;           // boot + 5 retries, 60 s apart
static constexpr int kEthRestarts = 5;             // restarts when started but never linked
static constexpr int64_t kNoLinkRestartUs = 90LL * 1000000;
// "Up but useless": Ethernet has link + IP and is the default route, yet
// every upload fails. Seen on WT32-ETH01: DHCP succeeds, then no traffic
// passes. The WiFi backup only reacts to Ethernet losing link/IP, so
// without this the board sits offline indefinitely.
static constexpr int64_t kNoTrafficUs = 120LL * 1000000;       // no upload over Ethernet for this long
static constexpr int64_t kParkMinUs = 5LL * 60 * 1000000;      // first park; doubles up to kParkMaxUs
static constexpr int64_t kParkMaxUs = 60LL * 60 * 1000000;
static constexpr int kIpTrialLinkS = 180;          // cloud-pushed IP change: revert after this long on link without an upload
static std::mutex s_eth_mu;
static std::string s_eth_err, s_ip_reverted;
static int s_eth_attempts = 0, s_eth_restarts = 0, s_phy_addr = -1, s_bmsr_link = -1;
static uint32_t s_phy_id = 0;
static int64_t s_eth_started_at = 0, s_eth_next_try = 0, s_link_since = 0;
static int64_t s_eth_ip_since = 0, s_eth_parked_until = 0, s_last_traffic_restart = 0;
static uint32_t s_fail_base = 0;
static int s_eth_parks = 0, s_eth_traffic_restarts = 0;
static std::atomic<bool> s_eth_ever_link{false};
static std::atomic<bool> s_static_applied{false};
static IpSettings s_ip_cfg;                         // settings the logic below is acting on
static int64_t s_trial_since = 0;
static uint32_t s_trial_uploads = 0;   // uploads_ok when the trial started
static int s_trial_link_s = 0;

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
        if (id == ETHERNET_EVENT_CONNECTED) { g_rt.eth_link = true; s_eth_ever_link = true; ESP_LOGI(TAG, "Ethernet link up"); }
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
            g_rt.req_upload_now = true;   // network (back): don't sit out an upload backoff
            rt_kick_uplink();
            ESP_LOGI(TAG, "Ethernet IP " IPSTR, IP2STR(&e->ip_info.ip));
        } else if (id == IP_EVENT_ETH_LOST_IP) {
            g_rt.eth_ip = false;
        } else if (id == IP_EVENT_STA_GOT_IP) {
            g_rt.wifi_ip = true;
            s_reconnect_backoff_s = 2;
            g_rt.req_upload_now = true;
            rt_kick_uplink();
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

// ── Ethernet addressing ─────────────────────────────────────────────────────

static void eth_apply_static(const IpSettings &ip) {
    esp_err_t e = esp_netif_dhcpc_stop(s_eth);
    if (e != ESP_OK && e != ESP_ERR_ESP_NETIF_DHCP_ALREADY_STOPPED) ESP_LOGW(TAG, "dhcpc stop: %s", esp_err_to_name(e));
    esp_netif_ip_info_t info = {};
    esp_netif_str_to_ip4(ip.ip.c_str(), &info.ip);
    esp_netif_str_to_ip4(ip.mask.c_str(), &info.netmask);
    esp_netif_str_to_ip4(ip.gw.c_str(), &info.gw);
    e = esp_netif_set_ip_info(s_eth, &info);
    if (e != ESP_OK) { ESP_LOGE(TAG, "static IP: %s", esp_err_to_name(e)); return; }
    esp_netif_dns_info_t dns = {};
    dns.ip.type = ESP_IPADDR_TYPE_V4;
    esp_netif_str_to_ip4(ip.dns.c_str(), &dns.ip.u_addr.ip4);
    esp_netif_set_dns_info(s_eth, ESP_NETIF_DNS_MAIN, &dns);
    s_static_applied = true;
    g_rt.eth_ip = true;
    g_rt.req_upload_now = true;
    rt_kick_uplink();
    ESP_LOGW(TAG, "Ethernet static IP %s/%s gw %s dns %s (%s mode)", ip.ip.c_str(), ip.mask.c_str(), ip.gw.c_str(),
             ip.dns.c_str(), ip.mode.c_str());
}

// Back to DHCP (if a static address was in place). Safe with the link down:
// the DHCP client then starts on the next link up.
static void eth_use_dhcp() {
    if (!s_static_applied) return;
    s_static_applied = false;
    g_rt.eth_ip = false;
    esp_netif_ip_info_t zero = {};
    esp_netif_set_ip_info(s_eth, &zero);
    esp_netif_dhcpc_start(s_eth);
}

static void eth_try_start(int attempt) {
    char err[96];
    // Reset before starting: the link-up event can fire during the start
    // itself (immediately in QEMU), and must not be wiped afterwards.
    s_eth_ever_link = false;
    s_static_applied = false;
    s_link_since = 0;
    esp_netif_t *n = glue_eth_start(attempt, err, sizeof err);
    std::lock_guard<std::mutex> l(s_eth_mu);
    s_eth_attempts++;
    s_eth_err = n ? "" : err;
    s_eth = n;
    s_eth_started_at = now_us();
    s_phy_addr = n ? glue_eth_phy_addr() : -1;
}

// Bring-up retries and recovery for a PHY that never reports a link (seen
// on WT32-ETH01 after a software reset: the jack LEDs light, the ESP32 gets
// no link). Each retry power-cycles the PHY clock and probes PHY addresses.
static void eth_stop_now() {
    g_rt.eth_link = false;
    g_rt.eth_ip = false;
    { std::lock_guard<std::mutex> l(s_eth_mu); s_eth = nullptr; }
    glue_eth_stop();
    s_eth_ip_since = 0;
}

static void eth_supervise(int64_t t, const Config &c) {
    if (!kEthBoard) return;
    if (s_eth_parked_until) {
        if (t < s_eth_parked_until) return;
        ESP_LOGW(TAG, "Trying Ethernet again after parking it");
        s_eth_parked_until = 0;
        eth_try_start(1);   // with a PHY clock power-cycle
        return;
    }
    // Traffic check: only while Ethernet carries the default route.
    if (s_eth && g_rt.eth_ip && (NetIface)g_rt.iface.load() == NetIface::Ethernet && cfg_get().cloud_configured()) {
        if (!s_eth_ip_since) { s_eth_ip_since = t; s_fail_base = g_rt.uploads_fail; }
        int64_t last_ok = std::max<int64_t>(g_rt.last_upload_ok_us, s_eth_ip_since);
        static int64_t last_ok_seen = 0;
        if (g_rt.last_upload_ok_us > s_eth_ip_since && g_rt.last_upload_ok_us != last_ok_seen) {
            last_ok_seen = g_rt.last_upload_ok_us;   // a new success over Ethernet: count failures from here
            s_eth_parks = 0;
            s_fail_base = g_rt.uploads_fail;
        }
        if (t - last_ok > kNoTrafficUs && g_rt.uploads_fail - s_fail_base >= 2) {
            Config live = cfg_get();   // c is only refreshed on network changes
            bool wifi_ok = !live.wifi_ssid.empty() && live.net_mode != "eth";
            if (wifi_ok) {
                int64_t park = std::min<int64_t>(kParkMinUs << std::min(s_eth_parks, 4), kParkMaxUs);
                s_eth_parks++;
                ESP_LOGW(TAG, "Ethernet has an IP but no upload got through in %llds; parking it for %lld min and using WiFi",
                         (long long)((t - last_ok) / 1000000), (long long)(park / 60000000));
                rt_set_error("Ethernet had an IP but couldn't reach the cloud; using WiFi, Ethernet retried in " +
                             std::to_string(park / 60000000) + " min");
                eth_stop_now();
                s_eth_parked_until = t + park;
            } else if (!s_last_traffic_restart || t - s_last_traffic_restart > 10LL * 60 * 1000000) {
                // No WiFi to fall back to: a PHY reset is the only lever.
                s_last_traffic_restart = t;
                s_eth_traffic_restarts++;
                ESP_LOGW(TAG, "Ethernet has an IP but no upload got through; restarting Ethernet (no WiFi backup configured)");
                eth_stop_now();
                eth_try_start(1);
            }
            return;
        }
    } else if (!g_rt.eth_ip) {
        s_eth_ip_since = 0;
    }
    if (!s_eth) {
        if (s_eth_attempts < kEthStartTries && t >= s_eth_next_try) {
            ESP_LOGW(TAG, "Retrying Ethernet start (%d/%d)", s_eth_attempts + 1, kEthStartTries);
            eth_try_start(s_eth_attempts);
            s_eth_next_try = t + 60LL * 1000000;
        }
        return;
    }
    if (!s_eth_ever_link && !g_rt.eth_link && t - s_eth_started_at > kNoLinkRestartUs && s_eth_restarts < kEthRestarts) {
        s_eth_restarts++;
        ESP_LOGW(TAG, "No Ethernet link %llds after start; restarting Ethernet with a PHY clock power-cycle (%d/%d)",
                 (long long)((t - s_eth_started_at) / 1000000), s_eth_restarts, kEthRestarts);
        g_rt.eth_link = false;
        g_rt.eth_ip = false;
        s_eth = nullptr;
        glue_eth_stop();
        eth_try_start(s_eth_restarts);
        return;
    }
    // MII status for diagnostics (BMSR bit 2 = link, PHYID1/2 = vendor id).
    static int64_t last_phy_read = 0;
    if (t - last_phy_read > 5 * 1000000LL) {
        last_phy_read = t;
        uint32_t bmsr = 0, id1 = 0, id2 = 0;
        bool ok = glue_eth_read_phy(1, &bmsr) && glue_eth_read_phy(2, &id1) && glue_eth_read_phy(3, &id2);
        std::lock_guard<std::mutex> l(s_eth_mu);
        s_bmsr_link = ok ? (int)((bmsr >> 2) & 1) : -1;
        s_phy_id = ok ? ((id1 << 16) | id2) : 0;
        s_phy_addr = glue_eth_phy_addr();
    }
}

static void eth_addressing(int64_t t, Config &c) {
    if (!s_eth) return;
    if (c.eth_ip != s_ip_cfg) {                // settings changed: start over from DHCP
        eth_use_dhcp();
        s_ip_cfg = c.eth_ip;
        s_link_since = g_rt.eth_link ? t : 0;
        s_trial_since = 0;
        s_trial_link_s = 0;
    }
    if (!g_rt.eth_link) {
        s_link_since = 0;
        if (s_static_applied) {                 // re-decided on the next link up
            if (s_ip_cfg.mode == "static") { s_static_applied = false; g_rt.eth_ip = false; }
            else eth_use_dhcp();
        }
    } else {
        if (!s_link_since) s_link_since = t;
        bool want_static = s_ip_cfg.mode == "static" ||
                           (s_ip_cfg.mode == "fallback" && !g_rt.eth_ip && t - s_link_since > kFallbackAfterS * 1000000LL);
        if (want_static && !s_static_applied) {
            if (s_ip_cfg.mode == "fallback") ESP_LOGW(TAG, "No DHCP lease %ds after link up; using the static fallback", kFallbackAfterS);
            eth_apply_static(s_ip_cfg);
        }
    }

    // Trial of cloud-pushed settings: confirmed by an upload over Ethernet,
    // reverted after kIpTrialLinkS seconds of link time without one.
    if (c.eth_ip_trial) {
        if (!s_trial_since) { s_trial_since = t; s_trial_uploads = g_rt.uploads_ok; }
        if (g_rt.eth_link) s_trial_link_s++;
        // +2: the upload whose response carried the new settings may still
        // complete after this point; it proves nothing about them.
        if ((NetIface)g_rt.iface.load() == NetIface::Ethernet && g_rt.uploads_ok >= s_trial_uploads + 2) {
            ESP_LOGI(TAG, "New Ethernet IP settings confirmed");
            cfg_update([](Config &x) { x.eth_ip_trial = false; x.eth_ip_prev.clear(); });
            c = cfg_get();
            s_trial_since = 0;
            s_trial_link_s = 0;
        } else if (s_trial_link_s > kIpTrialLinkS) {
            IpSettings prev;
            if (!ip_settings_unpack(c.eth_ip_prev, prev)) prev = IpSettings();
            std::string bad = ip_settings_pack(c.eth_ip);
            ESP_LOGW(TAG, "Cloud-pushed Ethernet settings (%s) never reached the cloud; reverting to %s", bad.c_str(), prev.mode.c_str());
            rt_set_error("cloud-pushed Ethernet IP settings failed; reverted to " + prev.mode);
            { std::lock_guard<std::mutex> l(s_eth_mu); s_ip_reverted = bad; }
            cfg_update([&](Config &x) { x.eth_ip = prev; x.eth_ip_trial = false; x.eth_ip_prev.clear(); });
            c = cfg_get();
        }
    }
}

EthInfo net_eth_info() {
    EthInfo i;
    Config c = cfg_get();
    std::lock_guard<std::mutex> l(s_eth_mu);
    i.board = kEthBoard;
    i.started = s_eth != nullptr;
    i.err = s_eth_err;
    i.attempts = s_eth_attempts;
    i.restarts = s_eth_restarts;
    i.phy_addr = s_phy_addr;
    i.phy_id = s_phy_id;
    i.phy_link = s_bmsr_link;
    i.link = g_rt.eth_link;
    i.ip = g_rt.eth_ip;
    i.ip_source = !g_rt.eth_ip ? "" : s_static_applied ? "static" : "dhcp";   // from state, not events (no race)
    i.mode = c.eth_ip.mode;
    i.trial = c.eth_ip_trial;
    i.reverted = s_ip_reverted;
    i.link_age_s = s_link_since ? (int)((now_us() - s_link_since) / 1000000) : -1;
    char b[160];
    int64_t parked = s_eth_parked_until ? (s_eth_parked_until - now_us()) / 1000000 : 0;
    i.parks = s_eth_parks;
    i.traffic_restarts = s_eth_traffic_restarts;
    if (!i.board) i.state = "not on this board";
    else if (parked > 0) {
        snprintf(b, sizeof b, "parked: had an IP but no traffic reached the cloud; retrying in %lld s (using WiFi)", (long long)parked);
        i.state = b;
    } else if (!i.started) {
        snprintf(b, sizeof b, "not started: %s (%d attempt%s)", i.err.c_str(), i.attempts, i.attempts == 1 ? "" : "s");
        i.state = b;
    } else if (!i.link) {
        if (i.phy_id && i.phy_id != 0xFFFFFFFFu)
            snprintf(b, sizeof b, "no link (PHY 0x%08lX at addr %d answers%s; check cable and switch port)", (unsigned long)i.phy_id,
                     i.phy_addr, i.phy_link == 1 ? ", but reports link up" : "");
        else
            snprintf(b, sizeof b, "no link, PHY not answering on MDIO (addr %d)", i.phy_addr);
        i.state = b;
    } else if (!i.ip) {
        if (i.mode == "fallback")
            snprintf(b, sizeof b, "link up, waiting for DHCP (%d s; static fallback after %d s)", i.link_age_s, kFallbackAfterS);
        else if (i.mode == "static")
            snprintf(b, sizeof b, "link up, applying static IP");
        else
            snprintf(b, sizeof b, "link up, waiting for DHCP (%d s)", i.link_age_s);
        i.state = b;
    } else {
        i.state = "up (" + (i.ip_source.empty() ? std::string("dhcp") : i.ip_source) + ")";
    }
    return i;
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

        eth_supervise(t, c);
        eth_addressing(t, c);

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

    Config c = cfg_get();
    s_ip_cfg = c.eth_ip;
    if (kEthBoard) eth_try_start(0);
    s_eth_next_try = now_us() + 30LL * 1000000;
    // WiFi driver costs ~40 KB RAM; only bring it up if it can be used.
    if (!s_eth || c.net_mode != "eth" || !c.wifi_ssid.empty() || !c.cloud_configured()) wifi_ensure_init();
    glue_sntp_start(on_time_sync);
    xTaskCreate(net_task, "net", 4096, nullptr, 5, nullptr);
}
