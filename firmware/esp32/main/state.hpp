// Process-wide runtime state shared between tasks. Plain atomics for
// counters/flags; anything string-like goes through the small locked
// helpers below.
#pragma once
#include <atomic>
#include <cstdint>
#include <string>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

enum class NetIface : int { None = 0, Ethernet = 1, Wifi = 2 };

struct Runtime {
    uint32_t boot_count = 0;
    std::atomic<uint32_t> seq{0};

    std::atomic<int> iface{0};             // NetIface of the current default route
    std::atomic<bool> eth_link{false};
    std::atomic<bool> eth_ip{false};
    std::atomic<bool> wifi_ip{false};
    std::atomic<int> wifi_rssi{0};
    std::atomic<bool> time_synced{false};
    std::atomic<bool> time_from_server{false};
    std::atomic<bool> setup_mode{false};

    std::atomic<int64_t> last_serial_ok_us{0};
    std::atomic<int64_t> last_upload_ok_us{0};
    std::atomic<bool> serial_ok_since_boot{false};
    std::atomic<bool> upload_ok_since_boot{false};

    std::atomic<uint32_t> polls_ok{0}, polls_fail{0}, uploads_ok{0}, uploads_fail{0};

    // one-shot requests (console, web, cloud actions)
    std::atomic<bool> req_poll_now{false};
    std::atomic<bool> req_ota_check{false};
    std::atomic<bool> req_upload_now{false};
    std::atomic<bool> req_reboot{false};

    TaskHandle_t uplink_task = nullptr;
    TaskHandle_t poll_task = nullptr;

    bool net_up() const { return eth_ip.load() || wifi_ip.load(); }
};

extern Runtime g_rt;

// Locked string slots
void rt_set_ip(const std::string &ip);
std::string rt_ip();
void rt_set_error(const std::string &e);
std::string rt_error();
std::string rt_mac();

// Wake the uplink task (new data or a request).
void rt_kick_uplink();
