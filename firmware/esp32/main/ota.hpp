// Pull-based OTA with rollback. See firmware/esp32/README.md "OTA".
#pragma once
#include <string>
struct cJSON;

void ota_boot_checks();                  // call early in app_main
// forced = an explicit request (cloud admin "Check firmware now" or the
// console "ota" command). A version that was rolled back on this device is
// skipped by scheduled checks and only retried when forced.
bool ota_check_and_apply(std::string &err, bool forced);   // true = rebooting into new image
void ota_add_report(cJSON *heartbeat);   // adds "ota" if there's an unreported result
void ota_report_delivered();             // after a 2xx upload carried the report
bool ota_pending_verify();
