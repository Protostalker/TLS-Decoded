// Network manager. Ethernet is primary; WiFi STA is the backup in "auto"
// mode (connects after Ethernet has been down 15 s, disconnects once
// Ethernet has been back 30 s), or the only link in "wifi" mode. Also runs
// the setup hotspot (TLS-Setup-XXXX) and SNTP.
#pragma once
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
