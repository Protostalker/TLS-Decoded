#include "polldiag.hpp"

#include <atomic>
#include <cstdio>
#include <deque>
#include <mutex>
#include "cJSON.h"
#include "config.hpp"
#include "esp_timer.h"
#include "health.hpp"
#include "serial_poller.hpp"
#include "state.hpp"

static constexpr int64_t kPollRateLimitUs = 10LL * 1000000;
static constexpr size_t kRecent = 10;
static constexpr size_t kRawHexBytes = 512;

enum ScanState : int { kIdle = 0, kQueued = 1, kRunning = 2 };

static std::mutex s_mu;
static Reading s_last;
static bool s_have_last = false;
static std::deque<Reading> s_recent;   // summaries only (raw cleared)

static std::atomic<int64_t> s_last_req_us{0};
static std::atomic<int> s_scan_state{kIdle};
static std::vector<ScanEntry> s_scan_rows;
static int s_scan_total = 0;
static int s_scan_best = -1;
static bool s_scan_have = false;        // a finished scan exists
static int64_t s_scan_done_uptime_ms = 0;

bool pd_request_poll() {
    int64_t now = esp_timer_get_time();
    int64_t last = s_last_req_us.load();
    if (last && now - last < kPollRateLimitUs) return false;
    if (!s_last_req_us.compare_exchange_strong(last, now)) return false;   // raced another source
    g_rt.req_poll_now = true;
    return true;
}

bool pd_request_scan() {
    int expected = kIdle;
    if (!s_scan_state.compare_exchange_strong(expected, kQueued)) return false;
    std::lock_guard<std::mutex> l(s_mu);
    s_scan_rows.clear();
    s_scan_total = 0;
    s_scan_best = -1;
    return true;
}

bool pd_scan_queued() { return s_scan_state.load() == kQueued; }
bool pd_scan_busy() { return s_scan_state.load() != kIdle; }

bool pd_take_scan_request() {
    int expected = kQueued;
    return s_scan_state.compare_exchange_strong(expected, kRunning);
}

void pd_scan_progress(const std::vector<ScanEntry> &rows, int total) {
    std::lock_guard<std::mutex> l(s_mu);
    s_scan_rows = rows;
    s_scan_total = total;
}

void pd_scan_finished(const std::vector<ScanEntry> &rows, int best) {
    {
        std::lock_guard<std::mutex> l(s_mu);
        s_scan_rows = rows;
        s_scan_total = (int)rows.size();
        s_scan_best = best;
        s_scan_have = true;
        s_scan_done_uptime_ms = esp_timer_get_time() / 1000;
    }
    s_scan_state = kIdle;
}

void pd_record_poll(const Reading &r) {
    std::lock_guard<std::mutex> l(s_mu);
    s_last = r;
    s_have_last = true;
    Reading sum = r;
    sum.raw.clear();
    sum.scan.clear();
    s_recent.push_front(std::move(sum));
    while (s_recent.size() > kRecent) s_recent.pop_back();
}

const char *pd_last_error_code() {
    std::lock_guard<std::mutex> l(s_mu);
    return s_have_last && s_last.has_diag ? errcode_name(s_last.code) : "";
}

cJSON *pd_uart_errs_json(const UartErrs &e) {
    cJSON *o = cJSON_CreateObject();
    cJSON_AddNumberToObject(o, "frame_err", e.frame);
    cJSON_AddNumberToObject(o, "parity_err", e.parity);
    cJSON_AddNumberToObject(o, "break_cnt", e.brk);
    cJSON_AddNumberToObject(o, "fifo_ovf", e.fifo_ovf);
    cJSON_AddNumberToObject(o, "buf_full", e.buf_full);
    return o;
}

static void add_summary(cJSON *o, const Reading &r) {
    if (r.ts) cJSON_AddNumberToObject(o, "ts", (double)r.ts);
    cJSON_AddNumberToObject(o, "uptime_ms", (double)r.uptime_ms);
    cJSON_AddStringToObject(o, "cmd", r.cmd.c_str());
    cJSON_AddBoolToObject(o, "ok", r.ok);
    cJSON_AddNumberToObject(o, "duration_ms", r.duration_ms);
    if (!r.error.empty()) cJSON_AddStringToObject(o, "error", r.error.c_str());
    if (!r.has_diag) return;
    cJSON_AddStringToObject(o, "error_code", errcode_name(r.code));
    cJSON_AddNumberToObject(o, "rx_len", r.diag.rx_len);
    cJSON_AddNumberToObject(o, "first_byte_ms", r.diag.first_byte_ms);
    cJSON_AddNumberToObject(o, "frame_err", r.diag.errs.frame);
    cJSON_AddNumberToObject(o, "parity_err", r.diag.errs.parity);
    cJSON_AddNumberToObject(o, "break_cnt", r.diag.errs.brk);
    cJSON_AddNumberToObject(o, "fifo_ovf", r.diag.errs.fifo_ovf);
    cJSON_AddNumberToObject(o, "buf_full", r.diag.errs.buf_full);
    cJSON_AddStringToObject(o, "uart", uart_desc(r.diag.baud, r.diag.fmt).c_str());
    cJSON_AddNumberToObject(o, "attempt", r.diag.attempt);
    cJSON_AddBoolToObject(o, "echo", r.diag.echo);
}

static cJSON *scan_rows_json(const std::vector<ScanEntry> &rows) {
    cJSON *a = cJSON_CreateArray();
    for (auto &e : rows) {
        cJSON *o = cJSON_CreateObject();
        cJSON_AddStringToObject(o, "uart", uart_desc(e.baud, e.fmt).c_str());
        cJSON_AddNumberToObject(o, "baud", e.baud);
        cJSON_AddStringToObject(o, "format", serfmt_name(e.fmt));
        cJSON_AddNumberToObject(o, "rx_len", e.rx_len);
        cJSON_AddStringToObject(o, "error_code", errcode_name(e.code));
        cJSON_AddNumberToObject(o, "frame_err", e.frame_err);
        cJSON_AddItemToArray(a, o);
    }
    return a;
}

cJSON *pd_last_poll_summary_json() {
    Reading r;
    {
        std::lock_guard<std::mutex> l(s_mu);
        if (!s_have_last) return nullptr;
        r = s_last;
    }
    cJSON *o = cJSON_CreateObject();
    add_summary(o, r);
    if (r.has_diag) cJSON_AddStringToObject(o, "tx_hex", to_hex(r.diag.tx).c_str());
    return o;
}

cJSON *pd_diag_json() {
    Config c = cfg_get();
    Reading last;
    bool have;
    std::deque<Reading> recent;
    std::vector<ScanEntry> rows;
    int total, best;
    bool scan_have;
    int64_t scan_done;
    {
        std::lock_guard<std::mutex> l(s_mu);
        last = s_last;
        have = s_have_last;
        recent = s_recent;
        rows = s_scan_rows;
        total = s_scan_total;
        best = s_scan_best;
        scan_have = s_scan_have;
        scan_done = s_scan_done_uptime_ms;
    }
    int st = s_scan_state.load();

    cJSON *j = cJSON_CreateObject();
    cJSON_AddNumberToObject(j, "uptime_ms", (double)(esp_timer_get_time() / 1000));
    cJSON_AddBoolToObject(j, "local_actions", c.local_actions);
    cJSON_AddStringToObject(j, "uart", uart_desc(serial_baud(), serial_format()).c_str());
    cJSON_AddStringToObject(j, "uart_configured", uart_desc(c.serial_baud, c.serial_format).c_str());
    cJSON *cmds = cJSON_AddArrayToObject(j, "cmds");
    for (auto &s : c.commands) cJSON_AddItemToArray(cmds, cJSON_CreateString(s.c_str()));
    cJSON_AddItemToObject(j, "uart_errs_total", pd_uart_errs_json(serial_uart_totals()));
    cJSON_AddBoolToObject(j, "poll_pending", g_rt.req_poll_now.load());

    if (have) {
        cJSON *lp = cJSON_AddObjectToObject(j, "last_poll");
        add_summary(lp, last);
        if (last.has_diag) {
            cJSON_AddStringToObject(lp, "message", errcode_message(last.code));
            cJSON_AddStringToObject(lp, "tx_hex", to_hex(last.diag.tx).c_str());
            cJSON_AddStringToObject(lp, "rx_head_hex", to_hex(last.raw, 64).c_str());
        }
        cJSON_AddNumberToObject(lp, "raw_len", (double)last.raw.size());
        cJSON_AddStringToObject(lp, "raw_hex", to_hex(last.raw, kRawHexBytes).c_str());
        cJSON_AddStringToObject(lp, "raw_text", printable(last.raw).c_str());
    } else {
        cJSON_AddNullToObject(j, "last_poll");
    }

    cJSON *ra = cJSON_AddArrayToObject(j, "recent");
    for (auto &r : recent) {
        cJSON *o = cJSON_CreateObject();
        add_summary(o, r);
        cJSON_AddItemToArray(ra, o);
    }

    cJSON *sc = cJSON_AddObjectToObject(j, "scan");
    cJSON_AddStringToObject(sc, "state", st == kQueued ? "queued" : st == kRunning ? "running" : scan_have ? "done" : "idle");
    cJSON_AddNumberToObject(sc, "done", (double)rows.size());
    cJSON_AddNumberToObject(sc, "total", total ? total : 15);
    cJSON_AddItemToObject(sc, "rows", scan_rows_json(rows));
    if (st == kIdle && scan_have && best >= 0 && best < (int)rows.size())
        cJSON_AddStringToObject(sc, "best", uart_desc(rows[best].baud, rows[best].fmt).c_str());
    else
        cJSON_AddNullToObject(sc, "best");
    if (scan_have) cJSON_AddNumberToObject(sc, "finished_uptime_ms", (double)scan_done);

    cJSON_AddItemToObject(j, "status", health_heartbeat_json());
    return j;
}

void pd_print_last() {
    Reading r;
    {
        std::lock_guard<std::mutex> l(s_mu);
        if (!s_have_last) { printf("No poll yet since boot. Try 'pollnow'.\n"); return; }
        r = s_last;
    }
    int64_t age = esp_timer_get_time() / 1000 - r.uptime_ms;
    printf("\nLast poll: %s, %lld s ago, %s, %u ms\n", r.cmd.c_str(), (long long)(age / 1000), r.ok ? "OK" : "FAILED",
           (unsigned)r.duration_ms);
    if (r.has_diag) {
        printf("  result      %s%s%s\n", errcode_name(r.code), r.code == ErrCode::Ok ? "" : ": ", errcode_message(r.code));
        printf("  uart        %s, attempt %u\n", uart_desc(r.diag.baud, r.diag.fmt).c_str(), (unsigned)r.diag.attempt);
        printf("  sent        %s\n", to_hex(r.diag.tx).c_str());
        printf("  received    %u bytes, first byte %ld ms after TX%s\n", (unsigned)r.diag.rx_len, (long)r.diag.first_byte_ms,
               r.diag.echo ? ", ECHO of our command" : "");
        printf("  line errors frame=%u parity=%u break=%u fifo_ovf=%u buf_full=%u\n", (unsigned)r.diag.errs.frame,
               (unsigned)r.diag.errs.parity, (unsigned)r.diag.errs.brk, (unsigned)r.diag.errs.fifo_ovf,
               (unsigned)r.diag.errs.buf_full);
    } else if (!r.error.empty()) {
        printf("  error       %s\n", r.error.c_str());
    }
    UartErrs t = serial_uart_totals();
    printf("  since boot  frame=%u parity=%u break=%u fifo_ovf=%u buf_full=%u\n", (unsigned)t.frame, (unsigned)t.parity,
           (unsigned)t.brk, (unsigned)t.fifo_ovf, (unsigned)t.buf_full);
    size_t n = r.raw.size() < 512 ? r.raw.size() : 512;
    if (n) printf("  raw (%u bytes, first %u):\n", (unsigned)r.raw.size(), (unsigned)n);
    for (size_t off = 0; off < n; off += 16) {
        std::string chunk = r.raw.substr(off, 16);
        std::string asc;
        for (char ch : chunk) asc += ((uint8_t)ch >= 32 && (uint8_t)ch < 127) ? ch : '.';
        printf("  %04x  %-47s  %s\n", (unsigned)off, to_hex(chunk).c_str(), asc.c_str());
    }
}
