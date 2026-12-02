// Thin C wrappers around ESP-IDF init macros that rely on C designated
// initializers (not valid C++ in the order IDF declares them).
#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"
#include "esp_netif.h"
#include "esp_sntp.h"

#ifdef __cplusplus
extern "C" {
#endif

// Start Ethernet for the board selected in menuconfig. Returns the netif
// (route priority above WiFi, so Ethernet wins when both have an IP), or
// NULL on a WiFi-only board / init failure, with the reason in `err`.
// attempt 0 = boot; retries power-cycle the PHY clock/power longer and let
// the driver probe every PHY address. Tears down any previous instance.
esp_netif_t *glue_eth_start(int attempt, char *err, size_t errlen);
void glue_eth_stop(void);
int glue_eth_phy_addr(void);                        // -1 if not running
bool glue_eth_read_phy(uint32_t reg, uint32_t *val);   // raw MII register read

// SNTP with a sync callback; safe to call once at boot.
void glue_sntp_start(void (*on_sync)(struct timeval *tv));

#ifdef __cplusplus
}
#endif
