// Thin C wrappers around ESP-IDF init macros that rely on C designated
// initializers (not valid C++ in the order IDF declares them).
#pragma once
#include "esp_err.h"
#include "esp_netif.h"
#include "esp_sntp.h"

#ifdef __cplusplus
extern "C" {
#endif

// Start Ethernet for the board selected in menuconfig. Returns the netif
// (route priority above WiFi, so Ethernet wins when both have an IP), or
// NULL on a WiFi-only board / init failure.
esp_netif_t *glue_eth_start(void);

// SNTP with a sync callback; safe to call once at boot.
void glue_sntp_start(void (*on_sync)(struct timeval *tv));

#ifdef __cplusplus
}
#endif
