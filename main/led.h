#pragma once

/* Blue onboard LED (GPIO13, active-high). Lit only while Zigbee commands are sent. */
void led_init(void);
void led_pulse_tx(void);
