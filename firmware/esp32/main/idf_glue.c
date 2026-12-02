#include "idf_glue.h"

#include <stdio.h>
#include <string.h>
#include "driver/gpio.h"
#include "esp_eth.h"
#if CONFIG_TLS_EDGE_BOARD_QEMU
#include "esp_eth_mac_openeth.h"
#endif
#include "esp_log.h"
#include "esp_netif_sntp.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "sdkconfig.h"

static const char *TAG = "eth";

// Everything one Ethernet bring-up allocates, so a failed or wedged
// attempt can be torn down and retried without a reboot.
static struct {
    esp_eth_handle_t h;
    esp_eth_mac_t *mac;
    esp_eth_phy_t *phy;
    esp_eth_netif_glue_handle_t glue;
    esp_netif_t *netif;
} s;

static void set_err(char *err, size_t n, const char *what, esp_err_t e) {
    if (err && n) snprintf(err, n, "%s: %s", what, esp_err_to_name(e));
    ESP_LOGE(TAG, "%s: %s", what, esp_err_to_name(e));
}

static void cleanup(void) {
    if (s.h) {
        esp_eth_stop(s.h);
        if (s.glue) { esp_eth_del_netif_glue(s.glue); s.glue = NULL; }
        esp_eth_driver_uninstall(s.h);
        s.h = NULL;
    }
    if (s.glue) { esp_eth_del_netif_glue(s.glue); s.glue = NULL; }
    if (s.netif) { esp_netif_destroy(s.netif); s.netif = NULL; }
    if (s.phy) { s.phy->del(s.phy); s.phy = NULL; }
    if (s.mac) { s.mac->del(s.mac); s.mac = NULL; }
}

static esp_netif_t *attach_and_start(char *err, size_t errlen) {
    esp_netif_inherent_config_t base = ESP_NETIF_INHERENT_DEFAULT_ETH();
    base.route_prio = 200;   // WiFi STA default is 100: Ethernet wins the default route
    esp_netif_config_t ncfg = { .base = &base, .driver = NULL, .stack = ESP_NETIF_NETSTACK_DEFAULT_ETH };
    s.netif = esp_netif_new(&ncfg);
    if (!s.netif) { set_err(err, errlen, "netif", ESP_ERR_NO_MEM); cleanup(); return NULL; }
    s.glue = esp_eth_new_netif_glue(s.h);
    esp_netif_attach(s.netif, s.glue);
    esp_err_t e = esp_eth_start(s.h);
    if (e != ESP_OK) { set_err(err, errlen, "start", e); cleanup(); return NULL; }
    return s.netif;
}

esp_netif_t *glue_eth_start(int attempt, char *err, size_t errlen) {
    if (err && errlen) err[0] = '\0';
    cleanup();
#if CONFIG_TLS_EDGE_BOARD_WIFI_ONLY
    (void)attempt;
    if (err && errlen) snprintf(err, errlen, "no Ethernet on this board");
    return NULL;
#elif CONFIG_TLS_EDGE_BOARD_QEMU
    // QEMU's ESP32 machine emulates the OpenCores ethernet MAC + a DP83848.
    (void)attempt;
    eth_mac_config_t mac_config = ETH_MAC_DEFAULT_CONFIG();
    s.mac = esp_eth_mac_new_openeth(&mac_config);
    eth_phy_config_t phy_config = ETH_PHY_DEFAULT_CONFIG();
    phy_config.autonego_timeout_ms = 100;
    phy_config.reset_gpio_num = -1;
    s.phy = esp_eth_phy_new_dp83848(&phy_config);
    esp_eth_config_t cfg = ETH_DEFAULT_CONFIG(s.mac, s.phy);
    esp_err_t e = esp_eth_driver_install(&cfg, &s.h);
    if (e != ESP_OK) { set_err(err, errlen, "driver install", e); s.h = NULL; cleanup(); return NULL; }
    esp_netif_t *n = attach_and_start(err, errlen);
    if (n) ESP_LOGI(TAG, "Ethernet started (QEMU openeth)");
    return n;
#else
#if CONFIG_TLS_EDGE_BOARD_WT32_ETH01
    const int phy_addr = 1, power_gpio = 16;
    const emac_rmii_clock_mode_t clk_mode = EMAC_CLK_EXT_IN;
    const emac_rmii_clock_gpio_t clk_gpio = EMAC_CLK_IN_GPIO;      // GPIO0, from the board's 50 MHz osc
#else  /* Olimex ESP32-POE-ISO */
    const int phy_addr = 0, power_gpio = 12;
    const emac_rmii_clock_mode_t clk_mode = EMAC_CLK_OUT;
    const emac_rmii_clock_gpio_t clk_gpio = EMAC_CLK_OUT_180_GPIO; // GPIO17
#endif
    // WT32: GPIO16 enables the oscillator that clocks the PHY. Olimex:
    // GPIO12 powers the PHY. Drive it LOW first, then high: a software
    // reset (OTA, reboot) doesn't power-cycle the PHY, and a LAN8720 that
    // lost its clock mid-reset can come back with no link until it gets a
    // clean clock/power cycle. Then give the oscillator and PHY time to
    // settle before the EMAC talks to it.
    gpio_reset_pin(power_gpio);
    gpio_set_direction(power_gpio, GPIO_MODE_OUTPUT);
    gpio_set_level(power_gpio, 0);
    vTaskDelay(pdMS_TO_TICKS(attempt ? 300 : 50));
    gpio_set_level(power_gpio, 1);
    vTaskDelay(pdMS_TO_TICKS(attempt ? 300 : 100));

    eth_mac_config_t mac_config = ETH_MAC_DEFAULT_CONFIG();
    eth_esp32_emac_config_t emac = ETH_ESP32_EMAC_DEFAULT_CONFIG();
    emac.smi_gpio.mdc_num = 23;
    emac.smi_gpio.mdio_num = 18;
    emac.clock_config.rmii.clock_mode = clk_mode;
    emac.clock_config.rmii.clock_gpio = clk_gpio;
    s.mac = esp_eth_mac_new_esp32(&emac, &mac_config);

    eth_phy_config_t phy_config = ETH_PHY_DEFAULT_CONFIG();
    // First attempt: the board's documented PHY address. Retries let the
    // driver probe all 32 addresses, in case the PHY's address strap
    // latched differently at power-up.
    phy_config.phy_addr = attempt ? ESP_ETH_PHY_ADDR_AUTO : phy_addr;
    phy_config.reset_gpio_num = -1;   // default is GPIO5, which is our UART RX on WT32
    s.phy = esp_eth_phy_new_lan87xx(&phy_config);
    if (!s.mac || !s.phy) { set_err(err, errlen, "EMAC/PHY alloc", ESP_ERR_NO_MEM); cleanup(); return NULL; }

    esp_eth_config_t cfg = ETH_DEFAULT_CONFIG(s.mac, s.phy);
    esp_err_t e = esp_eth_driver_install(&cfg, &s.h);
    if (e != ESP_OK) {
        // Most often: the PHY doesn't answer on MDIO (no clock, no power,
        // wrong address). The driver didn't take ownership of mac/phy.
        set_err(err, errlen, "driver install (PHY not answering?)", e);
        s.h = NULL;
        cleanup();
        return NULL;
    }
    esp_netif_t *n = attach_and_start(err, errlen);
    if (n) ESP_LOGI(TAG, "Ethernet started (LAN8720 addr %d, attempt %d)", glue_eth_phy_addr(), attempt + 1);
    return n;
#endif
}

void glue_eth_stop(void) { cleanup(); }

int glue_eth_phy_addr(void) {
    uint32_t addr = 0;
    if (!s.h || esp_eth_ioctl(s.h, ETH_CMD_G_PHY_ADDR, &addr) != ESP_OK) return -1;
    return (int)addr;
}

bool glue_eth_read_phy(uint32_t reg, uint32_t *val) {
    if (!s.h) return false;
    esp_eth_phy_reg_rw_data_t rw = { .reg_addr = reg, .reg_value_p = val };
    return esp_eth_ioctl(s.h, ETH_CMD_READ_PHY_REG, &rw) == ESP_OK;
}

void glue_sntp_start(void (*on_sync)(struct timeval *tv)) {
    esp_sntp_config_t c = ESP_NETIF_SNTP_DEFAULT_CONFIG_MULTIPLE(2, ESP_SNTP_SERVER_LIST("pool.ntp.org", "time.google.com"));
    c.sync_cb = on_sync;
    c.start = true;
    c.smooth_sync = false;
    esp_netif_sntp_init(&c);
}
