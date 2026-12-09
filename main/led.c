#include "led.h"

#include "driver/gpio.h"
#include "esp_timer.h"

#define LED_GPIO     GPIO_NUM_13
#define LED_PULSE_US (60 * 1000)

static esp_timer_handle_t s_off_timer;

static void led_off_cb(void* arg) {
  gpio_set_level(LED_GPIO, 0);
}

void led_init(void) {
  gpio_config_t io = {
      .pin_bit_mask = 1ULL << LED_GPIO,
      .mode         = GPIO_MODE_OUTPUT,
  };
  gpio_set_level(LED_GPIO, 0);
  gpio_config(&io);
  gpio_set_level(LED_GPIO, 0);

  const esp_timer_create_args_t args = {
      .callback = led_off_cb,
      .name     = "led_off",
  };
  esp_timer_create(&args, &s_off_timer);
}

void led_pulse_tx(void) {
  if (!s_off_timer) {
    return;
  }
  gpio_set_level(LED_GPIO, 1);
  esp_timer_stop(s_off_timer); /* restart extends the pulse */
  esp_timer_start_once(s_off_timer, LED_PULSE_US);
}
