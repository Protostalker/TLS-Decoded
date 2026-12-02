// Host unit test for main/netcfg.cpp (Ethernet static IP settings).
//   g++ -std=c++17 -fsanitize=address,undefined -I../main test_netcfg.cpp ../main/netcfg.cpp -o t && ./t
#include <cassert>
#include <cstdio>
#include "netcfg.hpp"

static bool ok(const char *mode, const char *ip, const char *mask, const char *gw, const char *dns, IpSettings *out = nullptr) {
    IpSettings s; s.mode = mode; s.ip = ip; s.mask = mask; s.gw = gw; s.dns = dns;
    std::string err;
    bool r = ip_settings_normalize(s, err);
    if (out) *out = s;
    return r;
}

int main() {
    uint32_t v;
    assert(parse_ipv4("192.168.0.69", v) && v == 0xC0A80045);
    assert(!parse_ipv4("192.168.0", v) && !parse_ipv4("192.168.0.256", v) && !parse_ipv4("192.168.0.1.", v));
    assert(!parse_ipv4(" 192.168.0.1", v) && !parse_ipv4("1.2.3.4x", v) && !parse_ipv4("", v) && !parse_ipv4("1..2.3", v));
    assert(parse_netmask("24", v) && v == 0xFFFFFF00 && parse_netmask("/16", v) && v == 0xFFFF0000);
    assert(parse_netmask("255.255.255.0", v) && v == 0xFFFFFF00);
    assert(!parse_netmask("255.0.255.0", v) && !parse_netmask("0.0.0.0", v) && !parse_netmask("32", v) && !parse_netmask("255.255.255.255", v));

    IpSettings s;
    assert(ok("static", "192.168.0.69", "24", "192.168.0.1", "", &s));
    assert(s.mask == "255.255.255.0" && s.dns == "192.168.0.1");   // normalized, DNS defaults to gateway
    assert(ok("fallback", "10.0.2.20", "255.255.255.0", "10.0.2.2", "8.8.8.8", &s) && s.dns == "8.8.8.8");
    assert(ok("dhcp", "", "", "", ""));
    assert(!ok("static", "", "", "", ""));
    assert(!ok("static", "192.168.0.69", "24", "192.168.1.1", ""));     // gateway outside subnet
    assert(!ok("static", "192.168.0.0", "24", "192.168.0.1", ""));      // network address
    assert(!ok("static", "192.168.0.255", "24", "192.168.0.1", ""));    // broadcast
    assert(!ok("static", "192.168.0.1", "24", "192.168.0.1", ""));      // gw == ip
    assert(!ok("static", "127.0.0.5", "8", "127.0.0.1", ""));
    assert(!ok("manual", "192.168.0.69", "24", "192.168.0.1", ""));

    IpSettings a; a.mode = "static"; a.ip = "1.2.3.4"; a.mask = "255.0.0.0"; a.gw = "1.0.0.1"; a.dns = "";
    IpSettings b;
    assert(ip_settings_unpack(ip_settings_pack(a), b) && a == b);
    IpSettings d; assert(ip_settings_unpack(ip_settings_pack(d), b) && b == d && b.mode == "dhcp");
    assert(!ip_settings_unpack("", b));
    puts("netcfg ok");
}
