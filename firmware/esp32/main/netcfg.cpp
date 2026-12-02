#include "netcfg.hpp"

#include <cstdio>
#include <cstdlib>

bool parse_ipv4(const std::string &s, uint32_t &out) {
    uint32_t v = 0;
    int parts = 0;
    size_t i = 0;
    while (parts < 4) {
        if (i >= s.size() || s[i] < '0' || s[i] > '9') return false;
        uint32_t part = 0;
        int digits = 0;
        while (i < s.size() && s[i] >= '0' && s[i] <= '9') {
            part = part * 10 + (uint32_t)(s[i] - '0');
            if (++digits > 3 || part > 255) return false;
            i++;
        }
        v = (v << 8) | part;
        parts++;
        if (parts < 4) {
            if (i >= s.size() || s[i] != '.') return false;
            i++;
        }
    }
    if (i != s.size()) return false;
    out = v;
    return true;
}

bool parse_netmask(const std::string &in, uint32_t &out) {
    std::string s = in;
    if (!s.empty() && s[0] == '/') s = s.substr(1);
    if (!s.empty() && s.size() <= 2 && s.find_first_not_of("0123456789") == std::string::npos) {
        int p = atoi(s.c_str());
        if (p < 1 || p > 30) return false;
        out = 0xFFFFFFFFu << (32 - p);
        return true;
    }
    uint32_t m;
    if (!parse_ipv4(s, m)) return false;
    uint32_t inv = ~m;
    if (m == 0 || (inv & (inv + 1)) != 0) return false;   // must be contiguous ones
    if (inv < 3) return false;                            // /31, /32: no room for host + gateway
    out = m;
    return true;
}

std::string ipv4_str(uint32_t v) {
    char b[16];
    snprintf(b, sizeof b, "%u.%u.%u.%u", (unsigned)(v >> 24), (unsigned)((v >> 16) & 255),
             (unsigned)((v >> 8) & 255), (unsigned)(v & 255));
    return b;
}

bool ip_settings_normalize(IpSettings &s, std::string &err) {
    if (s.mode != "dhcp" && s.mode != "static" && s.mode != "fallback") {
        err = "mode must be dhcp, static or fallback";
        return false;
    }
    if (s.mode == "dhcp" && s.ip.empty()) return true;
    uint32_t ip, mask, gw, dns;
    if (!parse_ipv4(s.ip, ip)) { err = "bad IP address"; return false; }
    if (!parse_netmask(s.mask, mask)) { err = "bad netmask (e.g. 255.255.255.0 or 24)"; return false; }
    if (!parse_ipv4(s.gw, gw)) { err = "bad gateway"; return false; }
    uint32_t net = ip & mask, host = ip & ~mask;
    if (host == 0 || host == (~mask)) { err = "IP is the network or broadcast address"; return false; }
    if ((gw & mask) != net) { err = "gateway is not in the IP's subnet"; return false; }
    if (gw == ip) { err = "gateway equals the IP"; return false; }
    uint32_t first = ip >> 24;
    if (first == 0 || first == 127 || first >= 224) { err = "IP is not a usable unicast address"; return false; }
    if (s.dns.empty()) dns = gw;
    else if (!parse_ipv4(s.dns, dns)) { err = "bad DNS server"; return false; }
    s.ip = ipv4_str(ip);
    s.mask = ipv4_str(mask);
    s.gw = ipv4_str(gw);
    s.dns = ipv4_str(dns);
    return true;
}

std::string ip_settings_pack(const IpSettings &s) {
    return s.mode + "," + s.ip + "," + s.mask + "," + s.gw + "," + s.dns;
}

bool ip_settings_unpack(const std::string &p, IpSettings &out) {
    std::string f[5];
    size_t start = 0;
    for (int k = 0; k < 5; k++) {
        size_t c = p.find(',', start);
        if (k < 4 && c == std::string::npos) return false;
        f[k] = p.substr(start, c == std::string::npos ? std::string::npos : c - start);
        start = c + 1;
    }
    out.mode = f[0]; out.ip = f[1]; out.mask = f[2]; out.gw = f[3]; out.dns = f[4];
    return !out.mode.empty();
}
