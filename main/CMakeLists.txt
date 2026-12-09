idf_component_register(SRCS "main.c" "led.c" "device_store.c" "zb_tradfri.c" "serial_cli.c"
                       INCLUDE_DIRS "."
                       PRIV_REQUIRES nvs_flash esp_driver_gpio esp_driver_usb_serial_jtag esp_timer vfs)
