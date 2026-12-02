#include "console.hpp"

#include <string>
#include <vector>
#include "config.hpp"
#include "driver/uart.h"
#include "esp_app_desc.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "net.hpp"
#include "polldiag.hpp"
#include "serial_poller.hpp"
#include "state.hpp"
#include "store.hpp"

static const uart_port_t PORT = UART_NUM_0;

static std::vector<std::string> tokenize(const std::string &line) {
    std::vector<std::string> out;
    std::string cur;
    bool q = false, have = false;
    for (char ch : line) {
        if (ch == '"') { q = !q; have = true; continue; }
        if (!q && (ch == ' ' || ch == '\t')) { if (have) { out.push_back(cur); cur.clear(); have = false; } continue; }
        cur += ch;
        have = true;
    }
    if (have) out.push_back(cur);
    return out;
}

static void print_status() {
    Config c = cfg_get();
    printf("\nTLS edge %s  boot #%u  uptime %llds\n", esp_app_get_description()->version, (unsigned)g_rt.boot_count,
           (long long)(esp_timer_get_time() / 1000000));
    printf("  cloud   %s  device %s  token %s\n", c.cloud_url.c_str(), c.device_id.empty() ? "(unset)" : c.device_id.c_str(),
           c.token.empty() ? "(unset)" : "(set)");
    printf("  net     mode=%s  active=%s  ip=%s  eth_link=%d  wifi=%s rssi=%d  setup=%d\n", c.net_mode.c_str(),
           net_iface_name(), rt_ip().c_str(), (int)g_rt.eth_link.load(), c.wifi_ssid.empty() ? "(none)" : c.wifi_ssid.c_str(),
           g_rt.wifi_rssi.load(), (int)g_rt.setup_mode.load());
    {
        EthInfo e = net_eth_info();
        printf("  eth     %s  ip mode=%s%s\n", e.state.c_str(), c.eth_ip.mode.c_str(), c.eth_ip_trial ? " (on trial)" : "");
        if (c.eth_ip.uses_static())
            printf("          static %s/%s gw %s dns %s\n", c.eth_ip.ip.c_str(), c.eth_ip.mask.c_str(), c.eth_ip.gw.c_str(), c.eth_ip.dns.c_str());
    }
    printf("  serial  %s (configured %s)  LAN actions %s\n", uart_desc(serial_baud(), serial_format()).c_str(),
           uart_desc(c.serial_baud, c.serial_format).c_str(), c.local_actions ? "on" : "off");
    printf("  poll    every %us  cmds=", (unsigned)c.poll_interval_s);
    for (auto &s : c.commands) printf("%s ", s.c_str());
    printf(" ok=%u fail=%u\n", (unsigned)g_rt.polls_ok, (unsigned)g_rt.polls_fail);
    printf("  upload  every %us  ok=%u fail=%u  buffered=%u dropped=%u\n", (unsigned)c.upload_interval_s,
           (unsigned)g_rt.uploads_ok, (unsigned)g_rt.uploads_fail, (unsigned)store_pending(), (unsigned)store_dropped());
    printf("  time    %s   heap %u (min %u)\n", g_rt.time_synced ? "synced" : "not synced",
           (unsigned)esp_get_free_heap_size(), (unsigned)esp_get_minimum_free_heap_size());
    std::string e = rt_error();
    if (!e.empty()) printf("  last error: %s\n", e.c_str());
}

static void help() {
    printf("\nCommands:\n"
           "  status                              show state\n"
           "  cloud <url> <device_id> <token>     set cloud credentials (from Admin -> Devices)\n"
           "  wifi \"<ssid>\" [\"<password>\"]        set WiFi (backup to Ethernet in auto mode)\n"
           "  wifi off                            forget WiFi\n"
           "  net auto|eth|wifi                   Ethernet+WiFi backup / Ethernet only / WiFi only\n"
           "  ip dhcp                             Ethernet address from DHCP (default)\n"
           "  ip static <ip> <mask> <gw> [dns]    Ethernet static address (mask 255.255.255.0 or 24)\n"
           "  ip fallback <ip> <mask> <gw> [dns]  DHCP first, that static address if no lease in 30 s\n"
           "  poll <seconds> | upload <seconds>   intervals\n"
           "  cmds I20100 [I20200 ...]            console report commands (I-reports only)\n"
           "  baud 9600                           console serial baud (applied at the next poll)\n"
           "  format 8N1|7E1|7O1                  console data format (applied at the next poll)\n"
           "  pollnow | uploadnow | ota           do it now\n"
           "  diag                                last poll: result, line errors, bytes sent, hex dump\n"
           "  scan                                try the first command at every baud/format (1-3 min)\n"
           "  setup | setup off                   open/close the setup hotspot\n"
           "  reboot | factory                    restart / erase all settings\n");
}

static void handle(const std::string &line) {
    auto t = tokenize(line);
    if (t.empty()) return;
    const std::string &c = t[0];
    if (c == "help" || c == "?") help();
    else if (c == "status") print_status();
    else if (c == "cloud" && t.size() == 4) {
        cfg_update([&](Config &x) { x.cloud_url = t[1]; x.device_id = t[2]; x.token = t[3]; });
        printf("Saved cloud settings.\n");
        g_rt.req_upload_now = true;
        rt_kick_uplink();
    } else if (c == "wifi" && t.size() >= 2) {
        if (t[1] == "off") cfg_update([](Config &x) { x.wifi_ssid.clear(); x.wifi_pass.clear(); x.wifi_trial = false; });
        else cfg_update([&](Config &x) { x.wifi_ssid = t[1]; x.wifi_pass = t.size() > 2 ? t[2] : ""; x.wifi_trial = false; });
        net_config_changed();
        printf("Saved WiFi.\n");
    } else if (c == "net" && t.size() == 2 && (t[1] == "auto" || t[1] == "eth" || t[1] == "wifi")) {
        cfg_update([&](Config &x) { x.net_mode = t[1]; });
        net_config_changed();
        printf("Network mode %s (reboot recommended when switching to/from eth-only).\n", t[1].c_str());
    } else if (c == "ip" && t.size() >= 2) {
        IpSettings n;
        n.mode = t[1];
        if (n.mode == "dhcp" && t.size() == 2) {
            n = cfg_get().eth_ip;   // keep the static values for a later switch back
            n.mode = "dhcp";
        } else if ((n.mode == "static" || n.mode == "fallback") && (t.size() == 5 || t.size() == 6)) {
            n.ip = t[2]; n.mask = t[3]; n.gw = t[4]; n.dns = t.size() == 6 ? t[5] : "";
        } else {
            printf("Usage: ip dhcp | ip static|fallback <ip> <mask> <gw> [dns]\n");
            return;
        }
        std::string err;
        if (!ip_settings_normalize(n, err)) { printf("Rejected: %s\n", err.c_str()); return; }
        cfg_update([&](Config &x) { x.eth_ip = n; x.eth_ip_trial = false; x.eth_ip_prev.clear(); });
        net_config_changed();
        printf("Ethernet IP: %s%s\n", n.mode.c_str(), n.uses_static() ? (" " + n.ip + "/" + n.mask + " gw " + n.gw + " dns " + n.dns).c_str() : "");
    } else if (c == "poll" && t.size() == 2) {
        int v = atoi(t[1].c_str());
        if (v < 30) { printf("min 30\n"); return; }
        cfg_update([&](Config &x) { x.poll_interval_s = (uint32_t)v; });
        printf("OK\n");
    } else if (c == "upload" && t.size() == 2) {
        int v = atoi(t[1].c_str());
        if (v < 10) { printf("min 10\n"); return; }
        cfg_update([&](Config &x) { x.upload_interval_s = (uint32_t)v; });
        printf("OK\n");
    } else if (c == "cmds" && t.size() >= 2) {
        std::vector<std::string> cmds;
        for (size_t i = 1; i < t.size(); i++) {
            if (!is_inquiry_command(t[i].c_str())) { printf("Rejected %s: only read-only I-reports\n", t[i].c_str()); return; }
            cmds.push_back(t[i]);
        }
        cfg_update([&](Config &x) { x.commands = cmds; });
        printf("OK\n");
    } else if (c == "baud" && t.size() == 2) {
        int v = atoi(t[1].c_str());
        if (v < 1200 || v > 115200) { printf("1200-115200\n"); return; }
        cfg_update([&](Config &x) { x.serial_baud = (uint32_t)v; });
        printf("Saved; applied at the next poll (try 'pollnow').\n");
    } else if (c == "format" && t.size() == 2) {
        SerFmt f;
        if (!serfmt_parse(t[1], f)) { printf("8N1, 7E1 or 7O1\n"); return; }
        cfg_update([&](Config &x) { x.serial_format = f; });
        printf("Saved %s; applied at the next poll (try 'pollnow').\n", serfmt_name(f));
    } else if (c == "pollnow") {
        if (pd_request_poll()) printf("Polling... type 'diag' in a few seconds.\n");
        else printf("A poll was requested less than 10 s ago; wait a moment.\n");
    } else if (c == "diag") pd_print_last();
    else if (c == "scan") {
        if (pd_request_scan()) printf("Serial scan queued (1-3 minutes). Progress is logged; 'diag' or the status page shows results.\n");
        else printf("A scan is already queued or running.\n");
    }
    else if (c == "uploadnow") { g_rt.req_upload_now = true; rt_kick_uplink(); }
    else if (c == "ota") { g_rt.req_ota_check = true; rt_kick_uplink(); printf("Firmware check requested.\n"); }
    else if (c == "setup") { if (t.size() > 1 && t[1] == "off") net_exit_setup(); else net_enter_setup("console"); }
    else if (c == "reboot") { printf("Rebooting...\n"); fflush(stdout); vTaskDelay(pdMS_TO_TICKS(200)); esp_restart(); }
    else if (c == "factory") { cfg_factory_reset(); printf("Settings erased. Rebooting.\n"); vTaskDelay(500); esp_restart(); }
    else printf("Unknown command. Type help.\n");
}

static void console_task(void *) {
    if (!uart_is_driver_installed(PORT)) uart_driver_install(PORT, 512, 0, 0, nullptr, 0);
    std::string line;
    uint8_t ch;
    printf("\nType 'help' for setup commands.\n");
    for (;;) {
        if (uart_read_bytes(PORT, &ch, 1, pdMS_TO_TICKS(200)) != 1) continue;
        if (ch == '\r' || ch == '\n') {
            if (!line.empty()) { printf("\n"); handle(line); line.clear(); }
            printf("> ");
            fflush(stdout);
        } else if (ch == 8 || ch == 127) {
            if (!line.empty()) { line.pop_back(); printf("\b \b"); }
        } else if (line.size() < 256 && ch >= 32) {
            line += (char)ch;
            putchar(ch);   // echo
        }
        fflush(stdout);
    }
}

void console_start() { xTaskCreate(console_task, "console", 4096, nullptr, 2, nullptr); }
