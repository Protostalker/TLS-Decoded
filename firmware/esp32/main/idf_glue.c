#include "idf_glue.h"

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

esp_netif_t *glue_eth_start(void) {
#if CONFIG_TLS_EDGE_BOARD_WIFI_ONLY
    return NULL;
#elif CONFIG_TLS_EDGE_BOARD_QEMU
    // QEMU's ESP32 machine emulates the OpenCores ethernet MAC + a DP83848.
    eth_mac_config_t mac_config = ETH_MAC_DEFAULT_CONFIG();
    esp_eth_mac_t *mac = esp_eth_mac_new_openeth(&mac_config);
    eth_phy_config_t phy_config = ETH_PHY_DEFAULT_CONFIG();
    phy_config.autonego_timeout_ms = 100;
    phy_config.reset_gpio_num = -1;
    esp_eth_phy_t *phy = esp_eth_phy_new_dp83848(&phy_config);
    esp_eth_config_t cfg = ETH_DEFAULT_CONFIG(mac, phy);
    esp_eth_handle_t h = NULL;
    if (esp_eth_driver_install(&cfg, &h) != ESP_OK) return NULL;
    esp_netif_inherent_config_t base = ESP_NETIF_INHERENT_DEFAULT_ETH();
    base.route_prio = 200;
    esp_netif_config_t ncfg = { .base = &base, .driver = NULL, .stack = ESP_NETIF_NETSTACK_DEFAULT_ETH };
    esp_netif_t *netif = esp_netif_new(&ncfg);
    esp_netif_attach(netif, esp_eth_new_netif_glue(h));
    esp_eth_start(h);
    ESP_LOGI(TAG, "Ethernet started (QEMU openeth)");
    return netif;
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
    // GPIO12 powers the PHY. Either way it must be high before EMAC init.
    gpio_reset_pin(power_gpio);
    gpio_set_direction(power_gpio, GPIO_MODE_OUTPUT);
    gpio_set_level(power_gpio, 1);
    vTaskDelay(pdMS_TO_TICKS(20));

    eth_mac_config_t mac_config = ETH_MAC_DEFAULT_CONFIG();
    eth_esp32_emac_config_t emac = ETH_ESP32_EMAC_DEFAULT_CONFIG();
    emac.smi_gpio.mdc_num = 23;
    emac.smi_gpio.mdio_num = 18;
    emac.clock_config.rmii.clock_mode = clk_mode;
    emac.clock_config.rmii.clock_gpio = clk_gpio;
    esp_eth_mac_t *mac = esp_eth_mac_new_esp32(&emac, &mac_config);

    eth_phy_config_t phy_config = ETH_PHY_DEFAULT_CONFIG();
    phy_config.phy_addr = phy_addr;
    phy_config.reset_gpio_num = -1;   // default is GPIO5, which is our UART RX on WT32
    esp_eth_phy_t *phy = esp_eth_phy_new_lan87xx(&phy_config);
    if (!mac || !phy) { ESP_LOGE(TAG, "EMAC/PHY alloc failed"); return NULL; }

    esp_eth_config_t cfg = ETH_DEFAULT_CONFIG(mac, phy);
    esp_eth_handle_t h = NULL;
    esp_err_t err = esp_eth_driver_install(&cfg, &h);
    if (err != ESP_OK) { ESP_LOGE(TAG, "driver install: %s", esp_err_to_name(err)); return NULL; }

    esp_netif_inherent_config_t base = ESP_NETIF_INHERENT_DEFAULT_ETH();
    base.route_prio = 200;   // WiFi STA default is 100: Ethernet wins the default route
    esp_netif_config_t ncfg = { .base = &base, .driver = NULL, .stack = ESP_NETIF_NETSTACK_DEFAULT_ETH };
    esp_netif_t *netif = esp_netif_new(&ncfg);
    esp_netif_attach(netif, esp_eth_new_netif_glue(h));
    err = esp_eth_start(h);
    if (err != ESP_OK) { ESP_LOGE(TAG, "start: %s", esp_err_to_name(err)); return NULL; }
    ESP_LOGI(TAG, "Ethernet started (LAN8720 addr %d)", phy_addr);
    return netif;
#endif
}

void glue_sntp_start(void (*on_sync)(struct timeval *tv)) {
    esp_sntp_config_t c = ESP_NETIF_SNTP_DEFAULT_CONFIG_MULTIPLE(2, ESP_SNTP_SERVER_LIST("pool.ntp.org", "time.google.com"));
    c.sync_cb = on_sync;
    c.start = true;
    c.smooth_sync = false;
    esp_netif_sntp_init(&c);
}
