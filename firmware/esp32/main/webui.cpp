// Local web UI.
//   On the station LAN (Ethernet/WiFi STA): status page, /status.json and
//   /diag.json for on-site troubleshooting, plus two actions that only read
//   the console (POST /poll, POST /scan; need local_actions and the
//   X-TLS-Edge header). No settings, no secrets, no command strings.
//   On the setup hotspot (192.168.4.1, setup mode only): the setup form
//   (cloud URL, device ID, token, WiFi, network mode) plus a tiny DNS
//   server so phones pop the page up automatically (captive portal).
#include "webui.hpp"

#include <arpa/inet.h>
#include <lwip/sockets.h>
#include <cstring>
#include <string>
#include "cJSON.h"
#include "config.hpp"
#include "esp_app_desc.h"
#include "esp_http_server.h"
#include "esp_log.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "health.hpp"
#include "net.hpp"
#include "polldiag.hpp"
#include "state.hpp"
#include "store.hpp"

static const char *TAG = "webui";
static httpd_handle_t s_httpd = nullptr;
static TaskHandle_t s_dns_task = nullptr;
static volatile bool s_dns_run = false;

static std::string esc(const std::string &s) {
    std::string o;
    for (char c : s) {
        switch (c) {
            case '&': o += "&amp;"; break;
            case '<': o += "&lt;"; break;
            case '>': o += "&gt;"; break;
            case '"': o += "&quot;"; break;
            default: o += c;
        }
    }
    return o;
}

// Was this request received on the setup hotspot interface?
static bool from_ap(httpd_req_t *req) {
    if (!g_rt.setup_mode) return false;
    int fd = httpd_req_to_sockfd(req);
    struct sockaddr_in6 a = {};
    socklen_t len = sizeof a;
    if (getsockname(fd, (struct sockaddr *)&a, &len) != 0) return false;
    uint32_t ip4 = 0;
    if (a.sin6_family == AF_INET6) memcpy(&ip4, &a.sin6_addr.un.u32_addr[3], 4);
    else ip4 = ((struct sockaddr_in *)&a)->sin_addr.s_addr;
    return ip4 == htonl(0xC0A80401);   // 192.168.4.1
}

static const char *PAGE_HEAD =
    "<!doctype html><html><head><meta name=viewport content='width=device-width,initial-scale=1'>"
    "<title>TLS edge</title><style>body{font-family:system-ui,sans-serif;background:#0f1117;color:#e2e8f0;"
    "max-width:760px;margin:0 auto;padding:16px}h1{font-size:18px}h2{font-size:15px;margin:20px 0 6px}"
    "td{padding:4px 8px;font-size:14px;vertical-align:top}"
    "td:first-child{color:#94a3b8}input,select{width:100%;padding:8px;margin:4px 0 12px;background:#161b27;color:#e2e8f0;"
    "border:1px solid #2d3348;border-radius:6px;box-sizing:border-box}button{background:#3b82f6;color:#fff;border:0;"
    "padding:10px 16px;border-radius:6px;font-weight:600}button:disabled{opacity:.5}.bad{color:#fca5a5}.ok{color:#86efac}"
    ".warn{color:#fde68a}small{color:#94a3b8}"
    "table.t{border-collapse:collapse;width:100%}table.t td,table.t th{font-size:12px;padding:3px 6px;text-align:left;"
    "border-top:1px solid #1e2130}table.t th{color:#64748b;font-weight:600}table.t td:first-child{color:inherit}"
    "pre{font:12px ui-monospace,monospace;background:#0b0d12;padding:8px;border-radius:6px;overflow:auto;max-height:360px}"
    ".best{background:#14532d}</style></head><body>";

static std::string row(const char *k, const std::string &v, const char *cls = "", const char *id = nullptr) {
    return std::string("<tr><td>") + k + "</td><td class='" + cls + "'" + (id ? std::string(" id=") + id : "") + ">" + esc(v) + "</td></tr>";
}

// Client side of the status page: refreshes from /diag.json (status, last
// poll, raw bytes, recent polls, scan) instead of reloading the page, and
// drives the Poll now / Serial scan buttons. POSTs carry X-TLS-Edge: 1,
// which a cross-site form post can't add.
static const char *PAGE_JS = R"JS(<script>
const $=i=>document.getElementById(i);let fastUntil=0,tm=null;
const E=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
function ago(s){return s==null?'never':s+' s ago'}
function when(d,r){return r.ts?new Date(r.ts*1000).toLocaleTimeString():Math.round((d.uptime_ms-r.uptime_ms)/1000)+' s ago'}
function cls(r){return r.ok?'ok':(r.error_code==='loopback'?'warn':'bad')}
async function act(path,okMsg,ms){const b=$('b'+path.slice(1));if(b)b.disabled=true;
 try{const r=await fetch(path,{method:'POST',headers:{'X-TLS-Edge':'1'}});
  $('msg').textContent=r.status==202?okMsg:r.status==429?'Wait 10 s between polls.':r.status==409?'A scan is already running.':'Not allowed (HTTP '+r.status+').';
  if(r.status==202)fastUntil=Date.now()+ms;}catch(e){$('msg').textContent='Request failed.'}
 setTimeout(()=>{if(b)b.disabled=false},3000);refresh()}
function hexdump(lp){const h=lp.raw_hex?lp.raw_hex.split(' '):[],t=lp.raw_text||'';let o='';
 for(let i=0;i<h.length;i+=16){const a=h.slice(i,i+16).join(' ');const s=t.substr(i,16).replace(/[\r\n\t]/g,'.');
  o+=i.toString(16).padStart(4,'0')+'  '+a.padEnd(47)+'  '+s+'\n'}return o||'(no bytes)'}
function render(d){const st=d.status||{};
 $('s_ser').textContent=ago(st.last_serial_ok_age_s);$('s_ser').className=st.last_serial_ok_age_s!=null?'ok':'bad';
 $('s_up').textContent=ago(st.last_upload_ok_age_s);$('s_up').className=st.last_upload_ok_age_s!=null?'ok':'bad';
 $('s_buf').textContent=(st.buffer_depth??'?')+(st.buffer_dropped?'  (dropped '+st.buffer_dropped+')':'');
 if(st.eth){$('s_eth').textContent=st.eth.state;$('s_eth').className=/^up/.test(st.eth.state)?'ok':'bad'}
 $('s_net').textContent=(st.net||'?')+'  '+(st.ip||'')+(st.eth_link?'  (Ethernet link up)':'  (no Ethernet link)');
 $('s_polls').textContent=(st.polls_ok??'?')+' / '+(st.polls_fail??'?');$('s_err').textContent=st.last_error||'';
 $('s_uart').textContent=d.uart+(d.uart!==d.uart_configured?' (configured '+d.uart_configured+')':'');
 const te=d.uart_errs_total||{};$('s_lerr').textContent='frame '+te.frame_err+', parity '+te.parity_err+', break '+te.break_cnt+', fifo ovf '+te.fifo_ovf+', buf full '+te.buf_full;
 $('actions').style.display=d.local_actions?'':'none';$('noact').style.display=d.local_actions?'none':'';
 const lp=d.last_poll;
 if(lp){$('lp').innerHTML='<table>'+
  '<tr><td>Time</td><td>'+E(when(d,lp))+' &middot; '+E(lp.cmd)+' &middot; attempt '+E(lp.attempt)+' &middot; '+E(lp.duration_ms)+' ms</td></tr>'+
  '<tr><td>Result</td><td class='+cls(lp)+'>'+E(lp.ok?'OK':'FAILED')+' ('+E(lp.error_code||'?')+')'+(lp.message?'<br>'+E(lp.message):(lp.error?'<br>'+E(lp.error):''))+'</td></tr>'+
  '<tr><td>Bytes</td><td>'+E(lp.rx_len??lp.raw_len)+' received'+(lp.echo?' (echo of our command)':'')+', first byte '+(lp.first_byte_ms>=0?E(lp.first_byte_ms)+' ms after TX':'never')+'</td></tr>'+
  '<tr><td>Line errors</td><td>frame '+E(lp.frame_err)+', parity '+E(lp.parity_err)+', break '+E(lp.break_cnt)+', fifo ovf '+E(lp.fifo_ovf)+', buf full '+E(lp.buf_full)+'</td></tr>'+
  '<tr><td>Sent</td><td><code>'+E(lp.tx_hex)+'</code> at '+E(lp.uart)+'</td></tr></table>';
  $('raw').textContent=hexdump(lp);$('rawlen').textContent=lp.raw_len>512?' (first 512 of '+lp.raw_len+' bytes)':' ('+lp.raw_len+' bytes)';
  $('rawtext').textContent=lp.raw_text||'';}
 $('recent').innerHTML='<tr><th>Time</th><th>Cmd</th><th>Result</th><th>Bytes</th><th>First byte</th><th>Frame err</th><th>ms</th></tr>'+
  (d.recent||[]).map(r=>'<tr><td>'+E(when(d,r))+'</td><td>'+E(r.cmd)+'</td><td class='+cls(r)+'>'+E(r.error_code||(r.ok?'ok':'failed'))+
  '</td><td>'+E(r.rx_len??'')+'</td><td>'+(r.first_byte_ms>=0?E(r.first_byte_ms)+' ms':'-')+'</td><td>'+E(r.frame_err??'')+'</td><td>'+E(r.duration_ms)+'</td></tr>').join('');
 const sc=d.scan||{};let sh='';
 if(sc.state==='queued'||sc.state==='running')sh='<p class=warn>Scan '+E(sc.state)+': '+E(sc.done)+' / '+E(sc.total)+' combinations. Scheduled polls are paused.</p>';
 else if(sc.state==='done')sh='<p>'+(sc.best?'<span class=ok>Best: '+E(sc.best)+'</span>. Apply it from the cloud (Admin &rarr; Devices &rarr; Diagnostics).':'<span class=bad>No baud/format got a clean reply.</span>')+'</p>';
 if(sc.rows&&sc.rows.length)sh+='<table class=t><tr><th>Settings</th><th>Result</th><th>Bytes</th><th>Framing errors</th></tr>'+
  sc.rows.map(r=>'<tr'+(r.uart===sc.best?' class=best':'')+'><td>'+E(r.uart)+'</td><td>'+E(r.error_code)+'</td><td>'+E(r.rx_len)+'</td><td>'+E(r.frame_err)+'</td></tr>').join('')+'</table>';
 $('scan').innerHTML=sh||'<small>No scan since boot.</small>';
 if(sc.state==='queued'||sc.state==='running')fastUntil=Math.max(fastUntil,Date.now()+4000);}
async function refresh(){try{render(await (await fetch('/diag.json')).json())}catch(e){}
 clearTimeout(tm);tm=setTimeout(refresh,Date.now()<fastUntil?2000:10000)}
refresh();
</script>)JS";

static esp_err_t send_status_page(httpd_req_t *req) {
    Config c = cfg_get();
    int64_t up = esp_timer_get_time() / 1000000;
    int64_t ls = g_rt.last_serial_ok_us, lu = g_rt.last_upload_ok_us, now = esp_timer_get_time();
    auto age = [&](int64_t t) { return t ? std::to_string((now - t) / 1000000) + " s ago" : std::string("never"); };
    std::string h = PAGE_HEAD;
    h.reserve(12 * 1024);
    h += "<h1>TLS-Decoded edge device</h1><table>";
    h += row("Firmware", esp_app_get_description()->version);
    h += row("Device", c.device_id.empty() ? "(not configured)" : c.device_id, c.device_id.empty() ? "bad" : "");
    h += row("Cloud", c.cloud_url);
    h += row("Network", std::string(net_iface_name()) + "  " + rt_ip() + (g_rt.eth_link ? "  (Ethernet link up)" : "  (no Ethernet link)"), "", "s_net");
    {
        EthInfo e = net_eth_info();
        std::string ip = c.eth_ip.mode;
        if (c.eth_ip.uses_static()) ip += " " + c.eth_ip.ip + "/" + c.eth_ip.mask + " gw " + c.eth_ip.gw;
        if (c.eth_ip_trial) ip += " (on trial)";
        h += row("Ethernet", e.state, e.ip ? "ok" : "bad", "s_eth");
        h += row("Ethernet IP setting", ip);
    }
    h += row("Uptime", std::to_string(up / 3600) + " h " + std::to_string((up / 60) % 60) + " m, boot #" + std::to_string(g_rt.boot_count) +
             ", last reset: " + health_reset_reason());
    h += row("Last console read", age(ls), ls ? "ok" : "bad", "s_ser");
    h += row("Last upload", age(lu), lu ? "ok" : "bad", "s_up");
    h += row("Buffered readings", std::to_string(store_pending()) + (store_dropped() ? "  (dropped " + std::to_string(store_dropped()) + ")" : ""), "", "s_buf");
    h += row("Polls ok / failed", std::to_string(g_rt.polls_ok) + " / " + std::to_string(g_rt.polls_fail), "", "s_polls");
    h += row("Console serial", "", "", "s_uart");
    h += row("Line errors since boot", "", "", "s_lerr");
    h += row("Clock", g_rt.time_synced ? (g_rt.time_from_server ? "set from cloud" : "SNTP") : "not synced");
    h += row("Last error", rt_error(), "bad", "s_err");
    h += "</table>";
    h += std::string("<div id=actions style='margin:14px 0;") + (c.local_actions ? "" : "display:none") + "'>"
         "<button id=bpoll onclick=\"act('/poll','Poll queued; result in a few seconds.',30000)\">Poll now</button> "
         "<button id=bscan onclick=\"act('/scan','Serial scan started (1-3 minutes).',200000)\" style='background:#475569'>Serial scan</button>"
         " <small id=msg></small></div>";
    h += std::string("<p id=noact style='") + (c.local_actions ? "display:none" : "") +
         "'><small>Poll now and Serial scan are turned off for this device (cloud setting <code>local_actions</code>).</small></p>";
    h += "<h2>Last poll</h2><div id=lp><small>No poll yet since boot.</small></div>";
    h += "<h2>Raw response<small id=rawlen></small></h2><pre id=raw></pre>"
         "<details><summary><small>Full text</small></summary><pre id=rawtext></pre></details>";
    h += "<h2>Recent polls</h2><table class=t id=recent></table>";
    h += "<h2>Serial scan</h2><div id=scan><small>No scan since boot.</small></div>";
    h += "<p><small>Settings are changed from the cloud admin page (Admin &rarr; Devices), over USB serial, or from the "
         "setup hotspot. This page only reads the console with the configured read-only reports. "
         "<a href=/diag.json style='color:#93c5fd'>diag.json</a></small></p>";
    h += PAGE_JS;
    h += "</body></html>";
    httpd_resp_set_type(req, "text/html");
    return httpd_resp_send(req, h.c_str(), h.size());
}

static esp_err_t send_setup_page(httpd_req_t *req, const char *msg, bool is_error = false) {
    Config c = cfg_get();
    std::string h = PAGE_HEAD;
    h += "<h1>TLS-Decoded edge setup</h1>";
    if (msg) h += std::string("<p class=") + (is_error ? "bad" : "ok") + ">" + esc(msg) + "</p>";
    h += "<p><small>Firmware " + esc(esp_app_get_description()->version) + ". Get the device ID and token from the cloud: "
         "Admin &rarr; Devices &rarr; Create device. Leave the token or WiFi password blank to keep the saved one.</small></p>";
    h += "<form method=post action=/setup>";
    h += "Cloud URL<input name=cloud_url value='" + esc(c.cloud_url) + "'>";
    h += "Device ID<input name=device_id value='" + esc(c.device_id) + "' placeholder='tlsd-xxxxxxxx'>";
    h += std::string("Token<input name=token type=password placeholder='") + (c.token.empty() ? "required" : "(saved, leave blank to keep)") + "'>";
    h += "Network<select name=net_mode>";
    for (auto m : {std::pair<const char *, const char *>{"auto", "Ethernet, WiFi as backup"}, {"eth", "Ethernet only"}, {"wifi", "WiFi only"}})
        h += std::string("<option value=") + m.first + (c.net_mode == m.first ? " selected" : "") + ">" + m.second + "</option>";
    h += "</select>WiFi network<input name=wifi_ssid list=ssids value='" + esc(c.wifi_ssid) + "'><datalist id=ssids>";
    for (auto &n : net_wifi_scan()) h += "<option value='" + esc(n.first) + "'>" + std::to_string(n.second) + " dBm</option>";
    h += "</datalist>WiFi password<input name=wifi_pass type=password placeholder='";
    h += c.wifi_pass.empty() ? "" : "(saved, leave blank to keep)";
    h += "'>";
    // Ethernet addressing. DHCP is the default; static or "DHCP, then
    // static" for sites where DHCP on the wired LAN is missing or flaky.
    h += "Ethernet IP<select name=ip_mode onchange=\"document.getElementById('st').style.display=this.value=='dhcp'?'none':''\">";
    for (auto m : {std::pair<const char *, const char *>{"dhcp", "DHCP (automatic)"},
                   {"fallback", "DHCP, static if no DHCP in 30 s"}, {"static", "Static"}})
        h += std::string("<option value=") + m.first + (c.eth_ip.mode == m.first ? " selected" : "") + ">" + m.second + "</option>";
    h += std::string("</select><div id=st") + (c.eth_ip.uses_static() ? "" : " style='display:none'") + ">";
    h += "IP address<input name=static_ip value='" + esc(c.eth_ip.ip) + "' placeholder='192.168.0.69'>";
    h += "Netmask<input name=static_mask value='" + esc(c.eth_ip.mask) + "' placeholder='255.255.255.0'>";
    h += "Gateway<input name=static_gw value='" + esc(c.eth_ip.gw) + "' placeholder='192.168.0.1'>";
    h += "DNS server<input name=static_dns value='" + esc(c.eth_ip.dns) + "' placeholder='(blank = gateway)'>";
    h += "</div><p><small>Ethernet now: " + esc(net_eth_info().state) + "</small></p>";
    h += "<button type=submit>Save and reboot</button></form></body></html>";
    httpd_resp_set_type(req, "text/html");
    return httpd_resp_send(req, h.c_str(), h.size());
}

static esp_err_t h_root(httpd_req_t *req) {
    return from_ap(req) ? send_setup_page(req, nullptr) : send_status_page(req);
}

static esp_err_t h_status_json(httpd_req_t *req) {
    cJSON *j = health_heartbeat_json();
    Config c = cfg_get();
    cJSON_AddStringToObject(j, "device_id", c.device_id.c_str());
    cJSON_AddStringToObject(j, "cloud_url", c.cloud_url.c_str());
    if (cJSON *lp = pd_last_poll_summary_json()) cJSON_AddItemToObject(j, "last_poll", lp);
    char *s = cJSON_PrintUnformatted(j);
    cJSON_Delete(j);
    httpd_resp_set_type(req, "application/json");
    esp_err_t r = httpd_resp_sendstr(req, s ? s : "{}");
    cJSON_free(s);
    return r;
}

static esp_err_t send_json(httpd_req_t *req, const char *status, cJSON *j) {
    char *s = cJSON_PrintUnformatted(j);
    cJSON_Delete(j);
    if (status) httpd_resp_set_status(req, status);
    httpd_resp_set_type(req, "application/json");
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    esp_err_t r = httpd_resp_sendstr(req, s ? s : "{}");
    cJSON_free(s);
    return r;
}

static esp_err_t h_diag_json(httpd_req_t *req) { return send_json(req, nullptr, pd_diag_json()); }

// LAN actions only read the console (the configured I-reports, or the fixed
// scan list). They need local_actions on and the X-TLS-Edge header, which a
// drive-by cross-site form post from another page on the LAN can't send.
// Nothing here accepts a command string.
static bool lan_action_allowed(httpd_req_t *req) {
    if (!cfg_get().local_actions) {
        httpd_resp_send_err(req, HTTPD_403_FORBIDDEN, "Local actions are turned off for this device (cloud setting local_actions)");
        return false;
    }
    char v[8] = {};
    if (httpd_req_get_hdr_value_str(req, "X-TLS-Edge", v, sizeof v) != ESP_OK || strcmp(v, "1") != 0) {
        httpd_resp_send_err(req, HTTPD_403_FORBIDDEN, "Missing X-TLS-Edge header");
        return false;
    }
    return true;
}

static cJSON *obj_bool(const char *k, bool v) {
    cJSON *j = cJSON_CreateObject();
    cJSON_AddBoolToObject(j, k, v);
    return j;
}

static esp_err_t h_poll_post(httpd_req_t *req) {
    if (!lan_action_allowed(req)) return ESP_OK;
    if (!pd_request_poll()) {
        cJSON *j = obj_bool("queued", false);
        cJSON_AddStringToObject(j, "error", "rate limited: one requested poll per 10 s");
        return send_json(req, "429 Too Many Requests", j);
    }
    ESP_LOGI(TAG, "Poll requested from the LAN page");
    return send_json(req, "202 Accepted", obj_bool("queued", true));
}

static esp_err_t h_scan_post(httpd_req_t *req) {
    if (!lan_action_allowed(req)) return ESP_OK;
    if (!pd_request_scan()) {
        cJSON *j = obj_bool("queued", false);
        cJSON_AddStringToObject(j, "error", "a serial scan is already queued or running");
        return send_json(req, "409 Conflict", j);
    }
    ESP_LOGI(TAG, "Serial scan requested from the LAN page");
    return send_json(req, "202 Accepted", obj_bool("queued", true));
}

static std::string url_decode(const std::string &in) {
    std::string o;
    for (size_t i = 0; i < in.size(); i++) {
        if (in[i] == '+') o += ' ';
        else if (in[i] == '%' && i + 2 < in.size()) { o += (char)strtol(in.substr(i + 1, 2).c_str(), nullptr, 16); i += 2; }
        else o += in[i];
    }
    return o;
}

static std::string form_get(const std::string &body, const char *key) {
    std::string k = std::string(key) + "=";
    size_t p = 0;
    while (p < body.size()) {
        size_t amp = body.find('&', p);
        std::string part = body.substr(p, amp == std::string::npos ? std::string::npos : amp - p);
        if (part.rfind(k, 0) == 0) return url_decode(part.substr(k.size()));
        if (amp == std::string::npos) break;
        p = amp + 1;
    }
    return "";
}

static void reboot_later(void *) {
    vTaskDelay(pdMS_TO_TICKS(2000));
    esp_restart();
}

static esp_err_t h_setup_post(httpd_req_t *req) {
    if (!from_ap(req)) { httpd_resp_send_err(req, HTTPD_403_FORBIDDEN, "Setup is only available on the setup hotspot"); return ESP_FAIL; }
    if (req->content_len > 2048) { httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "too large"); return ESP_FAIL; }
    std::string body(req->content_len, '\0');
    int got = 0;
    while (got < (int)req->content_len) {
        int n = httpd_req_recv(req, body.data() + got, req->content_len - got);
        if (n <= 0) return ESP_FAIL;
        got += n;
    }
    std::string url = form_get(body, "cloud_url"), id = form_get(body, "device_id"), tok = form_get(body, "token");
    std::string mode = form_get(body, "net_mode"), ssid = form_get(body, "wifi_ssid"), pass = form_get(body, "wifi_pass");
    IpSettings ip;
    ip.mode = form_get(body, "ip_mode");
    if (ip.mode.empty()) ip.mode = "dhcp";
    ip.ip = form_get(body, "static_ip");
    ip.mask = form_get(body, "static_mask");
    ip.gw = form_get(body, "static_gw");
    ip.dns = form_get(body, "static_dns");
    if (ip.mode == "dhcp") {   // keep previously entered static values for a later switch back
        IpSettings keep = cfg_get().eth_ip;
        if (ip.ip.empty()) { ip.ip = keep.ip; ip.mask = keep.mask; ip.gw = keep.gw; ip.dns = keep.dns; }
    }
    std::string iperr;
    if (!ip_settings_normalize(ip, iperr)) {
        if (ip.mode == "dhcp") { ip.ip.clear(); ip.mask.clear(); ip.gw.clear(); ip.dns.clear(); }
        else return send_setup_page(req, ("Not saved: Ethernet " + iperr + ".").c_str(), true);
    }
    cfg_update([&](Config &c) {
        c.eth_ip = ip;
        c.eth_ip_trial = false;
        c.eth_ip_prev.clear();
        if (!url.empty()) c.cloud_url = url;
        if (!id.empty()) c.device_id = id;
        if (!tok.empty()) c.token = tok;
        if (mode == "auto" || mode == "eth" || mode == "wifi") c.net_mode = mode;
        if (ssid != c.wifi_ssid) { c.wifi_ssid = ssid; c.wifi_pass = pass; }
        else if (!pass.empty()) c.wifi_pass = pass;
        c.wifi_trial = false;
    });
    ESP_LOGI(TAG, "Setup saved from hotspot; rebooting");
    send_setup_page(req, "Saved. Rebooting in 2 seconds; the hotspot will close if the network and cloud work.");
    xTaskCreate(reboot_later, "reboot", 2048, nullptr, 5, nullptr);
    return ESP_OK;
}

// Captive portal: any unknown path on the hotspot redirects to the form.
static esp_err_t h_404(httpd_req_t *req, httpd_err_code_t) {
    if (from_ap(req)) {
        httpd_resp_set_status(req, "302 Found");
        httpd_resp_set_hdr(req, "Location", "http://192.168.4.1/");
        return httpd_resp_send(req, nullptr, 0);
    }
    httpd_resp_send_err(req, HTTPD_404_NOT_FOUND, "Not found");
    return ESP_FAIL;
}

// Minimal DNS responder: answers every A query with 192.168.4.1.
static void dns_task(void *) {
    int s = socket(AF_INET, SOCK_DGRAM, 0);
    struct sockaddr_in a = {};
    a.sin_family = AF_INET;
    a.sin_port = htons(53);
    a.sin_addr.s_addr = htonl(0xC0A80401);
    struct timeval tv = {1, 0};
    setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
    if (bind(s, (struct sockaddr *)&a, sizeof a) != 0) { ESP_LOGW(TAG, "DNS bind failed"); close(s); s_dns_task = nullptr; vTaskDelete(nullptr); }
    uint8_t buf[512];
    while (s_dns_run) {
        struct sockaddr_in from;
        socklen_t fl = sizeof from;
        int n = recvfrom(s, buf, sizeof buf - 16, 0, (struct sockaddr *)&from, &fl);
        if (n < 12) continue;
        // Find end of the question name.
        int p = 12;
        while (p < n && buf[p]) p += buf[p] + 1;
        p += 5;   // zero byte + qtype + qclass
        if (p > n) continue;
        buf[2] = 0x81; buf[3] = 0x80;          // response, recursion available, no error
        buf[6] = 0; buf[7] = 1;                // 1 answer
        buf[8] = buf[9] = buf[10] = buf[11] = 0;
        const uint8_t ans[] = {0xC0, 0x0C, 0, 1, 0, 1, 0, 0, 0, 30, 0, 4, 192, 168, 4, 1};
        memcpy(buf + p, ans, sizeof ans);
        sendto(s, buf, p + sizeof ans, 0, (struct sockaddr *)&from, fl);
    }
    close(s);
    s_dns_task = nullptr;
    vTaskDelete(nullptr);
}

static void on_setup_change(bool on) {
    if (on && !s_dns_task) {
        s_dns_run = true;
        xTaskCreate(dns_task, "dns", 3072, nullptr, 3, &s_dns_task);
    } else if (!on) {
        s_dns_run = false;
    }
}

void webui_start() {
    httpd_config_t c = HTTPD_DEFAULT_CONFIG();
    c.max_uri_handlers = 8;
    c.stack_size = 8192;
    c.lru_purge_enable = true;
    if (httpd_start(&s_httpd, &c) != ESP_OK) { ESP_LOGE(TAG, "httpd start failed"); return; }
    httpd_uri_t u_root = {.uri = "/", .method = HTTP_GET, .handler = h_root, .user_ctx = nullptr};
    httpd_uri_t u_json = {.uri = "/status.json", .method = HTTP_GET, .handler = h_status_json, .user_ctx = nullptr};
    httpd_uri_t u_setup = {.uri = "/setup", .method = HTTP_POST, .handler = h_setup_post, .user_ctx = nullptr};
    httpd_uri_t u_diag = {.uri = "/diag.json", .method = HTTP_GET, .handler = h_diag_json, .user_ctx = nullptr};
    httpd_uri_t u_poll = {.uri = "/poll", .method = HTTP_POST, .handler = h_poll_post, .user_ctx = nullptr};
    httpd_uri_t u_scan = {.uri = "/scan", .method = HTTP_POST, .handler = h_scan_post, .user_ctx = nullptr};
    httpd_register_uri_handler(s_httpd, &u_root);
    httpd_register_uri_handler(s_httpd, &u_json);
    httpd_register_uri_handler(s_httpd, &u_setup);
    httpd_register_uri_handler(s_httpd, &u_diag);
    httpd_register_uri_handler(s_httpd, &u_poll);
    httpd_register_uri_handler(s_httpd, &u_scan);
    httpd_register_err_handler(s_httpd, HTTPD_404_NOT_FOUND, h_404);
    net_on_setup_change(on_setup_change);
    if (g_rt.setup_mode) on_setup_change(true);
}
