/*
 * ikea-tradfri: ESP32-H2 SuperMini Zigbee coordinator for IKEA Tradfri lights and remotes,
 * controlled over the native USB Serial/JTAG port (see README.md).
 */
#include "device_store.h"
#include "driver/gpio.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "led.h"
#include "nvs_flash.h"
#include "serial_cli.h"
#include "zb_tradfri.h"

#define BOOT_BUTTON_GPIO GPIO_NUM_9 /* active-low, external/internal pull-up */

/* Short press on BOOT opens permit-join for 180 s. Polling keeps it simple and debounced. */
static void button_task(void* arg) {
  gpio_config_t io = {
      .pin_bit_mask = 1ULL << BOOT_BUTTON_GPIO,
      .mode         = GPIO_MODE_INPUT,
      .pull_up_en   = GPIO_PULLUP_ENABLE,
  };
  gpio_config(&io);

  int low_ms = 0;
  for (;;) {
    vTaskDelay(pdMS_TO_TICKS(20));
    if (gpio_get_level(BOOT_BUTTON_GPIO) == 0) {
      low_ms += 20;
    } else {
      if (low_ms >= 60 && low_ms < 3000) {
        zb_button_permit();
      }
      low_ms = 0;
    }
  }
}

void app_main(void) {
  led_init();

  esp_err_t err = nvs_flash_init();
  if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
    ESP_ERROR_CHECK(nvs_flash_erase());
    err = nvs_flash_init();
  }
  ESP_ERROR_CHECK(err);

  device_store_init();
  serial_cli_init();
  zb_tradfri_start();
  xTaskCreate(button_task, "button", 2048, NULL, 3, NULL);
}
