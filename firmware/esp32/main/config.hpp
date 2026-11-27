// Device configuration: compiled-in defaults, persisted in NVS, updatable
// over USB serial, from the setup hotspot page, or by the cloud (ingest
// response "config", applied when the cloud's config_version is newer).
#pragma once
#include <cstdint>
#include <functional>
#include <string>
#include <vector>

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

    // polling / upload
    uint32_t poll_interval_s = 300;
    uint32_t upload_interval_s = 60;
    uint32_t ota_check_interval_s = 3600;
    std::vector<std::string> commands{"I20100"};
    uint32_t serial_baud = 9600;
    uint32_t serial_timeout_ms = 8000;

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
