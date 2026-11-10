idf_component_register(
    SRCS "main.c" "config.c" "logbuf.c" "net_eth.c" "timekeep.c" "ov5647_mode.c" "camera.c"
         "mp4_mux.c" "recorder.c" "segq.c" "storage.c" "ota.c" "http_api.c" "isp_tune.c"
    INCLUDE_DIRS "."
    REQUIRES esp_eth esp_netif esp_event esp_timer esp_app_format nvs_flash esp_http_server esp_driver_jpeg
             fatfs sdmmc esp_driver_sdmmc esp_driver_i2c esp_driver_ppa esp_driver_tsens json mbedtls
             lwip app_update espressif__esp_h264
)

# Fault-injection test builds only: idf.py -B build_fault -DP4DOME_FAULT=crash|norecord|disk build
if(DEFINED P4DOME_FAULT)
    message(WARNING "p4-dome FAULT-INJECTION build: ${P4DOME_FAULT}")
    target_compile_definitions(${COMPONENT_LIB} PRIVATE P4DOME_FAULT_${P4DOME_FAULT}=1)
endif()
