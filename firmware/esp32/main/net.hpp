// Network manager. Ethernet is primary; WiFi STA is the backup in "auto"
// mode (connects after Ethernet has been down 15 s, disconnects once
// Ethernet has been back 30 s), or the only link in "wifi" mode. Also runs
// the setup hotspot (TLS-Setup-XXXX) and SNTP.
#pragma once
#include <cstdint>
#include <functional>
#include <string>
#include <utility>
#include <vector>

void net_init();
void net_config_changed();                       // re-read WiFi creds / mode
void net_enter_setup(const char *reason);
void net_exit_setup();
void net_on_setup_change(std::function<void(bool on)> cb);
const char *net_iface_name();                    // "eth" | "wifi" | "none"
std::vector<std::pair<std::string, int>> net_wifi_scan();   // (ssid, rssi), setup mode only
std::string net_ap_ssid();

// Ethernet bring-up and addressing state, for the status page, heartbeat
// and console.
struct EthInfo {
    bool board = false, started = false, link = false, ip = false, trial = false;
    std::string err, ip_source, mode, reverted, state;
    int attempts = 0, restarts = 0, phy_addr = -1, phy_link = -1, link_age_s = -1, parks = 0, traffic_restarts = 0;
    uint32_t phy_id = 0;
};
EthInfo net_eth_info();
