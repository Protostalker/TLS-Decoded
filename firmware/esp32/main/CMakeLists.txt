idf_component_register(
    SRCS
        "app_main.cpp"
        "config.cpp"
        "net.cpp"
        "idf_glue.c"
        "serial_poller.cpp"
        "serial_diag.cpp"
        "polldiag.cpp"
        "netcfg.cpp"
        "ringbuf.cpp"
        "store.cpp"
        "record.cpp"
        "uplink.cpp"
        "http_util.cpp"
        "ota.cpp"
        "health.cpp"
        "console.cpp"
        "webui.cpp"
    INCLUDE_DIRS "."
    EMBED_TXTFILES "certs/server_ca.pem"
    REQUIRES
        nvs_flash esp_netif esp_eth esp_wifi esp_event esp_http_client
        esp_https_ota esp_http_server app_update esp_partition driver
        esp_driver_uart esp_driver_gpio mbedtls json esp_timer lwip
        bootloader_support esp_app_format spi_flash
)
target_compile_options(${COMPONENT_LIB} PRIVATE -Wall -Wextra -Wno-unused-parameter -Wno-missing-field-initializers)
