/*
 * Line-based CLI on the native USB Serial/JTAG port.
 *
 * Input:  one command per line ("\n" or "\r\n"), no echo.
 * Output: exactly one "OK ..." or "ERR ..." line per command, optionally preceded by "DEV ..." lines.
 *         Asynchronous events are "EVT ..." lines and may appear at any time between commands.
 */
#include "serial_cli.h"

#include <ctype.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "device_store.h"
#include "driver/usb_serial_jtag.h"
#include "driver/usb_serial_jtag_vfs.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "zb_tradfri.h"

#define LINE_MAX_LEN 192
#define MAX_ARGS     8
#define ERR_LEN      80

static SemaphoreHandle_t s_out_mutex;

void cli_printf(const char* fmt, ...) {
  char line[320];
  va_list ap;
  va_start(ap, fmt);
  int len = vsnprintf(line, sizeof(line) - 1, fmt, ap);
  va_end(ap);
  if (len < 0) {
    return;
  }
  if (len > (int)sizeof(line) - 2) {
    len = sizeof(line) - 2;
  }
  line[len++] = '\n';
  line[len]   = '\0';

  if (s_out_mutex) {
    xSemaphoreTake(s_out_mutex, portMAX_DELAY);
  }
  /* stdout goes through the USB Serial/JTAG driver, which drops output after ~50 ms
   * when no host is reading, so this never stalls the caller for long. */
  fwrite(line, 1, len, stdout);
  fflush(stdout);
  if (s_out_mutex) {
    xSemaphoreGive(s_out_mutex);
  }
}

/* ------------------------------------------------------------------ parsing */

static bool parse_uint(const char* s, unsigned long max, unsigned long* out) {
  char* end;
  if (!s || !*s || *s == '-') {
    return false;
  }
  unsigned long v = strtoul(s, &end, 0);
  if (*end != '\0' || v > max) {
    return false;
  }
  *out = v;
  return true;
}

/* "0..254" or "0..100%" */
static bool parse_level(const char* s, uint16_t* out) {
  size_t len = strlen(s);
  unsigned long v;
  if (len > 1 && s[len - 1] == '%') {
    char tmp[8];
    if (len - 1 >= sizeof(tmp)) {
      return false;
    }
    memcpy(tmp, s, len - 1);
    tmp[len - 1] = '\0';
    if (!parse_uint(tmp, 100, &v)) {
      return false;
    }
    *out = (uint16_t)((v * 254 + 50) / 100);
    return true;
  }
  if (!parse_uint(s, 254, &v)) {
    return false;
  }
  *out = (uint16_t)v;
  return true;
}

/* "<mireds>" or "<kelvin>K"; clamped to 153..500 mireds. */
static bool parse_ct(const char* s, uint16_t* out) {
  size_t len = strlen(s);
  unsigned long v;
  unsigned long mireds;
  if (len > 1 && (s[len - 1] == 'K' || s[len - 1] == 'k')) {
    char tmp[8];
    if (len - 1 >= sizeof(tmp)) {
      return false;
    }
    memcpy(tmp, s, len - 1);
    tmp[len - 1] = '\0';
    if (!parse_uint(tmp, 20000, &v) || v < 1000) {
      return false;
    }
    mireds = (1000000UL + v / 2) / v;
  } else {
    if (!parse_uint(s, 1000, &v) || v == 0) {
      return false;
    }
    mireds = v;
  }
  if (mireds < 153) {
    mireds = 153;
  }
  if (mireds > 500) {
    mireds = 500;
  }
  *out = (uint16_t)mireds;
  return true;
}

/* CIE coordinate: "0.0".."1.0" or integer 0..65279 */
static bool parse_xy(const char* s, uint16_t* out) {
  if (strchr(s, '.')) {
    char* end;
    float f = strtof(s, &end);
    if (*end != '\0' || f < 0.0f || f > 1.0f) {
      return false;
    }
    unsigned long v = (unsigned long)(f * 65535.0f + 0.5f);
    *out            = (uint16_t)(v > 0xFEFF ? 0xFEFF : v);
    return true;
  }
  unsigned long v;
  if (!parse_uint(s, 0xFEFF, &v)) {
    return false;
  }
  *out = (uint16_t)v;
  return true;
}

static bool parse_gid(const char* s, uint16_t* out) {
  unsigned long v;
  if (s && strncmp(s, "g:", 2) == 0) {
    s += 2;
  }
  if (!parse_uint(s, 0xFFF7, &v) || v == 0) {
    return false;
  }
  *out = (uint16_t)v;
  return true;
}

/* ---------------------------------------------------------------- commands */

static void reply_err(const char* err) {
  cli_printf("ERR %s", err);
}

static void cmd_list(void) {
  int count = 0;
  for (int i = 0; i < MAX_DEVICES; i++) {
    device_t d;
    if (!device_store_get(i, &d)) {
      continue;
    }
    char ieee[24], caps[40];
    ieee_to_str(d.ieee_addr, ieee);
    device_caps_str(d.caps, caps, sizeof(caps));
    cli_printf("DEV id=%d role=%s short=0x%04x ieee=%s ep=%u caps=%s group=0x%04x manufacturer=\"%s\" model=\"%s\"", i, device_role_str(d.role), d.short_addr, ieee, d.endpoint,
               caps, d.group_id, d.manufacturer, d.model);
    count++;
  }
  cli_printf("OK count=%d", count);
}

static void send_and_reply(const char* name, const char* detail, const char* target_arg, const zb_cmd_t* cmd) {
  char err[ERR_LEN], tgt[24];
  zb_target_t t;
  if (!zb_parse_target(target_arg, &t, err, sizeof(err))) {
    reply_err(err);
    return;
  }
  int frames = zb_send(&t, cmd, err, sizeof(err));
  if (frames < 0) {
    reply_err(err);
    return;
  }
  zb_target_str(&t, tgt, sizeof(tgt));
  cli_printf("OK %s%s target=%s frames=%d", name, detail, tgt, frames);
}

static bool parse_transition(const char* s, uint16_t* out, char* err) {
  unsigned long v;
  *out = 0;
  if (!s) {
    return true;
  }
  if (!parse_uint(s, 65535, &v)) {
    snprintf(err, ERR_LEN, "bad transition '%s' (tenths of a second)", s);
    return false;
  }
  *out = (uint16_t)v;
  return true;
}

static void cmd_help(void) {
  static const char* lines[] = {
      "ping | status | list | permit [sec] | help",
      "on|off|toggle [target] | level <0-254|0-100%> [target] [ds] | ct <mireds|kelvinK> [target] [ds]",
      "color <x> <y> [target] [ds] | identify [target] [sec] | state [target] | discover <target>",
      "group add|del <target> <gid> | bind <remote> <bulb|g:gid|self> | bind-group <remote> [gid]",
      "bind-self <remote> | unbind <remote> <bulb|g:gid|self> | relay on [target] | relay off",
      "forget <target> | debug on|off | factory-reset",
      "target: <id> | 0x<short> | g:<gid> | all (default)",
  };
  for (size_t i = 0; i < sizeof(lines) / sizeof(lines[0]); i++) {
    cli_printf("DEV help %s", lines[i]);
  }
  cli_printf("OK help");
}

static void handle_line(int argc, char** argv) {
  char err[ERR_LEN];
  char detail[48];
  const char* cmd = argv[0];
  zb_cmd_t zc     = {0};

  if (strcmp(cmd, "ping") == 0) {
    cli_printf("OK pong");
  } else if (strcmp(cmd, "help") == 0) {
    cmd_help();
  } else if (strcmp(cmd, "status") == 0) {
    char buf[256];
    zb_status(buf, sizeof(buf));
    cli_printf("OK %s", buf);
  } else if (strcmp(cmd, "list") == 0) {
    cmd_list();
  } else if (strcmp(cmd, "permit") == 0) {
    unsigned long sec = 180;
    if (argc > 1 && !parse_uint(argv[1], 254, &sec)) {
      reply_err("permit seconds must be 0..254");
    } else if (!zb_permit((uint8_t)sec, err, sizeof(err))) {
      reply_err(err);
    } else {
      cli_printf("OK permit=%lu", sec);
    }
  } else if (strcmp(cmd, "on") == 0 || strcmp(cmd, "off") == 0 || strcmp(cmd, "toggle") == 0) {
    zc.kind = cmd[1] == 'n' ? ZB_CMD_ON : cmd[1] == 'f' ? ZB_CMD_OFF : ZB_CMD_TOGGLE;
    send_and_reply(cmd, "", argc > 1 ? argv[1] : NULL, &zc);
  } else if (strcmp(cmd, "level") == 0) {
    if (argc < 2 || !parse_level(argv[1], &zc.a)) {
      reply_err("level must be 0..254 or 0..100%");
      return;
    }
    if (!parse_transition(argc > 3 ? argv[3] : NULL, &zc.transition, err)) {
      reply_err(err);
      return;
    }
    zc.kind       = ZB_CMD_LEVEL;
    zc.with_onoff = true;
    snprintf(detail, sizeof(detail), " level=%u", zc.a);
    send_and_reply("level", detail, argc > 2 ? argv[2] : NULL, &zc);
  } else if (strcmp(cmd, "ct") == 0) {
    if (argc < 2 || !parse_ct(argv[1], &zc.a)) {
      reply_err("ct must be mireds (153..500) or kelvin like 2700K");
      return;
    }
    if (!parse_transition(argc > 3 ? argv[3] : NULL, &zc.transition, err)) {
      reply_err(err);
      return;
    }
    zc.kind = ZB_CMD_CT;
    snprintf(detail, sizeof(detail), " mireds=%u", zc.a);
    send_and_reply("ct", detail, argc > 2 ? argv[2] : NULL, &zc);
  } else if (strcmp(cmd, "color") == 0) {
    if (argc < 3 || !parse_xy(argv[1], &zc.a) || !parse_xy(argv[2], &zc.b)) {
      reply_err("color needs x y as 0.0..1.0 or 0..65279");
      return;
    }
    if (!parse_transition(argc > 4 ? argv[4] : NULL, &zc.transition, err)) {
      reply_err(err);
      return;
    }
    zc.kind = ZB_CMD_COLOR;
    snprintf(detail, sizeof(detail), " x=%u y=%u", zc.a, zc.b);
    send_and_reply("color", detail, argc > 3 ? argv[3] : NULL, &zc);
  } else if (strcmp(cmd, "identify") == 0) {
    unsigned long sec = 5;
    if (argc > 2 && !parse_uint(argv[2], 3600, &sec)) {
      reply_err("identify seconds must be 0..3600");
      return;
    }
    zc.kind = ZB_CMD_IDENTIFY;
    zc.a    = (uint16_t)sec;
    snprintf(detail, sizeof(detail), " sec=%lu", sec);
    send_and_reply("identify", detail, argc > 1 ? argv[1] : NULL, &zc);
  } else if (strcmp(cmd, "state") == 0) {
    zc.kind = ZB_CMD_STATE;
    send_and_reply("state", "", argc > 1 ? argv[1] : NULL, &zc);
  } else if (strcmp(cmd, "discover") == 0) {
    zb_target_t t;
    if (argc < 2) {
      reply_err("usage: discover <target>");
    } else if (!zb_parse_target(argv[1], &t, err, sizeof(err)) || !zb_discover(&t, err, sizeof(err))) {
      reply_err(err);
    } else {
      cli_printf("OK discover id=%d", t.dev);
    }
  } else if (strcmp(cmd, "bindings") == 0) {
    zb_target_t t;
    if (argc < 2) {
      reply_err("usage: bindings <target>");
    } else if (!zb_parse_target(argv[1], &t, err, sizeof(err)) || !zb_bindings(&t, err, sizeof(err))) {
      reply_err(err);
    } else {
      cli_printf("OK bindings id=%d hint=\"press a remote button now to wake it\"", t.dev);
    }
  } else if (strcmp(cmd, "swver") == 0) {
    zb_target_t t;
    if (argc < 2) {
      reply_err("usage: swver <target>");
    } else if (!zb_parse_target(argv[1], &t, err, sizeof(err)) || !zb_swver(&t, err, sizeof(err))) {
      reply_err(err);
    } else {
      cli_printf("OK swver id=%d", t.dev);
    }
  } else if (strcmp(cmd, "group") == 0) {
    zb_target_t t;
    uint16_t gid;
    bool add = argc > 1 && strcmp(argv[1], "add") == 0;
    bool del = argc > 1 && strcmp(argv[1], "del") == 0;
    if (argc < 4 || (!add && !del)) {
      reply_err("usage: group add|del <target> <gid>");
    } else if (!parse_gid(argv[3], &gid)) {
      reply_err("gid must be 1..0xfff7");
    } else if (!zb_parse_target(argv[2], &t, err, sizeof(err))) {
      reply_err(err);
    } else {
      int frames = zb_group(add, &t, gid, err, sizeof(err));
      if (frames < 0) {
        reply_err(err);
      } else {
        cli_printf("OK group %s gid=0x%04x frames=%d", argv[1], gid, frames);
      }
    }
  } else if (strcmp(cmd, "bind") == 0 || strcmp(cmd, "unbind") == 0 || strcmp(cmd, "bind-self") == 0) {
    bool unbind = cmd[0] == 'u';
    bool self   = strcmp(cmd, "bind-self") == 0;
    zb_target_t remote, dst;
    if (argc < (self ? 2 : 3)) {
      reply_err(self ? "usage: bind-self <remote>" : "usage: bind|unbind <remote> <bulb|g:gid|self>");
      return;
    }
    if (!zb_parse_target(argv[1], &remote, err, sizeof(err)) || !zb_parse_target(self ? "self" : argv[2], &dst, err, sizeof(err))) {
      reply_err(err);
      return;
    }
    int clusters = zb_bind(unbind, &remote, &dst, err, sizeof(err));
    if (clusters < 0) {
      reply_err(err);
      return;
    }
    char dst_s[24];
    zb_target_str(&dst, dst_s, sizeof(dst_s));
    cli_printf("OK %s remote=%d dst=%s clusters=%d hint=\"press a remote button now to wake it\"", unbind ? "unbind" : "bind", remote.dev, dst_s, clusters);
  } else if (strcmp(cmd, "bind-group") == 0) {
    zb_target_t remote;
    uint16_t gid = 1;
    if (argc < 2) {
      reply_err("usage: bind-group <remote> [gid]");
    } else if (argc > 2 && !parse_gid(argv[2], &gid)) {
      reply_err("gid must be 1..0xfff7");
    } else if (!zb_parse_target(argv[1], &remote, err, sizeof(err))) {
      reply_err(err);
    } else {
      int lights = zb_bind_group(&remote, gid, err, sizeof(err));
      if (lights < 0) {
        reply_err(err);
      } else {
        cli_printf("OK bind-group remote=%d gid=0x%04x lights=%d hint=\"press a remote button now to wake it\"", remote.dev, gid, lights);
      }
    }
  } else if (strcmp(cmd, "relay") == 0) {
    zb_target_t t;
    bool on  = argc > 1 && strcmp(argv[1], "on") == 0;
    bool off = argc > 1 && strcmp(argv[1], "off") == 0;
    if (!on && !off) {
      reply_err("usage: relay on [target] | relay off");
    } else if (!zb_parse_target(on && argc > 2 ? argv[2] : NULL, &t, err, sizeof(err)) || !zb_relay_set(on, &t, err, sizeof(err))) {
      reply_err(err);
    } else if (on) {
      char tgt[24];
      zb_target_str(&t, tgt, sizeof(tgt));
      cli_printf("OK relay=on relay_to=%s", tgt);
    } else {
      cli_printf("OK relay=off");
    }
  } else if (strcmp(cmd, "forget") == 0) {
    zb_target_t t;
    if (argc < 2) {
      reply_err("usage: forget <target>");
    } else if (!zb_parse_target(argv[1], &t, err, sizeof(err)) || !zb_forget(&t, err, sizeof(err))) {
      reply_err(err);
    } else {
      cli_printf("OK forget id=%d", t.dev);
    }
  } else if (strcmp(cmd, "debug") == 0) {
    if (argc > 1 && strcmp(argv[1], "on") == 0) {
      esp_log_level_set("*", ESP_LOG_INFO);
      cli_printf("OK debug=on");
    } else if (argc > 1 && strcmp(argv[1], "off") == 0) {
      esp_log_level_set("*", ESP_LOG_ERROR);
      cli_printf("OK debug=off");
    } else {
      reply_err("usage: debug on|off");
    }
  } else if (strcmp(cmd, "factory-reset") == 0) {
    cli_printf("OK factory-reset rebooting");
    vTaskDelay(pdMS_TO_TICKS(200));
    zb_factory_reset();
  } else {
    snprintf(err, sizeof(err), "unknown command '%.32s' (try help)", cmd);
    reply_err(err);
  }
}

static void process_line(char* line) {
  char* argv[MAX_ARGS];
  int argc   = 0;
  char* save = NULL;
  for (char* tok = strtok_r(line, " \t", &save); tok && argc < MAX_ARGS; tok = strtok_r(NULL, " \t", &save)) {
    argv[argc++] = tok;
  }
  if (argc > 0) {
    handle_line(argc, argv);
  }
}

static void cli_task(void* arg) {
  char line[LINE_MAX_LEN];
  size_t len    = 0;
  bool overflow = false;
  uint8_t buf[64];

  for (;;) {
    int n = usb_serial_jtag_read_bytes(buf, sizeof(buf), portMAX_DELAY);
    for (int i = 0; i < n; i++) {
      char c = (char)buf[i];
      if (c == '\n' || c == '\r') {
        if (overflow) {
          reply_err("line too long");
        } else if (len > 0) {
          line[len] = '\0';
          process_line(line);
        }
        len      = 0;
        overflow = false;
      } else if (len < sizeof(line) - 1) {
        if (isprint((unsigned char)c) || c == '\t') {
          line[len++] = c;
        }
      } else {
        overflow = true;
      }
    }
  }
}

void serial_cli_init(void) {
  s_out_mutex                         = xSemaphoreCreateMutex();
  usb_serial_jtag_driver_config_t cfg = {
      .tx_buffer_size = 2048,
      .rx_buffer_size = 512,
  };
  ESP_ERROR_CHECK(usb_serial_jtag_driver_install(&cfg));
  usb_serial_jtag_vfs_use_driver();
  usb_serial_jtag_vfs_set_tx_line_endings(ESP_LINE_ENDINGS_LF);
  xTaskCreate(cli_task, "cli", 4096, NULL, 4, NULL);
}
