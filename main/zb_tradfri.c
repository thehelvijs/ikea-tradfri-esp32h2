/*
 * Zigbee coordinator for IKEA Tradfri lights and remotes (esp-zigbee-lib 1.6.x).
 *
 * Threading: the stack runs in its own task. Everything called from the CLI task takes
 * esp_zb_lock first; stack callbacks (signals, ZDO/ZCL responses, APS indications) already
 * run in the Zigbee task and use the *_unlocked helpers directly.
 */
#include "zb_tradfri.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "device_store.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_zigbee_core.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "led.h"
#include "nvs.h"
#include "serial_cli.h"
#include "test/esp_zigbee_test_utils.h"

static const char* TAG = "zb_tradfri";

#define COORD_EP          1
#define MAX_CHILDREN      16
#define BIND_MAX_ATTEMPTS 5
#define BIND_RETRY_MS     3000
#define NVS_NS            "tradfri"

#define CL_BASIC    0x0000
#define CL_IDENTIFY 0x0003
#define CL_GROUPS   0x0004
#define CL_SCENES   0x0005
#define CL_ONOFF    0x0006
#define CL_LEVEL    0x0008
#define CL_COLOR    0x0300

static volatile bool s_formed;
static int64_t s_permit_until_us;
static bool s_relay_on;
static zb_target_t s_relay_target;

/* ------------------------------------------------------------------ helpers */

static int permit_remaining(void) {
  int64_t left = s_permit_until_us - esp_timer_get_time();
  return left > 0 ? (int)((left + 999999) / 1000000) : 0;
}

static bool lock(char* err, size_t n) {
  if (!s_formed) {
    snprintf(err, n, "network not ready");
    return false;
  }
  esp_zb_lock_acquire(portMAX_DELAY);
  return true;
}

static void unlock(void) {
  esp_zb_lock_release();
}

static void fill_basic(esp_zb_zcl_basic_cmd_t* b, esp_zb_zcl_address_mode_t* mode, const zb_target_t* t) {
  b->src_endpoint          = COORD_EP;
  b->dst_addr_u.addr_short = t->addr;
  if (t->kind == TGT_GROUP) {
    *mode           = ESP_ZB_APS_ADDR_MODE_16_GROUP_ENDP_NOT_PRESENT;
    b->dst_endpoint = 0xFF;
  } else {
    *mode           = ESP_ZB_APS_ADDR_MODE_16_ENDP_PRESENT;
    b->dst_endpoint = t->ep;
  }
}

static void read_attrs(const zb_target_t* t, uint16_t cluster, uint16_t* attrs, uint8_t count) {
  esp_zb_zcl_read_attr_cmd_t req = {0};
  fill_basic(&req.zcl_basic_cmd, &req.address_mode, t);
  req.clusterID   = cluster;
  req.direction   = ESP_ZB_ZCL_CMD_DIRECTION_TO_SRV;
  req.attr_number = count;
  req.attr_field  = attrs;
  led_pulse_tx();
  esp_zb_zcl_read_attr_cmd_req(&req);
}

/* Sends one command to a single unicast/group target. Caller holds the lock or runs in the stack task. */
static void send_one_unlocked(const zb_target_t* t, const zb_cmd_t* c, uint8_t caps) {
  led_pulse_tx();
  switch (c->kind) {
    case ZB_CMD_ON:
    case ZB_CMD_OFF:
    case ZB_CMD_TOGGLE: {
      esp_zb_zcl_on_off_cmd_t req = {0};
      fill_basic(&req.zcl_basic_cmd, &req.address_mode, t);
      req.on_off_cmd_id = c->kind == ZB_CMD_ON ? ESP_ZB_ZCL_CMD_ON_OFF_ON_ID : c->kind == ZB_CMD_OFF ? ESP_ZB_ZCL_CMD_ON_OFF_OFF_ID : ESP_ZB_ZCL_CMD_ON_OFF_TOGGLE_ID;
      esp_zb_zcl_on_off_cmd_req(&req);
      break;
    }
    case ZB_CMD_LEVEL: {
      esp_zb_zcl_move_to_level_cmd_t req = {0};
      fill_basic(&req.zcl_basic_cmd, &req.address_mode, t);
      req.level           = (uint8_t)c->a;
      req.transition_time = c->transition;
      if (c->with_onoff) {
        esp_zb_zcl_level_move_to_level_with_onoff_cmd_req(&req);
      } else {
        esp_zb_zcl_level_move_to_level_cmd_req(&req);
      }
      break;
    }
    case ZB_CMD_LEVEL_MOVE: {
      esp_zb_zcl_level_move_cmd_t req = {0};
      fill_basic(&req.zcl_basic_cmd, &req.address_mode, t);
      req.move_mode = (uint8_t)c->a;
      req.rate      = (uint8_t)c->b;
      if (c->with_onoff) {
        esp_zb_zcl_level_move_with_onoff_cmd_req(&req);
      } else {
        esp_zb_zcl_level_move_cmd_req(&req);
      }
      break;
    }
    case ZB_CMD_LEVEL_STEP: {
      esp_zb_zcl_level_step_cmd_t req = {0};
      fill_basic(&req.zcl_basic_cmd, &req.address_mode, t);
      req.step_mode       = (uint8_t)c->a;
      req.step_size       = (uint8_t)c->b;
      req.transition_time = c->transition;
      if (c->with_onoff) {
        esp_zb_zcl_level_step_with_onoff_cmd_req(&req);
      } else {
        esp_zb_zcl_level_step_cmd_req(&req);
      }
      break;
    }
    case ZB_CMD_LEVEL_STOP: {
      esp_zb_zcl_level_stop_cmd_t req = {0};
      fill_basic(&req.zcl_basic_cmd, &req.address_mode, t);
      esp_zb_zcl_level_stop_cmd_req(&req);
      break;
    }
    case ZB_CMD_CT: {
      esp_zb_zcl_color_move_to_color_temperature_cmd_t req = {0};
      fill_basic(&req.zcl_basic_cmd, &req.address_mode, t);
      req.color_temperature = c->a;
      req.transition_time   = c->transition;
      esp_zb_zcl_color_move_to_color_temperature_cmd_req(&req);
      break;
    }
    case ZB_CMD_COLOR: {
      esp_zb_zcl_color_move_to_color_cmd_t req = {0};
      fill_basic(&req.zcl_basic_cmd, &req.address_mode, t);
      req.color_x         = c->a;
      req.color_y         = c->b;
      req.transition_time = c->transition;
      esp_zb_zcl_color_move_to_color_cmd_req(&req);
      break;
    }
    case ZB_CMD_IDENTIFY: {
      esp_zb_zcl_identify_cmd_t req = {0};
      fill_basic(&req.zcl_basic_cmd, &req.address_mode, t);
      req.identify_time = c->a;
      esp_zb_zcl_identify_cmd_req(&req);
      break;
    }
    case ZB_CMD_STATE: {
      uint16_t onoff[] = {0x0000};
      uint16_t level[] = {0x0000};
      uint16_t ct[]    = {0x0007};
      read_attrs(t, CL_ONOFF, onoff, 1);
      if (caps == 0 || (caps & CAP_LEVEL)) {
        read_attrs(t, CL_LEVEL, level, 1);
      }
      if (caps == 0 || (caps & CAP_COLOR)) {
        read_attrs(t, CL_COLOR, ct, 1);
      }
      break;
    }
  }
}

static bool device_target(int idx, zb_target_t* t, device_t* dev) {
  if (!device_store_get(idx, dev)) {
    return false;
  }
  t->kind = TGT_DEVICE;
  t->dev  = idx;
  t->addr = dev->short_addr;
  t->ep   = dev->endpoint ? dev->endpoint : 1;
  return true;
}

/* Expands a target into unicast/group sends. Returns frames or -1. */
static int send_unlocked(const zb_target_t* t, const zb_cmd_t* c, char* err, size_t n) {
  if (t->kind == TGT_GROUP) {
    send_one_unlocked(t, c, 0);
    return 1;
  }
  if (t->kind == TGT_DEVICE) {
    device_t dev = {0};
    uint8_t caps = 0;
    if (t->dev >= 0) {
      if (!device_store_get(t->dev, &dev)) {
        snprintf(err, n, "unknown device %d", t->dev);
        return -1;
      }
      if (dev.role == DEV_ROLE_REMOTE) {
        snprintf(err, n, "device %d is a remote", t->dev);
        return -1;
      }
      caps = dev.caps;
    }
    send_one_unlocked(t, c, caps);
    return 1;
  }
  if (t->kind == TGT_ALL) {
    int sent = 0;
    for (int i = 0; i < MAX_DEVICES; i++) {
      zb_target_t one;
      device_t dev;
      if (device_target(i, &one, &dev) && dev.role == DEV_ROLE_LIGHT) {
        send_one_unlocked(&one, c, dev.caps);
        sent++;
      }
    }
    if (sent == 0) {
      snprintf(err, n, "no lights paired (use g:<gid>)");
      return -1;
    }
    return sent;
  }
  snprintf(err, n, "invalid target");
  return -1;
}

/* ---------------------------------------------------------------- discovery */

static void emit_discovered(int idx) {
  device_t d;
  char ieee[24], caps[40];
  if (!device_store_get(idx, &d)) {
    return;
  }
  ieee_to_str(d.ieee_addr, ieee);
  device_caps_str(d.caps, caps, sizeof(caps));
  cli_printf("EVT discovered id=%d role=%s short=0x%04x ieee=%s ep=%u caps=%s manufacturer=\"%s\" model=\"%s\"", idx, device_role_str(d.role), d.short_addr, ieee, d.endpoint, caps,
             d.manufacturer, d.model);
}

static bool has_cluster(const uint16_t* list, int count, uint16_t cluster) {
  for (int i = 0; i < count; i++) {
    if (list[i] == cluster) {
      return true;
    }
  }
  return false;
}

static uint8_t caps_from(const uint16_t* list, int count) {
  uint8_t caps = 0;
  caps |= has_cluster(list, count, CL_ONOFF) ? CAP_ONOFF : 0;
  caps |= has_cluster(list, count, CL_LEVEL) ? CAP_LEVEL : 0;
  caps |= has_cluster(list, count, CL_COLOR) ? CAP_COLOR : 0;
  caps |= has_cluster(list, count, CL_GROUPS) ? CAP_GROUPS : 0;
  return caps;
}

static void simple_desc_cb(esp_zb_zdp_status_t status, esp_zb_af_simple_desc_1_1_t* desc, void* ctx) {
  int idx = (int)(intptr_t)ctx;
  device_t d;
  if (!device_store_get(idx, &d)) {
    return;
  }
  if (status != ESP_ZB_ZDP_STATUS_SUCCESS || !desc) {
    cli_printf("EVT discover-failed id=%d short=0x%04x step=simple_desc status=0x%02x", idx, d.short_addr, status);
    return;
  }
  const uint16_t* in  = desc->app_cluster_list;
  const uint16_t* out = desc->app_cluster_list + desc->app_input_cluster_count;
  int n_in            = desc->app_input_cluster_count;
  int n_out           = desc->app_output_cluster_count;

  uint8_t role = DEV_ROLE_UNKNOWN;
  uint8_t caps = 0;
  if (has_cluster(in, n_in, CL_ONOFF)) {
    role = DEV_ROLE_LIGHT;
    caps = caps_from(in, n_in);
  } else if (has_cluster(out, n_out, CL_ONOFF)) {
    role = DEV_ROLE_REMOTE;
    caps = caps_from(out, n_out);
  }
  /* Keep the first endpoint that classified the device; a light outranks a remote. */
  if (role == DEV_ROLE_UNKNOWN || (d.role == DEV_ROLE_LIGHT && role != DEV_ROLE_LIGHT) || (d.role == role && d.endpoint && d.endpoint != desc->endpoint)) {
    return;
  }
  d.role     = role;
  d.caps     = caps;
  d.endpoint = desc->endpoint;
  device_store_set(idx, &d);
  emit_discovered(idx);

  zb_target_t t    = {.kind = TGT_DEVICE, .dev = idx, .addr = d.short_addr, .ep = d.endpoint};
  uint16_t attrs[] = {0x0004, 0x0005}; /* ManufacturerName, ModelIdentifier */
  read_attrs(&t, CL_BASIC, attrs, 2);
}

static void active_ep_cb(esp_zb_zdp_status_t status, uint8_t ep_count, uint8_t* ep_list, void* ctx) {
  int idx = (int)(intptr_t)ctx;
  device_t d;
  if (!device_store_get(idx, &d)) {
    return;
  }
  if (status != ESP_ZB_ZDP_STATUS_SUCCESS) {
    cli_printf("EVT discover-failed id=%d short=0x%04x step=active_ep status=0x%02x", idx, d.short_addr, status);
    return;
  }
  for (int i = 0; i < ep_count && i < 4; i++) {
    if (ep_list[i] == 0 || ep_list[i] >= 0xF0) {
      continue; /* skip ZDO and Green Power endpoints */
    }
    esp_zb_zdo_simple_desc_req_param_t req = {.addr_of_interest = d.short_addr, .endpoint = ep_list[i]};
    led_pulse_tx();
    esp_zb_zdo_simple_desc_req(&req, simple_desc_cb, ctx);
  }
}

static void discover_unlocked(int idx) {
  device_t d;
  if (!device_store_get(idx, &d)) {
    return;
  }
  esp_zb_zdo_active_ep_req_param_t req = {.addr_of_interest = d.short_addr};
  led_pulse_tx();
  esp_zb_zdo_active_ep_req(&req, active_ep_cb, (void*)(intptr_t)idx);
}

/* ------------------------------------------------------------------ binding */

typedef struct {
  esp_zb_zdo_bind_req_param_t req;
  uint8_t attempts;
  bool unbind;
  int remote;
} bind_job_t;

static void bind_send(bind_job_t* job);

static void bind_retry_cb(void* param) {
  bind_send((bind_job_t*)param);
}

static void bind_cb(esp_zb_zdp_status_t status, void* ctx) {
  bind_job_t* job = ctx;
  const char* op  = job->unbind ? "unbind" : "bind";
  char dst[32];
  if (job->req.dst_addr_mode == ESP_ZB_ZDO_BIND_DST_ADDR_MODE_16_BIT_GROUP) {
    snprintf(dst, sizeof(dst), "g:0x%04x", job->req.dst_address_u.addr_short);
  } else {
    ieee_to_str(job->req.dst_address_u.addr_long, dst);
  }
  cli_printf("EVT %s status=0x%02x remote=%d short=0x%04x cluster=0x%04x dst=%s attempt=%u", op, status, job->remote, job->req.req_dst_addr, job->req.cluster_id, dst,
             job->attempts);

  /* Sleeping remotes miss requests until a button press wakes them: retry on timeout. */
  if (status == ESP_ZB_ZDP_STATUS_TIMEOUT && job->attempts < BIND_MAX_ATTEMPTS) {
    esp_zb_scheduler_user_alarm(bind_retry_cb, job, BIND_RETRY_MS);
    return;
  }
  free(job);
}

static void bind_send(bind_job_t* job) {
  job->attempts++;
  led_pulse_tx();
  if (job->unbind) {
    esp_zb_zdo_device_unbind_req(&job->req, bind_cb, job);
  } else {
    esp_zb_zdo_device_bind_req(&job->req, bind_cb, job);
  }
}

/* Returns clusters requested. */
static int bind_clusters_unlocked(bool unbind, int remote_idx, const device_t* remote, uint8_t dst_mode, const uint8_t dst_ieee[8], uint16_t dst_group, uint8_t dst_ep) {
  uint16_t clusters[3] = {CL_ONOFF, CL_LEVEL, CL_COLOR};
  int count            = 0;
  for (int i = 0; i < 3; i++) {
    if (clusters[i] == CL_LEVEL && remote->caps && !(remote->caps & CAP_LEVEL)) {
      continue;
    }
    if (clusters[i] == CL_COLOR && !(remote->caps & CAP_COLOR)) {
      continue;
    }
    bind_job_t* job = calloc(1, sizeof(*job));
    if (!job) {
      break;
    }
    job->unbind = unbind;
    job->remote = remote_idx;
    memcpy(job->req.src_address, remote->ieee_addr, 8);
    job->req.src_endp      = remote->endpoint ? remote->endpoint : 1;
    job->req.cluster_id    = clusters[i];
    job->req.dst_addr_mode = dst_mode;
    if (dst_mode == ESP_ZB_ZDO_BIND_DST_ADDR_MODE_16_BIT_GROUP) {
      job->req.dst_address_u.addr_short = dst_group;
    } else {
      memcpy(job->req.dst_address_u.addr_long, dst_ieee, 8);
      job->req.dst_endp = dst_ep;
    }
    job->req.req_dst_addr = remote->short_addr;
    bind_send(job);
    count++;
  }
  return count;
}

/* ------------------------------------------------------------------- relay */

static void relay_save(void) {
  nvs_handle_t h;
  char tgt[24];
  if (nvs_open(NVS_NS, NVS_READWRITE, &h) != ESP_OK) {
    return;
  }
  zb_target_str(&s_relay_target, tgt, sizeof(tgt));
  nvs_set_u8(h, "relay_on", s_relay_on);
  nvs_set_str(h, "relay_tgt", tgt);
  nvs_commit(h);
  nvs_close(h);
}

static void relay_load(void) {
  nvs_handle_t h;
  s_relay_on     = false;
  s_relay_target = (zb_target_t){.kind = TGT_ALL, .dev = -1};
  if (nvs_open(NVS_NS, NVS_READONLY, &h) != ESP_OK) {
    return;
  }
  uint8_t on = 0;
  char tgt[24];
  size_t len = sizeof(tgt);
  char err[48];
  if (nvs_get_u8(h, "relay_on", &on) == ESP_OK && nvs_get_str(h, "relay_tgt", tgt, &len) == ESP_OK && zb_parse_target(tgt, &s_relay_target, err, sizeof(err))) {
    s_relay_on = on;
  }
  nvs_close(h);
}

static uint16_t le16(const uint8_t* p) {
  return (uint16_t)(p[0] | (p[1] << 8));
}

static void relay_forward(uint16_t cluster, uint8_t cmd, const uint8_t* pl, uint32_t len) {
  zb_cmd_t c = {0};
  if (cluster == CL_ONOFF) {
    if (cmd == 0x00 || cmd == 0x40) {
      c.kind = ZB_CMD_OFF;
    } else if (cmd == 0x01 || cmd == 0x41 || cmd == 0x42) {
      c.kind = ZB_CMD_ON;
    } else if (cmd == 0x02) {
      c.kind = ZB_CMD_TOGGLE;
    } else {
      return;
    }
  } else if (cluster == CL_LEVEL) {
    c.with_onoff = cmd >= 0x04;
    switch (cmd & 0x03) {
      case 0x00: /* move to level */
        if (len < 3) {
          return;
        }
        c.kind       = ZB_CMD_LEVEL;
        c.a          = pl[0];
        c.transition = le16(pl + 1);
        break;
      case 0x01: /* move */
        if (len < 2) {
          return;
        }
        c.kind = ZB_CMD_LEVEL_MOVE;
        c.a    = pl[0];
        c.b    = pl[1];
        break;
      case 0x02: /* step */
        if (len < 4) {
          return;
        }
        c.kind       = ZB_CMD_LEVEL_STEP;
        c.a          = pl[0];
        c.b          = pl[1];
        c.transition = le16(pl + 2);
        break;
      default: /* stop */ c.kind = ZB_CMD_LEVEL_STOP; break;
    }
    if (cmd > 0x07) {
      return;
    }
  } else {
    return;
  }
  char err[48];
  int sent = send_unlocked(&s_relay_target, &c, err, sizeof(err));
  char tgt[24];
  zb_target_str(&s_relay_target, tgt, sizeof(tgt));
  if (sent > 0) {
    cli_printf("EVT relay cluster=0x%04x cmd=0x%02x to=%s frames=%d", cluster, cmd, tgt, sent);
  } else {
    cli_printf("EVT relay-failed cluster=0x%04x cmd=0x%02x to=%s reason=\"%s\"", cluster, cmd, tgt, err);
  }
}

/* Observes ZCL commands from remotes (bound to the coordinator or to a group it is in). */
static bool aps_indication_cb(esp_zb_apsde_data_ind_t ind) {
  ESP_LOGI(TAG, "aps src=0x%04x:%u dst=0x%04x:%u mode=%u prof=0x%04x cl=0x%04x len=%lu st=0x%02x", ind.src_short_addr, ind.src_endpoint, ind.dst_short_addr, ind.dst_endpoint,
           ind.dst_addr_mode, ind.profile_id, ind.cluster_id, (unsigned long)ind.asdu_length, ind.status);
  if (ind.status != 0 || ind.src_endpoint == 0 || ind.profile_id == 0 || ind.asdu_length < 3 || !ind.asdu) {
    return false;
  }
  if (ind.src_short_addr == esp_zb_get_short_address()) {
    return false; /* our own group traffic */
  }
  uint16_t cl = ind.cluster_id;
  if (cl != CL_SCENES && cl != CL_ONOFF && cl != CL_LEVEL && cl != CL_COLOR) {
    return false;
  }
  const uint8_t* a      = ind.asdu;
  uint8_t fc            = a[0];
  bool cluster_specific = (fc & 0x03) == 0x01;
  bool manuf            = fc & 0x04;
  bool to_client        = fc & 0x08;
  uint32_t hdr          = manuf ? 5 : 3;
  if (!cluster_specific || to_client || ind.asdu_length < hdr) {
    return false;
  }
  uint8_t cmd       = a[hdr - 1];
  const uint8_t* pl = a + hdr;
  uint32_t plen     = ind.asdu_length - hdr;

  char hex[2 * 16 + 1] = "-";
  for (uint32_t i = 0; i < plen && i < 16; i++) {
    sprintf(hex + 2 * i, "%02x", pl[i]);
  }
  char grp[16] = "";
  if (ind.dst_addr_mode == ESP_ZB_APS_ADDR_MODE_16_GROUP_ENDP_NOT_PRESENT) {
    snprintf(grp, sizeof(grp), " group=0x%04x", ind.dst_short_addr);
  }
  cli_printf("EVT remote id=%d short=0x%04x ep=%u cluster=0x%04x cmd=0x%02x%s%s payload=%s", device_store_find_short(ind.src_short_addr), ind.src_short_addr, ind.src_endpoint, cl,
             cmd, manuf ? " manuf=1" : "", grp, hex);

  if (s_relay_on && !manuf && (cl == CL_ONOFF || cl == CL_LEVEL)) {
    relay_forward(cl, cmd, pl, plen);
  }
  return false; /* let the stack process it as well */
}

/* ------------------------------------------------------ ZCL action callbacks */

static uint32_t attr_uint(const esp_zb_zcl_attribute_t* a) {
  const uint8_t* v = a->data.value;
  if (!v) {
    return 0;
  }
  switch (a->data.size) {
    case 1: return v[0];
    case 2: return le16(v);
    case 4: return v[0] | (v[1] << 8) | (v[2] << 16) | ((uint32_t)v[3] << 24);
    default: return v[0];
  }
}

static void attr_string(const esp_zb_zcl_attribute_t* a, char* out, size_t n) {
  const uint8_t* v = a->data.value;
  out[0]           = '\0';
  if (!v || a->data.type != ESP_ZB_ZCL_ATTR_TYPE_CHAR_STRING) {
    return;
  }
  size_t len = v[0] < n - 1 ? v[0] : n - 1;
  for (size_t i = 0; i < len; i++) {
    char ch = (char)v[1 + i];
    out[i]  = (ch == '"' || ch < 0x20 || ch > 0x7e) ? '_' : ch;
  }
  out[len] = '\0';
}

static void handle_read_resp(const esp_zb_zcl_cmd_read_attr_resp_message_t* m) {
  uint16_t src = m->info.src_address.u.short_addr;
  int idx      = device_store_find_short(src);
  uint16_t cl  = m->info.cluster;

  if (cl == CL_BASIC) {
    device_t d;
    if (idx < 0 || !device_store_get(idx, &d)) {
      return;
    }
    bool updated_info = false;
    for (esp_zb_zcl_read_attr_resp_variable_t* v = m->variables; v; v = v->next) {
      if (v->status != ESP_ZB_ZCL_STATUS_SUCCESS) {
        if (v->attribute.id == 0x4000) {
          cli_printf("EVT swver id=%d short=0x%04x status=0x%02x", idx, src, v->status);
        }
        continue;
      }
      if (v->attribute.id == 0x0004) {
        attr_string(&v->attribute, d.manufacturer, sizeof(d.manufacturer));
        updated_info = true;
      } else if (v->attribute.id == 0x0005) {
        attr_string(&v->attribute, d.model, sizeof(d.model));
        updated_info = true;
      } else if (v->attribute.id == 0x4000) {
        char sw[32];
        attr_string(&v->attribute, sw, sizeof(sw));
        cli_printf("EVT swver id=%d short=0x%04x sw=\"%s\"", idx, src, sw);
      }
    }
    if (updated_info) {
      device_store_set(idx, &d);
      emit_discovered(idx);
    }
    return;
  }

  for (esp_zb_zcl_read_attr_resp_variable_t* v = m->variables; v; v = v->next) {
    const char* name = cl == CL_ONOFF ? "onoff" : cl == CL_LEVEL ? "level" : cl == CL_COLOR ? "ct" : "value";
    if (v->status != ESP_ZB_ZCL_STATUS_SUCCESS) {
      cli_printf("EVT state id=%d short=0x%04x ep=%u cluster=0x%04x attr=0x%04x status=0x%02x", idx, src, m->info.src_endpoint, cl, v->attribute.id, v->status);
    } else {
      cli_printf("EVT state id=%d short=0x%04x ep=%u %s=%lu", idx, src, m->info.src_endpoint, name, (unsigned long)attr_uint(&v->attribute));
    }
  }
}

static void handle_group_resp(const esp_zb_zcl_groups_operate_group_resp_message_t* m) {
  uint16_t src = m->info.src_address.u.short_addr;
  int idx      = device_store_find_short(src);
  bool add     = m->info.command.id == 0x00; /* 0x00 add response, 0x03 remove response */
  uint8_t st   = m->info.status;
  /* 0x8a DUPLICATE_EXISTS on add / 0x8b NOT_FOUND on remove still mean the desired state. */
  bool ok = st == ESP_ZB_ZCL_STATUS_SUCCESS || (add && st == 0x8a) || (!add && st == 0x8b);
  device_t d;
  if (ok && idx >= 0 && device_store_get(idx, &d)) {
    if (add) {
      d.group_id = m->group_id;
    } else if (d.group_id == m->group_id) {
      d.group_id = 0;
    }
    device_store_set(idx, &d);
  }
  cli_printf("EVT group op=%s id=%d short=0x%04x gid=0x%04x status=0x%02x", add ? "add" : "del", idx, src, m->group_id, st);
}

static esp_err_t action_handler(esp_zb_core_action_callback_id_t id, const void* message) {
  switch (id) {
    case ESP_ZB_CORE_CMD_READ_ATTR_RESP_CB_ID: handle_read_resp(message); break;
    case ESP_ZB_CORE_CMD_OPERATE_GROUP_RESP_CB_ID: handle_group_resp(message); break;
    case ESP_ZB_CORE_CMD_DEFAULT_RESP_CB_ID: {
      const esp_zb_zcl_cmd_default_resp_message_t* m = message;
      cli_printf("EVT ack short=0x%04x ep=%u cluster=0x%04x cmd=0x%02x status=0x%02x", m->info.src_address.u.short_addr, m->info.src_endpoint, m->info.cluster, m->resp_to_cmd,
                 m->status_code);
      break;
    }
    case ESP_ZB_CORE_REPORT_ATTR_CB_ID: {
      const esp_zb_zcl_report_attr_message_t* m = message;
      cli_printf("EVT report id=%d short=0x%04x ep=%u cluster=0x%04x attr=0x%04x value=%lu", device_store_find_short(m->src_address.u.short_addr), m->src_address.u.short_addr,
                 m->src_endpoint, m->cluster, m->attribute.id, (unsigned long)attr_uint(&m->attribute));
      break;
    }
    default: ESP_LOGI(TAG, "action 0x%x", id); break;
  }
  return ESP_OK;
}

static void send_status_cb(esp_zb_zcl_command_send_status_message_t m) {
  if (m.status != ESP_OK) {
    cli_printf("EVT tx-failed tsn=%u dst=0x%04x ep=%u status=0x%x", m.tsn, m.dst_addr.u.short_addr, m.dst_endpoint, m.status);
  }
}

/* ------------------------------------------------------------------ signals */

static void bdb_start_cb(uint8_t mode) {
  esp_zb_bdb_start_top_level_commissioning(mode);
}

static void emit_network(const char* why) {
  cli_printf("EVT network %s pan=0x%04x ch=%u", why, esp_zb_get_pan_id(), esp_zb_get_current_channel());
}

/* The APS group table is not restored by the stack, so re-add the coordinator to every group
 * a known light is in; group-bound remote presses then keep arriving as EVT remote. */
static void restore_groups(void) {
  uint16_t done[MAX_DEVICES];
  int n_done = 0;
  for (int i = 0; i < MAX_DEVICES; i++) {
    device_t d;
    if (!device_store_get(i, &d) || d.group_id == 0) {
      continue;
    }
    bool seen = false;
    for (int j = 0; j < n_done; j++) {
      seen |= done[j] == d.group_id;
    }
    if (!seen) {
      esp_zb_aps_group_table_add_group(d.group_id, COORD_EP);
      done[n_done++] = d.group_id;
    }
  }
}

static void on_device_annce(const esp_zb_zdo_signal_device_annce_params_t* p) {
  char ieee[24];
  ieee_to_str(p->ieee_addr, ieee);
  int idx = device_store_upsert(p->ieee_addr, p->device_short_addr);
  cli_printf("EVT join id=%d short=0x%04x ieee=%s cap=0x%02x", idx, p->device_short_addr, ieee, p->capability);
  if (idx < 0) {
    cli_printf("EVT store-full short=0x%04x", p->device_short_addr);
    return;
  }
  device_t d;
  if (device_store_get(idx, &d) && (d.role == DEV_ROLE_UNKNOWN || d.model[0] == '\0')) {
    discover_unlocked(idx);
  }
}

void esp_zb_app_signal_handler(esp_zb_app_signal_t* signal_struct) {
  uint32_t* p_sg_p             = signal_struct->p_app_signal;
  esp_err_t err                = signal_struct->esp_err_status;
  esp_zb_app_signal_type_t sig = *p_sg_p;

  switch (sig) {
    case ESP_ZB_ZDO_SIGNAL_SKIP_STARTUP: esp_zb_bdb_start_top_level_commissioning(ESP_ZB_BDB_MODE_INITIALIZATION); break;
    case ESP_ZB_BDB_SIGNAL_DEVICE_FIRST_START:
    case ESP_ZB_BDB_SIGNAL_DEVICE_REBOOT:
      if (err != ESP_OK) {
        ESP_LOGE(TAG, "init failed: %s", esp_err_to_name(err));
        esp_zb_scheduler_alarm(bdb_start_cb, ESP_ZB_BDB_MODE_INITIALIZATION, 1000);
      } else if (esp_zb_bdb_is_factory_new()) {
        esp_zb_bdb_start_top_level_commissioning(ESP_ZB_BDB_MODE_NETWORK_FORMATION);
      } else {
        restore_groups();
        s_formed = true;
        emit_network("resumed");
      }
      break;
    case ESP_ZB_BDB_SIGNAL_FORMATION:
      if (err == ESP_OK) {
        s_formed = true;
        emit_network("formed");
      } else {
        ESP_LOGE(TAG, "formation failed: %s", esp_err_to_name(err));
        esp_zb_scheduler_alarm(bdb_start_cb, ESP_ZB_BDB_MODE_NETWORK_FORMATION, 1000);
      }
      break;
    case ESP_ZB_ZDO_SIGNAL_DEVICE_ANNCE: on_device_annce(esp_zb_app_signal_get_params(p_sg_p)); break;
    case ESP_ZB_ZDO_SIGNAL_LEAVE_INDICATION: {
      const esp_zb_zdo_signal_leave_indication_params_t* p = esp_zb_app_signal_get_params(p_sg_p);
      char ieee[24];
      ieee_to_str(p->device_addr, ieee);
      cli_printf("EVT leave id=%d short=0x%04x ieee=%s rejoin=%u", device_store_find_ieee(p->device_addr), p->short_addr, ieee, p->rejoin);
      break;
    }
    case ESP_ZB_NWK_SIGNAL_PERMIT_JOIN_STATUS: {
      uint8_t sec       = *(uint8_t*)esp_zb_app_signal_get_params(p_sg_p);
      s_permit_until_us = sec ? esp_timer_get_time() + (int64_t)sec * 1000000 : 0;
      cli_printf("EVT permit=%u", sec);
      break;
    }
    case ESP_ZB_ZDO_SIGNAL_DEVICE_AUTHORIZED: {
      const esp_zb_zdo_signal_device_authorized_params_t* p = esp_zb_app_signal_get_params(p_sg_p);
      char ieee[24];
      ieee_to_str(p->long_addr, ieee);
      ESP_LOGI(TAG, "device authorized short=0x%04x ieee=%s type=0x%02x status=0x%02x", p->short_addr, ieee, p->authorization_type, p->authorization_status);
      break;
    }
    case ESP_ZB_ZDO_SIGNAL_DEVICE_UPDATE: {
      const esp_zb_zdo_signal_device_update_params_t* p = esp_zb_app_signal_get_params(p_sg_p);
      char ieee[24];
      ieee_to_str(p->long_addr, ieee);
      ESP_LOGI(TAG, "device update short=0x%04x ieee=%s status=0x%02x tc_action=0x%02x parent=0x%04x", p->short_addr, ieee, p->status, p->tc_action, p->parent_short);
      break;
    }
    case ESP_ZB_NLME_STATUS_INDICATION: {
      const esp_zb_zdo_signal_nwk_status_indication_params_t* p = esp_zb_app_signal_get_params(p_sg_p);
      ESP_LOGI(TAG, "nlme status=0x%02x addr=0x%04x cmd=0x%02x", p->status, p->network_addr, p->unknown_command_id);
      break;
    }
    default: ESP_LOGI(TAG, "signal %s (0x%x) status %s", esp_zb_zdo_signal_to_string(sig), sig, esp_err_to_name(err)); break;
  }
}

/* ---------------------------------------------------------------- start up */

static esp_zb_cluster_list_t* build_clusters(void) {
  esp_zb_cluster_list_t* cl = esp_zb_zcl_cluster_list_create();
  const uint8_t S           = ESP_ZB_ZCL_CLUSTER_SERVER_ROLE;
  const uint8_t C           = ESP_ZB_ZCL_CLUSTER_CLIENT_ROLE;

  esp_zb_basic_cluster_cfg_t basic   = {.zcl_version = 3, .power_source = 0x01};
  esp_zb_attribute_list_t* basic_srv = esp_zb_basic_cluster_create(&basic);
  esp_zb_basic_cluster_add_attr(basic_srv, ESP_ZB_ZCL_ATTR_BASIC_MANUFACTURER_NAME_ID,
                                "\x0b"
                                "ESP32-H2 ZC");
  esp_zb_basic_cluster_add_attr(basic_srv, ESP_ZB_ZCL_ATTR_BASIC_MODEL_IDENTIFIER_ID,
                                "\x0c"
                                "ikea-tradfri");
  esp_zb_cluster_list_add_basic_cluster(cl, basic_srv, S);
  esp_zb_cluster_list_add_basic_cluster(cl, esp_zb_basic_cluster_create(&basic), C);

  esp_zb_identify_cluster_cfg_t identify = {0};
  esp_zb_cluster_list_add_identify_cluster(cl, esp_zb_identify_cluster_create(&identify), S);
  esp_zb_cluster_list_add_identify_cluster(cl, esp_zb_identify_cluster_create(&identify), C);

  esp_zb_groups_cluster_cfg_t groups = {0};
  esp_zb_cluster_list_add_groups_cluster(cl, esp_zb_groups_cluster_create(&groups), S);
  esp_zb_cluster_list_add_groups_cluster(cl, esp_zb_groups_cluster_create(&groups), C);

  esp_zb_scenes_cluster_cfg_t scenes = {0};
  esp_zb_cluster_list_add_scenes_cluster(cl, esp_zb_scenes_cluster_create(&scenes), C);

  esp_zb_on_off_cluster_cfg_t onoff = {0};
  esp_zb_cluster_list_add_on_off_cluster(cl, esp_zb_on_off_cluster_create(&onoff), S);
  esp_zb_cluster_list_add_on_off_cluster(cl, esp_zb_on_off_cluster_create(&onoff), C);

  esp_zb_level_cluster_cfg_t level = {.current_level = 0};
  esp_zb_cluster_list_add_level_cluster(cl, esp_zb_level_cluster_create(&level), S);
  esp_zb_cluster_list_add_level_cluster(cl, esp_zb_level_cluster_create(&level), C);

  esp_zb_color_cluster_cfg_t color = {
      .current_x           = 0x616b,
      .current_y           = 0x607d,
      .color_mode          = 0x01,
      .enhanced_color_mode = 0x01,
      .color_capabilities  = 0x0010,
  };
  esp_zb_cluster_list_add_color_control_cluster(cl, esp_zb_color_control_cluster_create(&color), S);
  esp_zb_cluster_list_add_color_control_cluster(cl, esp_zb_color_control_cluster_create(&color), C);
  return cl;
}

static void zb_task(void* arg) {
  esp_zb_cfg_t cfg = {
      .esp_zb_role         = ESP_ZB_DEVICE_TYPE_COORDINATOR,
      .install_code_policy = false,
      .nwk_cfg.zczr_cfg    = {.max_children = MAX_CHILDREN},
  };
  esp_zb_init(&cfg);
  /* Older IKEA Tradfri (ZLL/HA 1.2) devices skip ZB 3.0 TCLK exchange; without this
   * the Trust Center kicks them off after the join timeout (~15 s). */
  esp_zb_secur_link_key_exchange_required_set(false);
  esp_zb_secur_set_unsecure_tc_rejoin_enabled(true);
  esp_zb_set_primary_network_channel_set(ESP_ZB_TRANSCEIVER_ALL_CHANNELS_MASK);

  esp_zb_ep_list_t* eps           = esp_zb_ep_list_create();
  esp_zb_endpoint_config_t ep_cfg = {
      .endpoint           = COORD_EP,
      .app_profile_id     = ESP_ZB_AF_HA_PROFILE_ID,
      .app_device_id      = ESP_ZB_HA_COLOR_DIMMER_SWITCH_DEVICE_ID,
      .app_device_version = 0,
  };
  esp_zb_ep_list_add_ep(eps, build_clusters(), ep_cfg);
  esp_zb_device_register(eps);

  esp_zb_core_action_handler_register(action_handler);
  esp_zb_aps_data_indication_handler_register(aps_indication_cb);
  esp_zb_zcl_command_send_status_handler_register(send_status_cb);

  ESP_ERROR_CHECK(esp_zb_start(false));
  esp_zb_stack_main_loop();
  vTaskDelete(NULL);
}

void zb_tradfri_start(void) {
  esp_zb_platform_config_t config = {
      .radio_config = {.radio_mode = ZB_RADIO_MODE_NATIVE},
      .host_config  = {.host_connection_mode = ZB_HOST_CONNECTION_MODE_NONE},
  };
  ESP_ERROR_CHECK(esp_zb_platform_config(&config));
  relay_load();
  xTaskCreate(zb_task, "zigbee", 8192, NULL, 5, NULL);
}

/* ------------------------------------------------------------ CLI-facing API */

static bool parse_u16(const char* s, uint32_t max, uint16_t* out) {
  char* end;
  if (!s || !*s) {
    return false;
  }
  unsigned long v = strtoul(s, &end, 0);
  if (*end != '\0' || v > max) {
    return false;
  }
  *out = (uint16_t)v;
  return true;
}

bool zb_parse_target(const char* s, zb_target_t* t, char* err, size_t n) {
  memset(t, 0, sizeof(*t));
  t->dev = -1;
  t->ep  = 1;
  if (!s || strcmp(s, "all") == 0) {
    t->kind = TGT_ALL;
    return true;
  }
  if (strcmp(s, "self") == 0) {
    t->kind = TGT_SELF;
    t->addr = 0x0000;
    t->ep   = COORD_EP;
    return true;
  }
  if (strncmp(s, "g:", 2) == 0) {
    uint16_t gid;
    if (!parse_u16(s + 2, 0xFFF7, &gid) || gid == 0) {
      snprintf(err, n, "bad group '%s' (1..0xfff7)", s);
      return false;
    }
    t->kind = TGT_GROUP;
    t->addr = gid;
    return true;
  }
  uint16_t v;
  if (strncmp(s, "0x", 2) == 0 || strncmp(s, "0X", 2) == 0) {
    if (!parse_u16(s, 0xFFF7, &v)) {
      snprintf(err, n, "bad short address '%s'", s);
      return false;
    }
    int idx = device_store_find_short(v);
    device_t d;
    t->kind = TGT_DEVICE;
    t->addr = v;
    if (idx >= 0 && device_store_get(idx, &d)) {
      t->dev = idx;
      t->ep  = d.endpoint ? d.endpoint : 1;
    }
    return true;
  }
  device_t d;
  if (!parse_u16(s, MAX_DEVICES - 1, &v) || !device_store_get(v, &d)) {
    snprintf(err, n, "unknown device '%s'", s);
    return false;
  }
  t->kind = TGT_DEVICE;
  t->dev  = v;
  t->addr = d.short_addr;
  t->ep   = d.endpoint ? d.endpoint : 1;
  return true;
}

void zb_target_str(const zb_target_t* t, char* buf, size_t n) {
  switch (t->kind) {
    case TGT_ALL: snprintf(buf, n, "all"); break;
    case TGT_SELF: snprintf(buf, n, "self"); break;
    case TGT_GROUP: snprintf(buf, n, "g:0x%04x", t->addr); break;
    default:
      if (t->dev >= 0) {
        snprintf(buf, n, "%d", t->dev);
      } else {
        snprintf(buf, n, "0x%04x", t->addr);
      }
      break;
  }
}

bool zb_is_ready(void) {
  return s_formed;
}

void zb_status(char* buf, size_t n) {
  char ieee[24] = "-", ext[24] = "-", relay[48];
  uint16_t pan = 0, short_addr = 0xFFFF;
  uint8_t ch = 0;
  if (s_formed) {
    esp_zb_ieee_addr_t a;
    esp_zb_lock_acquire(portMAX_DELAY);
    pan        = esp_zb_get_pan_id();
    ch         = esp_zb_get_current_channel();
    short_addr = esp_zb_get_short_address();
    esp_zb_get_long_address(a);
    ieee_to_str(a, ieee);
    esp_zb_get_extended_pan_id(a);
    ieee_to_str(a, ext);
    esp_zb_lock_release();
  }
  if (s_relay_on) {
    char tgt[24];
    zb_target_str(&s_relay_target, tgt, sizeof(tgt));
    snprintf(relay, sizeof(relay), "on relay_to=%s", tgt);
  } else {
    snprintf(relay, sizeof(relay), "off");
  }
  snprintf(buf, n, "formed=%d pan=0x%04x ext_pan=%s ch=%u short=0x%04x ieee=%s permit=%d relay=%s devices=%d uptime=%lld", s_formed ? 1 : 0, pan, ext, ch, short_addr, ieee,
           permit_remaining(), relay, device_store_count(), (long long)(esp_timer_get_time() / 1000000));
}

bool zb_permit(uint8_t seconds, char* err, size_t n) {
  if (!lock(err, n)) {
    return false;
  }
  esp_err_t e = seconds ? esp_zb_bdb_open_network(seconds) : esp_zb_bdb_close_network();
  unlock();
  if (e != ESP_OK) {
    snprintf(err, n, "permit failed: %s", esp_err_to_name(e));
    return false;
  }
  s_permit_until_us = seconds ? esp_timer_get_time() + (int64_t)seconds * 1000000 : 0;
  return true;
}

void zb_button_permit(void) {
  char err[48];
  if (zb_permit(180, err, sizeof(err))) {
    cli_printf("EVT permit=180 source=button");
  }
}

int zb_send(const zb_target_t* t, const zb_cmd_t* cmd, char* err, size_t n) {
  if (t->kind == TGT_SELF) {
    snprintf(err, n, "cannot send to self");
    return -1;
  }
  if (!lock(err, n)) {
    return -1;
  }
  int sent = send_unlocked(t, cmd, err, n);
  unlock();
  return sent;
}

int zb_group(bool add, const zb_target_t* t, uint16_t gid, char* err, size_t n) {
  if (t->kind == TGT_GROUP || t->kind == TGT_SELF) {
    snprintf(err, n, "target must be a device or all");
    return -1;
  }
  if (t->kind == TGT_DEVICE && t->dev >= 0) {
    device_t d;
    if (!device_store_get(t->dev, &d)) {
      snprintf(err, n, "unknown device %d", t->dev);
      return -1;
    }
    if (d.role == DEV_ROLE_REMOTE) {
      snprintf(err, n, "device %d is a remote", t->dev);
      return -1;
    }
  }
  if (!lock(err, n)) {
    return -1;
  }
  int sent = 0;
  for (int i = 0; i < MAX_DEVICES; i++) {
    zb_target_t one;
    device_t d;
    if (t->kind == TGT_ALL) {
      if (!device_target(i, &one, &d) || d.role != DEV_ROLE_LIGHT) {
        continue;
      }
    } else {
      if (i > 0) {
        break;
      }
      one = *t;
    }
    esp_zb_zcl_groups_add_group_cmd_t req = {0};
    fill_basic(&req.zcl_basic_cmd, &req.address_mode, &one);
    req.group_id = gid;
    led_pulse_tx();
    if (add) {
      esp_zb_zcl_groups_add_group_cmd_req(&req);
    } else {
      esp_zb_zcl_groups_remove_group_cmd_req(&req);
    }
    sent++;
  }
  /* Keep the coordinator in the group so it can observe group traffic from remotes. */
  if (add && sent > 0) {
    esp_zb_aps_group_table_add_group(gid, COORD_EP);
  }
  unlock();
  if (sent == 0) {
    snprintf(err, n, "no lights paired");
    return -1;
  }
  return sent;
}

typedef struct {
  int dev;
  uint16_t short_addr;
  uint8_t start_index;
  uint8_t attempts;
} btable_job_t;

static void btable_send(btable_job_t* job);

static void btable_retry_cb(void* param) {
  btable_send((btable_job_t*)param);
}

static void btable_cb(const esp_zb_zdo_binding_table_info_t* info, void* ctx) {
  btable_job_t* job = ctx;
  if (!info) {
    cli_printf("EVT bindings-done id=%d short=0x%04x status=0xff total=0", job->dev, job->short_addr);
    free(job);
    return;
  }
  if (info->status == ESP_ZB_ZDP_STATUS_TIMEOUT && job->attempts < BIND_MAX_ATTEMPTS) {
    cli_printf("EVT bindings-retry id=%d short=0x%04x attempt=%u", job->dev, job->short_addr, job->attempts);
    esp_zb_scheduler_user_alarm(btable_retry_cb, job, BIND_RETRY_MS);
    return;
  }
  if (info->status != ESP_ZB_ZDP_STATUS_SUCCESS) {
    cli_printf("EVT bindings-done id=%d short=0x%04x status=0x%02x total=0", job->dev, job->short_addr, info->status);
    free(job);
    return;
  }
  uint8_t idx = info->index;
  for (const esp_zb_zdo_binding_table_record_t* r = info->record; r; r = r->next, idx++) {
    char dst[40];
    if (r->dst_addr_mode == ESP_ZB_ZDO_BIND_DST_ADDR_MODE_16_BIT_GROUP) {
      snprintf(dst, sizeof(dst), "g:0x%04x", r->dst_address.addr_short);
    } else {
      char ieee[24];
      ieee_to_str(r->dst_address.addr_long, ieee);
      snprintf(dst, sizeof(dst), "%s:%u", ieee, r->dst_endp);
    }
    cli_printf("EVT binding id=%d short=0x%04x index=%u total=%u src_ep=%u cluster=0x%04x mode=%u dst=%s", job->dev, job->short_addr, idx, info->total, r->src_endp, r->cluster_id,
               r->dst_addr_mode, dst);
  }
  uint8_t next = info->index + info->count;
  if (info->count > 0 && next < info->total) {
    job->start_index = next;
    job->attempts    = 0;
    btable_send(job);
    return;
  }
  cli_printf("EVT bindings-done id=%d short=0x%04x status=0x00 total=%u", job->dev, job->short_addr, info->total);
  free(job);
}

static void btable_send(btable_job_t* job) {
  job->attempts++;
  esp_zb_zdo_mgmt_bind_param_t req = {.start_index = job->start_index, .dst_addr = job->short_addr};
  led_pulse_tx();
  esp_zb_zdo_binding_table_req(&req, btable_cb, job);
}

bool zb_bindings(const zb_target_t* t, char* err, size_t n) {
  if (t->kind != TGT_DEVICE || t->dev < 0) {
    snprintf(err, n, "target must be a known device");
    return false;
  }
  btable_job_t* job = calloc(1, sizeof(*job));
  if (!job) {
    snprintf(err, n, "out of memory");
    return false;
  }
  job->dev        = t->dev;
  job->short_addr = t->addr;
  if (!lock(err, n)) {
    free(job);
    return false;
  }
  btable_send(job);
  unlock();
  return true;
}

bool zb_swver(const zb_target_t* t, char* err, size_t n) {
  if (t->kind != TGT_DEVICE || t->dev < 0) {
    snprintf(err, n, "target must be a known device");
    return false;
  }
  if (!lock(err, n)) {
    return false;
  }
  uint16_t attr[] = {0x4000};
  read_attrs(t, CL_BASIC, attr, 1);
  unlock();
  return true;
}

bool zb_discover(const zb_target_t* t, char* err, size_t n) {
  if (t->kind != TGT_DEVICE || t->dev < 0) {
    snprintf(err, n, "target must be a known device");
    return false;
  }
  if (!lock(err, n)) {
    return false;
  }
  discover_unlocked(t->dev);
  unlock();
  return true;
}

static bool get_remote(const zb_target_t* remote, device_t* r, char* err, size_t n) {
  if (remote->kind != TGT_DEVICE || remote->dev < 0 || !device_store_get(remote->dev, r)) {
    snprintf(err, n, "remote must be a known device");
    return false;
  }
  return true;
}

int zb_bind(bool unbind, const zb_target_t* remote, const zb_target_t* dst, char* err, size_t n) {
  device_t r, b;
  if (!get_remote(remote, &r, err, n)) {
    return -1;
  }
  uint8_t mode    = ESP_ZB_ZDO_BIND_DST_ADDR_MODE_64_BIT_EXTENDED;
  uint8_t ieee[8] = {0};
  uint16_t group  = 0;
  uint8_t ep      = 1;
  if (dst->kind == TGT_GROUP) {
    mode  = ESP_ZB_ZDO_BIND_DST_ADDR_MODE_16_BIT_GROUP;
    group = dst->addr;
  } else if (dst->kind == TGT_DEVICE && dst->dev >= 0 && device_store_get(dst->dev, &b)) {
    memcpy(ieee, b.ieee_addr, 8);
    ep = b.endpoint ? b.endpoint : 1;
  } else if (dst->kind != TGT_SELF) {
    snprintf(err, n, "destination must be a known device, g:<gid> or self");
    return -1;
  }
  if (!lock(err, n)) {
    return -1;
  }
  if (dst->kind == TGT_SELF) {
    esp_zb_get_long_address(ieee);
    ep = COORD_EP;
  }
  int count = bind_clusters_unlocked(unbind, remote->dev, &r, mode, ieee, group, ep);
  unlock();
  return count;
}

int zb_bind_group(const zb_target_t* remote, uint16_t gid, char* err, size_t n) {
  device_t r;
  if (!get_remote(remote, &r, err, n)) {
    return -1;
  }
  zb_target_t all = {.kind = TGT_ALL, .dev = -1};
  int lights      = zb_group(true, &all, gid, err, n);
  if (lights < 0) {
    return -1;
  }
  if (!lock(err, n)) {
    return -1;
  }
  bind_clusters_unlocked(false, remote->dev, &r, ESP_ZB_ZDO_BIND_DST_ADDR_MODE_16_BIT_GROUP, NULL, gid, 0);
  unlock();
  return lights;
}

bool zb_relay_set(bool on, const zb_target_t* t, char* err, size_t n) {
  if (on && (t->kind == TGT_SELF || (t->kind == TGT_DEVICE && t->dev < 0))) {
    snprintf(err, n, "relay target must be all, g:<gid> or a known device");
    return false;
  }
  bool locked = s_formed && esp_zb_lock_acquire(portMAX_DELAY);
  s_relay_on  = on;
  if (on) {
    s_relay_target = *t;
  }
  relay_save();
  if (locked) {
    esp_zb_lock_release();
  }
  return true;
}

bool zb_forget(const zb_target_t* t, char* err, size_t n) {
  if (t->kind != TGT_DEVICE || t->dev < 0 || !device_store_forget(t->dev)) {
    snprintf(err, n, "unknown device");
    return false;
  }
  return true;
}

void zb_factory_reset(void) {
  nvs_handle_t h;
  device_store_clear();
  if (nvs_open(NVS_NS, NVS_READWRITE, &h) == ESP_OK) {
    nvs_erase_all(h);
    nvs_commit(h);
    nvs_close(h);
  }
  esp_zb_lock_acquire(portMAX_DELAY);
  esp_zb_factory_reset(); /* erases zb_storage and reboots */
  esp_zb_lock_release();
}
