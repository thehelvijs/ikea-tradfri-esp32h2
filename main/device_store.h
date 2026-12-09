#pragma once

#include <stdbool.h>
#include <stdint.h>

#define MAX_DEVICES 16

typedef enum {
  DEV_ROLE_UNKNOWN = 0,
  DEV_ROLE_LIGHT   = 1,
  DEV_ROLE_REMOTE  = 2,
} dev_role_t;

#define CAP_ONOFF  0x01
#define CAP_LEVEL  0x02
#define CAP_COLOR  0x04
#define CAP_GROUPS 0x08

typedef struct {
  uint8_t in_use;
  uint8_t role; /* dev_role_t */
  uint8_t endpoint;
  uint8_t caps; /* CAP_* bitmask */
  uint16_t short_addr;
  uint16_t group_id;    /* 0 = none */
  uint8_t ieee_addr[8]; /* little-endian, as used by the stack */
  char manufacturer[33];
  char model[33];
} device_t;

void device_store_init(void);

/* All functions copy data in/out; indices are 0..MAX_DEVICES-1. Return -1 when not found. */
bool device_store_get(int idx, device_t* out);
int device_store_find_short(uint16_t short_addr);
int device_store_find_ieee(const uint8_t ieee[8]);
/* Insert or update by IEEE address (updates short address on rejoin). Returns index or -1 if full. */
int device_store_upsert(const uint8_t ieee[8], uint16_t short_addr);
bool device_store_set(int idx, const device_t* dev);
bool device_store_forget(int idx);
void device_store_clear(void);
int device_store_count(void);

const char* device_role_str(uint8_t role);
/* Writes e.g. "onoff,level,color,groups" (or "-") into buf. */
void device_caps_str(uint8_t caps, char* buf, int len);
/* Formats IEEE (stored little-endian) as big-endian "aa:bb:..". buf >= 24 bytes. */
void ieee_to_str(const uint8_t ieee[8], char* buf);
