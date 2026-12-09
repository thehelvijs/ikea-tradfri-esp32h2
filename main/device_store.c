#include "device_store.h"

#include <stdio.h>
#include <string.h>

#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "nvs.h"

#define NVS_NS  "tradfri"
#define NVS_KEY "devs"

static device_t s_devs[MAX_DEVICES];
static SemaphoreHandle_t s_mutex;

static void save_locked(void) {
  nvs_handle_t h;
  if (nvs_open(NVS_NS, NVS_READWRITE, &h) != ESP_OK) {
    return;
  }
  nvs_set_blob(h, NVS_KEY, s_devs, sizeof(s_devs));
  nvs_commit(h);
  nvs_close(h);
}

void device_store_init(void) {
  s_mutex = xSemaphoreCreateMutex();
  memset(s_devs, 0, sizeof(s_devs));

  nvs_handle_t h;
  if (nvs_open(NVS_NS, NVS_READONLY, &h) != ESP_OK) {
    return;
  }
  size_t len = sizeof(s_devs);
  if (nvs_get_blob(h, NVS_KEY, s_devs, &len) != ESP_OK || len != sizeof(s_devs)) {
    memset(s_devs, 0, sizeof(s_devs)); /* missing or layout changed */
  }
  nvs_close(h);
}

bool device_store_get(int idx, device_t* out) {
  bool ok = false;
  if (idx < 0 || idx >= MAX_DEVICES) {
    return false;
  }
  xSemaphoreTake(s_mutex, portMAX_DELAY);
  if (s_devs[idx].in_use) {
    *out = s_devs[idx];
    ok   = true;
  }
  xSemaphoreGive(s_mutex);
  return ok;
}

int device_store_find_short(uint16_t short_addr) {
  int found = -1;
  xSemaphoreTake(s_mutex, portMAX_DELAY);
  for (int i = 0; i < MAX_DEVICES; i++) {
    if (s_devs[i].in_use && s_devs[i].short_addr == short_addr) {
      found = i;
      break;
    }
  }
  xSemaphoreGive(s_mutex);
  return found;
}

static int find_ieee_locked(const uint8_t ieee[8]) {
  for (int i = 0; i < MAX_DEVICES; i++) {
    if (s_devs[i].in_use && memcmp(s_devs[i].ieee_addr, ieee, 8) == 0) {
      return i;
    }
  }
  return -1;
}

int device_store_find_ieee(const uint8_t ieee[8]) {
  xSemaphoreTake(s_mutex, portMAX_DELAY);
  int found = find_ieee_locked(ieee);
  xSemaphoreGive(s_mutex);
  return found;
}

int device_store_upsert(const uint8_t ieee[8], uint16_t short_addr) {
  xSemaphoreTake(s_mutex, portMAX_DELAY);
  int idx = find_ieee_locked(ieee);
  if (idx < 0) {
    for (int i = 0; i < MAX_DEVICES; i++) {
      if (!s_devs[i].in_use) {
        idx = i;
        memset(&s_devs[i], 0, sizeof(device_t));
        s_devs[i].in_use = 1;
        memcpy(s_devs[i].ieee_addr, ieee, 8);
        break;
      }
    }
  }
  if (idx >= 0) {
    /* A different stale entry may still hold this short address. */
    for (int i = 0; i < MAX_DEVICES; i++) {
      if (i != idx && s_devs[i].in_use && s_devs[i].short_addr == short_addr) {
        s_devs[i].short_addr = 0xFFFF;
      }
    }
    s_devs[idx].short_addr = short_addr;
    save_locked();
  }
  xSemaphoreGive(s_mutex);
  return idx;
}

bool device_store_set(int idx, const device_t* dev) {
  if (idx < 0 || idx >= MAX_DEVICES) {
    return false;
  }
  xSemaphoreTake(s_mutex, portMAX_DELAY);
  bool ok = s_devs[idx].in_use;
  if (ok) {
    s_devs[idx]        = *dev;
    s_devs[idx].in_use = 1;
    save_locked();
  }
  xSemaphoreGive(s_mutex);
  return ok;
}

bool device_store_forget(int idx) {
  if (idx < 0 || idx >= MAX_DEVICES) {
    return false;
  }
  xSemaphoreTake(s_mutex, portMAX_DELAY);
  bool ok = s_devs[idx].in_use;
  if (ok) {
    memset(&s_devs[idx], 0, sizeof(device_t));
    save_locked();
  }
  xSemaphoreGive(s_mutex);
  return ok;
}

void device_store_clear(void) {
  xSemaphoreTake(s_mutex, portMAX_DELAY);
  memset(s_devs, 0, sizeof(s_devs));
  save_locked();
  xSemaphoreGive(s_mutex);
}

int device_store_count(void) {
  int n = 0;
  xSemaphoreTake(s_mutex, portMAX_DELAY);
  for (int i = 0; i < MAX_DEVICES; i++) {
    n += s_devs[i].in_use ? 1 : 0;
  }
  xSemaphoreGive(s_mutex);
  return n;
}

const char* device_role_str(uint8_t role) {
  switch (role) {
    case DEV_ROLE_LIGHT: return "light";
    case DEV_ROLE_REMOTE: return "remote";
    default: return "unknown";
  }
}

void device_caps_str(uint8_t caps, char* buf, int len) {
  static const struct {
    uint8_t bit;
    const char* name;
  } names[] = {
      {CAP_ONOFF, "onoff"},
      {CAP_LEVEL, "level"},
      {CAP_COLOR, "color"},
      {CAP_GROUPS, "groups"},
  };
  int pos = 0;
  buf[0]  = '\0';
  for (size_t i = 0; i < sizeof(names) / sizeof(names[0]); i++) {
    if ((caps & names[i].bit) && pos < len) {
      pos += snprintf(buf + pos, len - pos, "%s%s", pos ? "," : "", names[i].name);
    }
  }
  if (pos == 0) {
    snprintf(buf, len, "-");
  }
}

void ieee_to_str(const uint8_t ieee[8], char* buf) {
  sprintf(buf, "%02x:%02x:%02x:%02x:%02x:%02x:%02x:%02x", ieee[7], ieee[6], ieee[5], ieee[4], ieee[3], ieee[2], ieee[1], ieee[0]);
}
