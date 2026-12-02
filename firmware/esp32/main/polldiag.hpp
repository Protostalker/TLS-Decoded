// On-demand polls, serial scans, and the in-RAM diagnostic snapshot shown on
// the LAN status page (/diag.json), the USB console ("diag") and the
// heartbeat. Requests can come from the LAN page, the console or the cloud;
// the poll task does the actual serial work.
#pragma once
#include <vector>
#include "record.hpp"

struct cJSON;

// Ask for a poll now. At most one requested poll per 10 s, whatever the
// source (scheduled polls are unaffected). Returns false when rate-limited.
bool pd_request_poll();

// Ask for a serial scan. Returns false if one is already queued or running.
bool pd_request_scan();
bool pd_scan_queued();          // poll task: is a scan waiting?
bool pd_take_scan_request();    // poll task: queued -> running
bool pd_scan_busy();            // queued or running
void pd_scan_progress(const std::vector<ScanEntry> &rows, int total);
void pd_scan_finished(const std::vector<ScanEntry> &rows, int best);

// Record every exchange (poll task).
void pd_record_poll(const Reading &r);
// Error code of the most recent poll ("" if none yet).
const char *pd_last_error_code();

// Snapshot for /diag.json: last poll incl. diagnostics and raw bytes, last
// 10 poll summaries, UART settings, cumulative UART error counters, scan
// state and results. Caller frees with cJSON_Delete.
cJSON *pd_diag_json();
cJSON *pd_uart_errs_json(const UartErrs &e);
// Last poll summary (no raw bytes) for /status.json; nullptr if none yet.
cJSON *pd_last_poll_summary_json();

// Console "diag": last poll incl. diagnostics and a hex dump.
void pd_print_last();
