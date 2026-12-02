// Device configuration: compiled-in defaults, persisted in NVS, updatable
// over USB serial, from the setup hotspot page, or by the cloud (ingest
// response "config", applied when the cloud's config_version is newer).
#pragma once
#include <cstdint>
#include <functional>
#include <string>
#include <vector>
#include "netcfg.hpp"
#include "serial_diag.hpp"

struct cJSON;

struct Config {
    // cloud
    std::string cloud_url;     // https://gasdash.example.com (no trailing slash)
    std::string device_id;     // tlsd-xxxxxxxx
    std::string token;
    int32_t config_version = 0;

    // network
    std::string net_mode = "auto";   // auto (eth, wifi backup) | eth | wifi
    std::string wifi_ssid, wifi_pass;
    // Previous WiFi creds while a cloud-pushed change is on trial (see net.cpp).
    std::string wifi_prev_ssid, wifi_prev_pass;
    bool wifi_trial = false;
    std::string ap_pass;
    // Ethernet addressing: dhcp (default) | static | fallback (DHCP first,
    // static if no lease within 30 s). WiFi always uses DHCP.
    IpSettings eth_ip;
    // Previous Ethernet settings while a cloud-pushed change is on trial
    // (see net.cpp): reverted if the cloud can't be reached with the new ones.
    std::string eth_ip_prev;
    bool eth_ip_trial = false;

    // polling / upload
    uint32_t poll_interval_s = 300;
    uint32_t upload_interval_s = 60;
    uint32_t ota_check_interval_s = 3600;
    std::vector<std::string> commands{"I20100"};
    uint32_t serial_baud = 9600;
    uint32_t serial_timeout_ms = 8000;
    SerFmt serial_format = SerFmt::F8N1;   // 8N1 | 7E1 | 7O1

    // LAN status page actions (Poll now, Serial scan). Cloud-set: the cloud
    // defaults it to on for dev/pilot devices and off for stable. Off until
    // the cloud says otherwise.
    bool local_actions = false;

    bool cloud_configured() const { return !cloud_url.empty() && !device_id.empty() && !token.empty(); }
};

void cfg_init();                         // load from NVS (after nvs_flash_init)
Config cfg_get();                        // thread-safe copy
void cfg_update(const std::function<void(Config &)> &fn);   // mutate + persist
void cfg_factory_reset();

// Apply a cloud "config" object. Returns true if network settings changed
// (caller should poke the network manager).
bool cfg_apply_cloud(const cJSON *cfg, int32_t version);

// True for read-only TLS inquiry commands (I20100, 200). Never 'S' commands.
bool is_inquiry_command(const char *cmd);

// Small persistent counters/flags outside the main config blob.
uint32_t nvs_get_u32_or(const char *key, uint32_t def);
void nvs_set_u32_now(const char *key, uint32_t v);
std::string nvs_get_str_or(const char *key, const std::string &def);
void nvs_set_str_now(const char *key, const std::string &v);
