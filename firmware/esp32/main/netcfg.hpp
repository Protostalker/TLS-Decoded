// Ethernet IP addressing settings: plain data + validation, no ESP-IDF
// dependencies (host-tested in test/test_netcfg.cpp).
#pragma once
#include <cstdint>
#include <string>

// dhcp      : DHCP only (default)
// static    : always the static address below
// fallback  : DHCP first; static if no lease within kFallbackAfterS of link up
struct IpSettings {
    std::string mode = "dhcp";
    std::string ip, mask, gw, dns;   // dotted quads; dns optional (defaults to gw)

    bool operator==(const IpSettings &o) const {
        return mode == o.mode && ip == o.ip && mask == o.mask && gw == o.gw && dns == o.dns;
    }
    bool operator!=(const IpSettings &o) const { return !(*this == o); }
    bool uses_static() const { return mode == "static" || mode == "fallback"; }
};

static constexpr int kFallbackAfterS = 30;

// "192.168.0.69" -> host-order u32. Strict: four 0-255 parts, digits only.
bool parse_ipv4(const std::string &s, uint32_t &out);
// Accepts "255.255.255.0" or a prefix length ("24" or "/24").
bool parse_netmask(const std::string &s, uint32_t &out);
std::string ipv4_str(uint32_t host_order);

// Validate and normalize (mask -> dotted quad, empty dns -> gw). Returns
// false with a short reason in `err`. For mode "dhcp" the address fields
// may be empty (they are kept as-is so a later switch back is easy).
bool ip_settings_normalize(IpSettings &s, std::string &err);

// "mode,ip,mask,gw,dns" round trip (stored in NVS for the cloud-push trial).
std::string ip_settings_pack(const IpSettings &s);
bool ip_settings_unpack(const std::string &packed, IpSettings &out);
