#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

typedef enum {
  TGT_DEVICE, /* known device (dev >= 0) or raw short address (dev == -1) */
  TGT_GROUP,
  TGT_ALL,  /* every known light */
  TGT_SELF, /* the coordinator itself (bind targets only) */
} zb_target_kind_t;

typedef struct {
  zb_target_kind_t kind;
  int dev;       /* device index, -1 for raw short address */
  uint16_t addr; /* short or group address */
  uint8_t ep;
} zb_target_t;

typedef enum {
  ZB_CMD_ON,
  ZB_CMD_OFF,
  ZB_CMD_TOGGLE,
  ZB_CMD_LEVEL,      /* a = level 0..254 */
  ZB_CMD_CT,         /* a = mireds */
  ZB_CMD_COLOR,      /* a = x, b = y (0..65279) */
  ZB_CMD_IDENTIFY,   /* a = seconds */
  ZB_CMD_STATE,      /* read on/off, level, color temperature */
  ZB_CMD_LEVEL_MOVE, /* relay only: a = mode, b = rate */
  ZB_CMD_LEVEL_STEP, /* relay only: a = mode, b = step size */
  ZB_CMD_LEVEL_STOP, /* relay only */
} zb_cmd_kind_t;

typedef struct {
  zb_cmd_kind_t kind;
  uint16_t a;
  uint16_t b;
  uint16_t transition; /* tenths of a second */
  bool with_onoff;     /* level commands: use the "with On/Off" variant */
} zb_cmd_t;

/* Starts the Zigbee coordinator task. Call after NVS and device_store are ready. */
void zb_tradfri_start(void);

/* All functions below are called from the CLI task. On failure they return false / -1
 * and write a short reason into err. */
bool zb_parse_target(const char* s, zb_target_t* t, char* err, size_t n);
void zb_target_str(const zb_target_t* t, char* buf, size_t n);

bool zb_is_ready(void);
void zb_status(char* buf, size_t n);
bool zb_permit(uint8_t seconds, char* err, size_t n);

/* Returns frames sent (>= 1) or -1. */
int zb_send(const zb_target_t* t, const zb_cmd_t* cmd, char* err, size_t n);
int zb_group(bool add, const zb_target_t* t, uint16_t gid, char* err, size_t n);
bool zb_discover(const zb_target_t* t, char* err, size_t n);
bool zb_bindings(const zb_target_t* t, char* err, size_t n);
bool zb_swver(const zb_target_t* t, char* err, size_t n);

/* Remote binding. dst may be a device, a group or self. Returns clusters requested or -1. */
int zb_bind(bool unbind, const zb_target_t* remote, const zb_target_t* dst, char* err, size_t n);
/* Adds all known lights + the coordinator to gid and binds the remote to it. Returns lights added or -1. */
int zb_bind_group(const zb_target_t* remote, uint16_t gid, char* err, size_t n);

bool zb_relay_set(bool on, const zb_target_t* t, char* err, size_t n);
bool zb_forget(const zb_target_t* t, char* err, size_t n);
void zb_factory_reset(void);
/* Opens permit-join from the BOOT button (no LED). */
void zb_button_permit(void);
