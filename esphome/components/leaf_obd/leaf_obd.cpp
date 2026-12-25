#include "leaf_obd.h"

#include "esphome/core/log.h"
#include "esphome/core/hal.h"
#include "esphome/core/helpers.h"

#include <algorithm>
#include <cinttypes>
#include <cmath>
#include <cstdarg>
#include <cstdio>
#include <cstring>

#include <esp_heap_caps.h>
#include <esp_timer.h>

#if __has_include(<driver/twai.h>)
#include <driver/twai.h>
#define LEAF_OBD_HAS_TWAI 1
#endif

#ifdef USE_LEAF_OBD_SD
#include <dirent.h>
#include <strings.h>
#include <sys/stat.h>
#include <unistd.h>
#include <driver/gpio.h>
#include <driver/sdspi_host.h>
#include <driver/spi_common.h>
#include <esp_vfs_fat.h>
#include <sdmmc_cmd.h>
#endif

#ifdef USE_LEAF_OBD_UPLOAD
#include <esp_crt_bundle.h>
#include <esp_http_client.h>
#include "esphome/components/wifi/wifi_component.h"
#if __has_include(<lwip/dns.h>)
#include <lwip/dns.h>
#include <lwip/sockets.h>
#define LEAF_OBD_HAS_LWIP 1
#endif
#endif

#ifdef USE_API_HOMEASSISTANT_SERVICES
#include "esphome/components/api/api_server.h"
#include "esphome/core/application.h"
#endif

namespace esphome {
namespace leaf_obd {

static const char *const TAG = "leaf_obd";

static constexpr uint32_t REPLY_TIMEOUT_MS = 250;  // per frame
static constexpr uint32_t START_DELAY_MS = 5000;   // give the car 5 s after power-on
static constexpr uint32_t WATCH_EVERY_MS = 1000;   // pack current while the car is on
static constexpr uint32_t CAPTURE_GAP_MS = 60000;  // at most one load capture per minute
static constexpr float MOVING_AMPS = 30.0f;  // discharge above this = motor running (heating alone stays below)
static constexpr uint32_t MOVING_HOLD_MS = 60000;
// driving style (pack power, positive = into the pack)
static constexpr float HARD_ACCEL_KW = 60.0f;   // discharge above this counts as a hard acceleration
static constexpr float ACCEL_REARM_KW = 30.0f;  // ... once it dropped below this again
static constexpr float HARD_REGEN_KW = 25.0f;   // regeneration above this counts as a strong braking
static constexpr float REGEN_REARM_KW = 10.0f;
static constexpr uint32_t STYLE_MAX_STEP_MS = 2000;  // longer gaps (cycles in between) count as 2 s
static constexpr uint32_t V12_MAX_AGE_MS = 120000;  // Victron values older than this are not sent
static constexpr size_t RECORD_SOFT_MAX = 3800;  // a cycle record is closed and continued in a new one from here
static constexpr size_t REPLY_MAX = 1883;        // longest single reply kept (its hex text must fit into a record)
static constexpr size_t SDQ_LINE = 4200;         // longest record line on the TF card (records < 4 kB)
// sending to Home Assistant
static constexpr uint32_t SEND_EVERY_MS = 50, SEND_REFUSED_MS = 500;
static constexpr uint32_t ACK_TIMEOUT_MS = 5000;  // times the number of tries: 5, 10, 15 ... s
static constexpr uint8_t ACK_TRIES = 8;           // then the record counts as sent (Home Assistant without record_ack)
static constexpr uint8_t FAULT_BITS = 0xAF;       // status bits of a fault code that mean "failed" (as in Home Assistant)
// hotspot upload
static constexpr uint8_t UP_IDLE = 0, UP_QUEUED = 1, UP_OK = 2, UP_FAILED = 3;
static constexpr uint32_t UP_TIMEOUT_MS = 10000;
static constexpr uint32_t UP_IDLE_CLOSE_MS = 70000;  // no record for this long: close the TLS connection (~40 kB RAM)
static constexpr uint32_t UP_BACKOFF_MIN_MS = 5000, UP_BACKOFF_MAX_MS = 30000;
// An iPhone drops other makers' devices after 90 s without network traffic and then hides its hotspot
static constexpr uint32_t LINK_CHECK_MS = 1000, LINK_ALIVE_MS = 20000;
static constexpr uint32_t TEST_JOIN_MS = 300000;  // hotspot test: an iPhone shows its hotspot only now and then
static constexpr uint32_t TEST_SETTLE_MS = 1500;  // between switching Wi-Fi off and on
static constexpr uint8_t TEST_TRIES = 3;
static constexpr uint32_t LOST_TX_MS = 30;         // waiting that long without CAN errors = interrupt lost
static constexpr uint32_t STUCK_TX_MS = 100;       // a frame nobody acknowledges for this long = fault
static constexpr uint32_t MIN_SLEEP_MS = 60000;    // quiet bus: wait at least this long before trying again
static constexpr uint8_t QUIET_CYCLES = 3;         // cycles without any answer before sending stops
// The OBD plug of the ZE1 sits behind a gateway: without a request there is no traffic to hear. A paused
// logger therefore asks the battery unit once in a while; it only has power while the car is on (pin 8).
static constexpr uint32_t PROBE_MIN_MS = 5000, PROBE_MAX_MS = 300000;  // 5, 10, 20 ... 300 s
static constexpr uint8_t PROBE_LIMIT = 10;     // unanswered probes in a row, then only listening
static constexpr float PROBE_MIN_V12 = 13.0f;  // 12 V battery not being charged: the car is off, stay silent
static constexpr uint32_t CHECK_GAP_MS = 50;   // no bus check for this long (busy loop): measure again
static constexpr uint8_t TEC_LIMIT = 96;           // CAN error warning limit
static constexpr uint8_t FAIL_BOOTS_LIMIT = 3;     // boots without any answer before the lock stays on

// Same requests as the vLinker path of the integration (read-only services 21/22/19/18 only).
// every: 1 = each cycle, 5 = every 5th cycle, 60 = every 60th cycle, 0 = full read-out only
// flags: F_DRIVE = every cycle while driving, F_CHARGE = also in the short cycles while DC fast charging
static const Request REQUESTS[] = {
    // car state first
    {0x797, 0x79A, "221304", 1, F_CHARGE},  // power switch
    {0x797, 0x79A, "22114E", 1, F_CHARGE},  // charge mode
    {0x797, 0x79A, "221234", 1, 0},         // plug state
    {0x79B, 0x7BB, "2101", 1, F_CHARGE},    // battery: SOC, Ah, Hx, V, A, 12 V, isolation
    {0x79B, 0x7BB, "2103", 1, F_CHARGE},    // min/max cell voltage
    {0x797, 0x79A, "221183", 1, 0},         // 12 V current
    {0x743, 0x763, "220E01", 1, 0},         // odometer
    {0x797, 0x79A, "221236", 1, 0},         // OBC power
    {0x797, 0x79A, "221156", 1, 0},         // gear
    {0x797, 0x79A, "22121A", 1, 0},         // speed
    {0x797, 0x79A, "221146", 1, 0},         // motor power
    {0x797, 0x79A, "221255", 1, 0},         // motor rpm
    {0x797, 0x79A, "221152", 1, 0},         // aux power
    {0x797, 0x79A, "221151", 1, 0},         // climate power
    {0x797, 0x79A, "221248", 1, 0},         // HV current (VCM)
    {0x797, 0x79A, "221254", 1, 0},         // motor torque
    {0x740, 0x760, "221115", 1, 0},         // accelerator pedal (READY only)
    {0x740, 0x760, "221208", 1, 0},         // steering angle
    {0x740, 0x760, "221209", 1, 0},         // brake pressure
    {0x743, 0x763, "220E2E", 1, 0},         // range on the dash
    // heavy
    {0x79B, 0x7BB, "2102", 5, 0},           // 96 cells
    {0x79B, 0x7BB, "2104", 5, F_CHARGE},    // temperatures
    {0x79B, 0x7BB, "2106", 5, 0},           // balancing shunts
    {0x797, 0x79A, "22115D", 5, 0},         // ambient
    {0x797, 0x79A, "221261", 5, 0},
    {0x797, 0x79A, "221262", 5, 0},
    {0x797, 0x79A, "221103", 5, 0},
    {0x797, 0x79A, "221106", 5, 0},
    {0x797, 0x79A, "22110F", 5, 0},
    {0x797, 0x79A, "221318", 5, 0},
    {0x797, 0x79A, "22131A", 5, 0},
    {0x743, 0x763, "220E25", 5, F_DRIVE},   // tyre pressures (sensors only send while driving)
    {0x743, 0x763, "220E26", 5, F_DRIVE},
    {0x743, 0x763, "220E27", 5, F_DRIVE},
    {0x743, 0x763, "220E28", 5, F_DRIVE},
    {0x743, 0x763, "220E2D", 5, 0},         // SOC on the dash
    {0x744, 0x764, "2110", 5, 0},           // climate: cabin, evaporator, compressor
    {0x784, 0x78C, "221121", 5, 0},         // motor temperature
    {0x784, 0x78C, "221225", 5, 0},         // inverter torque
    {0x797, 0x79A, "221128", 5, 0},         // requested torque
    {0x740, 0x760, "221102", 5, 0},         // wheel speeds
    {0x740, 0x760, "221103", 5, 0},
    {0x740, 0x760, "221104", 5, 0},
    {0x740, 0x760, "221105", 5, 0},
    {0x745, 0x765, "2109", 5, 0},           // stalk switches (lights, wipers)
    // rare
    {0x79B, 0x7BB, "2161", 60, 0},          // SOH
    {0x797, 0x79A, "221203", 60, 0},        // QC count
    {0x797, 0x79A, "221205", 60, 0},        // AC count
    {0x797, 0x79A, "2181", 60, 0},          // VIN
    {0x79B, 0x7BB, "2162", 60, 0},          // lifetime counters and histograms
    {0x79B, 0x7BB, "210C", 60, 0},          // LBC counter
    {0x79B, 0x7BB, "2183", 60, 0},          // battery part number
    {0x79B, 0x7BB, "2184", 60, 0},          // battery serial number
};

// Load watch and load capture (pack current once a second; cells when the pack is under load)
static const Request REQ_PACK{0x79B, 0x7BB, "2101", 0, 0};
static const Request REQ_CELLS{0x79B, 0x7BB, "2102", 0, 0};

// Passive listening: every CAN id outside the diagnostic range that reaches the OBD socket is
// counted (with its latest payload) and reported every BROADCAST_EVERY cycles. Nothing is sent.
static constexpr uint8_t BROADCAST_EVERY = 10;

// Diagnostic address pairs (Dala's leaf_can_bus_messages). Fault memory is only read, never cleared.
static const uint16_t ECUS[][2] = {
    {0x797, 0x79A}, {0x79B, 0x7BB}, {0x784, 0x78C}, {0x792, 0x793}, {0x745, 0x765}, {0x743, 0x763},
    {0x744, 0x764}, {0x740, 0x760}, {0x70E, 0x70F}, {0x742, 0x762}, {0x752, 0x772}, {0x74D, 0x76D},
    {0x746, 0x783}, {0x747, 0x767}, {0x73F, 0x761}, {0x79D, 0x7BD},
};
static const char *const SCAN_REQUESTS[] = {"1902FF", "1802FF00", "22F187", "22F18C", "22F195"};
static std::vector<Request> scan_list;

static std::string fmt(const char *f, ...) __attribute__((format(printf, 1, 2)));
static std::string fmt(const char *f, ...) {
  char buf[128];
  va_list args;
  va_start(args, f);
  int n = vsnprintf(buf, sizeof(buf), f, args);
  va_end(args);
  return std::string(buf, n < 0 ? 0 : (n < (int) sizeof(buf) ? n : sizeof(buf) - 1));
}

static const char *const HEX_DIGITS = "0123456789ABCDEF";

static void hex_append(std::string &out, const uint8_t *d, size_t n) {
  for (size_t i = 0; i < n; i++) {
    out.push_back(HEX_DIGITS[d[i] >> 4]);
    out.push_back(HEX_DIGITS[d[i] & 0x0F]);
  }
}

static size_t hex_to_bytes(const char *hex, uint8_t *out, size_t max) {
  size_t n = 0;
  while (hex[0] && hex[1] && n < max) {
    auto nib = [](char c) -> uint8_t { return c <= '9' ? c - '0' : (c & ~0x20) - 'A' + 10; };
    out[n++] = (nib(hex[0]) << 4) | nib(hex[1]);
    hex += 2;
  }
  return n;
}

static int32_t s32(const std::vector<uint8_t> &b, size_t i) {
  return (int32_t) (((uint32_t) b[i] << 24) | ((uint32_t) b[i + 1] << 16) | ((uint32_t) b[i + 2] << 8) | b[i + 3]);
}

// 21 01 reply incl. SID: pack current (A, positive = into the pack) and pack voltage (V)
static bool pack_iv(const std::vector<uint8_t> &b, float &amps, float &volts) {
  if (b.size() < 41 || b[0] != 0x61 || b[1] != 0x01)
    return false;
  float second = s32(b, 8) / 1024.0f;  // data bytes 6-9, the accurate one
  amps = std::fabs(second) < 700 ? second : s32(b, 2) / 1024.0f;
  volts = ((b[20] << 8) | b[21]) / 100.0f;
  return volts > 100 && volts < 500;
}

// positive reply 62 xx yy to the request 22 xx yy?
static bool is_reply_to(const std::vector<uint8_t> &b, const Request &req) {
  uint8_t q[3];
  if (hex_to_bytes(req.hex, q, sizeof(q)) != 3 || q[0] != 0x22 || b.size() < 4)
    return false;
  return b[0] == 0x62 && b[1] == q[1] && b[2] == q[2];
}

// Fault memory reply 59 02 <mask> [code(3) status]...: keep only entries that mean a fault. Some units list
// every code they know as "not tested yet" (the navi about 700 = 2.8 kB); Home Assistant ignores those anyway.
static void trim_fault_list(std::vector<uint8_t> &b) {
  if (b.size() < 3 || b[0] != 0x59 || b[1] != 0x02)
    return;
  size_t w = 3;
  for (size_t r = 3; r + 4 <= b.size(); r += 4) {
    if ((b[r + 3] & FAULT_BITS) == 0 || w + 4 > REPLY_MAX)
      continue;
    memmove(&b[w], &b[r], 4);
    w += 4;
  }
  b.resize(w);
}

// ------------------------------------------------------------------ setup
void LeafObd::setup() {
  if (scan_list.empty()) {
    for (auto &e : ECUS)
      for (auto *r : SCAN_REQUESTS)
        scan_list.push_back({e[0], e[1], r, 0, 0});
  }
  this->pref_ = global_preferences->make_preference<uint8_t>(fnv1_hash("leaf_obd_txlock"));
  uint8_t fails = 0;
  if (this->pref_.load(&fails))
    this->fail_boots_ = fails;
  this->proven_pref_ = global_preferences->make_preference<bool>(fnv1_hash("leaf_obd_proven"));
  this->proven_pref_.load(&this->proven_);
  if (this->fail_boots_ >= FAIL_BOOTS_LIMIT) {
    this->tx_blocked_ = true;
    ESP_LOGW(TAG, "Transmit lock is on (%u starts without any answer) - only listening", (unsigned) this->fail_boots_);
  }
  {
    // number of this start: together with a counter it makes the "s" of every record unique
    auto boots = global_preferences->make_preference<uint16_t>(fnv1_hash("leaf_obd_boot"));
    uint16_t n = 0;
    boots.load(&n);
    n++;
    boots.save(&n);
    global_preferences->sync();
    this->record_no_ = (uint32_t) (n & 0x7FFF) << 16;
  }
  this->record_.reserve(SECTOR);
  this->last_capture_ = millis() - CAPTURE_GAP_MS;
  this->bus_->add_frame_callback([this](const canbus::CanFrame &frame) { this->on_frame_(frame); });
  this->storage_init_();
#ifdef USE_LEAF_OBD_SD
  if (this->sd_enabled_) {
    this->nvs_ok_ = nvs_open("leaf_obd", NVS_READWRITE, &this->nvs_) == ESP_OK;
    this->sdq_in_ = xQueueCreate(16, sizeof(std::string *));
    this->sdq_back_ = xQueueCreate(16, sizeof(std::string *));
    this->sd_setup_();
  }
#endif
}

void LeafObd::dump_config() {
  ESP_LOGCONFIG(TAG, "Leaf OBD logger (read-only)");
  ESP_LOGCONFIG(TAG, "  Interval: %u ms, DC fast charging: %u ms, load capture from %.0f A", (unsigned) this->interval_,
                (unsigned) this->fast_interval_, this->load_threshold_);
  ESP_LOGCONFIG(TAG, "  Transmit lock: %s (%u failed starts)", this->tx_blocked_ ? "ON" : "off",
                (unsigned) this->fail_boots_);
  if (this->part_ != nullptr) {
    ESP_LOGCONFIG(TAG, "  Log partition '%s': %u kB, %u records pending", this->partition_name_.c_str(),
                  (unsigned) (this->part_->size / 1024), (unsigned) this->pending_);
  } else {
    ESP_LOGE(TAG, "  Log partition '%s' not found - records are not buffered!", this->partition_name_.c_str());
  }
#ifdef USE_LEAF_OBD_SD
  ESP_LOGCONFIG(TAG, "  TF card: %s (records and raw CAN log), %u records waiting there",
                this->sd_enabled_ ? (this->sdq_ready_ ? "ready" : "not ready") : "off",
                (unsigned) this->sdq_pending_.load());
#endif
#ifdef USE_LEAF_OBD_UPLOAD
  // the URL holds the webhook id (a secret): never logged
  ESP_LOGCONFIG(TAG, "  Upload over hotspot: %s", this->upload_url_.empty() ? "no" : "HTTPS webhook");
#endif
}

// ------------------------------------------------------------------- loop
void LeafObd::loop() {
  const uint32_t now = millis();
  this->check_bus_(now);
  this->upload_poll_();
#ifdef USE_LEAF_OBD_UPLOAD
  this->hotspot_test_step_(now);
  this->hotspot_link_step_(now);
#endif
  this->send_records_(now);
#ifdef USE_LEAF_OBD_SD
  if (this->sd_enabled_) {
    if (this->sd_state_ == 2 && this->sd_buf_[0] != nullptr)
      this->sd_free_buffers_();
    this->sd_handover_(now);
    if (!this->sdq_hold_.empty() && (this->sdq_ready_ || this->sd_state_ == 2)) {
      std::vector<std::string> held;
      held.swap(this->sdq_hold_);
      for (auto &r : held)
        this->storage_append_(r);  // card ready: onto the card, card failed: into the flash ring
    }
    std::string *back = nullptr;
    while (this->sdq_back_ != nullptr && xQueueReceive(this->sdq_back_, &back, 0) == pdTRUE) {
      this->flash_append_(*back);  // the card failed while these were queued
      delete back;
    }
  }
#endif
  const bool busy = this->active_ != nullptr || this->cycle_running_ || this->extra_pos_ < this->extra_.size();
  this->high_freq_.set(busy || this->sd_state_ == 1);  // raw log: exact times for every frame

  if (this->active_ != nullptr) {
    if (this->rx_done_ || this->rx_failed_) {
      this->finish_request_(this->rx_done_);
    } else if (now - this->sent_at_ > REPLY_TIMEOUT_MS) {
      this->finish_request_(false);  // no answer
    }
    return;
  }
  if (this->sleeping_ && this->heard_ && now - this->sleep_since_ >= MIN_SLEEP_MS) {
    this->sleeping_ = false;
    this->quiet_cycles_ = 0;
    this->last_full_ = now - this->interval_;  // next cycle right away
    ESP_LOGI(TAG, "CAN traffic again - polling resumes");
  }
  if (this->tx_blocked_ || this->sleeping_) {
    if (this->cycle_running_) {
      this->queue_pos_ = this->queue_.size();
      this->next_request_();  // store what the cycle got so far
    }
    this->extra_.clear();
    this->extra_pos_ = 0;
    this->cap_record_.clear();
    if (!this->tx_blocked_ && this->probe_due_(now)) {
      this->probe_at_ = now;
      this->probes_++;
      this->send_request_(REQ_PACK, Target::PROBE);
    }
    return;
  }
  if (this->extra_pos_ < this->extra_.size()) {
    this->send_request_(*this->extra_[this->extra_pos_++], Target::CAPTURE);
    return;
  }
  if (this->cycle_running_) {
    this->next_request_();
    return;
  }
  if (now < START_DELAY_MS)
    return;
  if (this->cycle_ == 0 || now - this->last_full_ >= this->interval_) {
    this->start_cycle_(now, false);
  } else if (this->dc_ && now - this->last_cycle_start_ >= this->fast_interval_) {
    this->start_cycle_(now, true);
  } else if (this->power_on_ && !this->dc_ && now - this->last_watch_ >= WATCH_EVERY_MS) {
    this->last_watch_ = now;
    this->send_request_(REQ_PACK, Target::WATCH);
  }
}

static std::string json_num(float x, int decimals) {
  if (!std::isfinite(x))
    return "null";
  char buf[24];
  snprintf(buf, sizeof(buf), "%.*f", decimals, x);
  return buf;
}

uint32_t LeafObd::clock_time_() {
  if (this->clock_ == nullptr)
    return 0;
  auto t = this->clock_->now();
  return t.is_valid() ? t.timestamp : 0;
}

std::string LeafObd::record_head_(const char *kind) {
  const uint32_t ts = this->clock_time_();
  this->record_no_++;
  return fmt("{\"s\":%u,\"t\":%u,\"c\":%u,\"k\":\"%s\",\"r\":{", (unsigned) this->record_no_, (unsigned) ts,
             (unsigned) this->cycle_, kind);
}

void LeafObd::start_cycle_(uint32_t now, bool fast) {
  this->last_cycle_start_ = now;
  this->cycle_++;
  this->fast_cycle_ = fast;
  this->scan_cycle_ = false;
  this->queue_.clear();
  this->queue_pos_ = 0;
  this->silent_.clear();
  this->cycle_replies_ = 0;
  if (fast) {
    for (auto &r : REQUESTS) {
      if (r.flags & F_CHARGE)
        this->queue_.push_back(&r);
    }
  } else {
    this->last_full_ = now;
    this->full_cycles_++;
    this->scan_cycle_ = this->scan_requested_;
    this->scan_requested_ = false;
    this->got_power_ = false;
    this->gear_ = 0;
    this->speed_ = 0;
    const uint32_t c = this->full_cycles_ - 1;
    for (auto &r : REQUESTS) {
      bool due = r.every == 1 || (r.every > 1 && c % r.every == 0) || ((r.flags & F_DRIVE) && this->driving_);
      if (due)
        this->queue_.push_back(&r);
    }
    if (this->scan_cycle_) {
      for (auto &r : scan_list)
        this->queue_.push_back(&r);
    }
  }
  this->record_.assign(this->record_head_(this->scan_cycle_ ? "scan" : (fast ? "schnell" : "zyklus")));
  this->record_has_values_ = false;
  this->cycle_running_ = true;
}

void LeafObd::close_cycle_record_() {
  this->record_ += "}";
  if (this->st_any_) {
    // driving style: Wh out / Wh regen / hard accelerations / strong brakings (since boot), peaks (since last record)
    this->record_ += fmt(",\"f\":[%.0f,%.0f,%u,%u,%.1f,%.1f]", this->st_wh_out_, this->st_wh_regen_,
                         (unsigned) this->st_acc_, (unsigned) this->st_brake_, this->st_kw_max_, this->st_regen_max_);
    this->st_kw_max_ = 0;
    this->st_regen_max_ = 0;
  }
  if (this->v12_at_ != 0 && millis() - this->v12_at_ < V12_MAX_AGE_MS) {
    // 12 V battery from the Victron SmartShunt: voltage, current (+ = charging), state of charge
    this->record_ += ",\"v\":[" + json_num(this->v12_v_, 2) + "," + json_num(this->v12_a_, 2) + "," +
                     json_num(this->v12_soc_, 1) + "]";
  }
  if (!this->fast_cycle_ && (this->full_cycles_ - 1) % BROADCAST_EVERY == 0 && !this->seen_.empty()) {
    std::string b = ",\"b\":{";
    bool first = true;
    for (auto &s : this->seen_) {
      if (s.count == 0)
        continue;
      b += fmt("%s\"%03X\":[%u,\"", first ? "" : ",", s.id, (unsigned) s.count);
      hex_append(b, s.data, s.len);
      b += "\"]";
      s.count = 0;
      first = false;
    }
    b += "}";
    if (!first && this->record_.size() + b.size() < 3900) {
      this->record_ += b;
      this->record_has_values_ = true;
    }
  }
  this->record_ += "}";
  if (this->record_has_values_) {
    if (!this->storage_append_(this->record_))
      ESP_LOGW(TAG, "Record could not be stored");
  }
  this->record_.clear();
}

void LeafObd::next_request_() {
  if (this->queue_pos_ < this->queue_.size()) {
    const Request *req = this->queue_[this->queue_pos_++];
    for (uint16_t tx : this->silent_) {
      if (tx == req->tx)
        return;  // unit did not answer earlier in this cycle (e.g. ABS with the car not in READY)
    }
    this->send_request_(*req, Target::CYCLE);
    return;
  }
  // cycle finished
  this->cycle_running_ = false;
  this->close_cycle_record_();
  if (this->fast_cycle_)
    return;
  if (!this->got_power_)
    this->power_on_ = false;
  this->driving_ = this->power_on_ && (this->gear_ == 2 || this->gear_ == 4 || this->gear_ == 5 || this->gear_ == 7 ||
                                       std::fabs(this->speed_) > 1.0f);
  if (this->cycle_replies_ > 0) {
    this->quiet_cycles_ = 0;
    if (!this->sleeping_)
      this->probe_wait_ = PROBE_MIN_MS;  // a whole cycle went well
    return;
  }
  ESP_LOGD(TAG, "Cycle %u: no answers (car off?)", (unsigned) this->cycle_);
  this->power_on_ = this->dc_ = this->driving_ = false;
  if (++this->quiet_cycles_ >= QUIET_CYCLES && !this->sleeping_ && !this->tx_blocked_) {
    // never keep talking into a bus that does not answer: it could keep units awake
    this->pause_(millis(), FAULT_SILENT);
    ESP_LOGI(TAG, "No answers in %u cycles - sending pauses", (unsigned) QUIET_CYCLES);
  }
}

// --------------------------------------------------------- transmit lock
// With CAN-High and CAN-Low swapped (or a bus nobody acknowledges) the controller would repeat its
// frame endlessly. The watchdog aborts that within ~100 ms. Before the first answer of a start this
// sets the transmit lock for the rest of the start; after FAIL_BOOTS_LIMIT such starts in a row it
// stays on until "Sendesperre aufheben" is pressed. Listening (and the TF card log) goes on.
// Once this board got an answer the wiring is proven: a fault then only pauses the polling (pause_).
void LeafObd::check_bus_(uint32_t now) {
  if (this->tx_blocked_ || now - this->last_bus_check_ < 10)
    return;
  if (now - this->last_bus_check_ > CHECK_GAP_MS)
    this->stuck_since_ = 0;  // the loop was busy elsewhere: a waiting frame now is not the one from before
  this->last_bus_check_ = now;
  bool bus_off = false, stuck = false;
  uint8_t tec = 0;
#ifdef LEAF_OBD_HAS_TWAI
  twai_status_info_t s;
  if (twai_get_status_info(&s) != ESP_OK)
    return;
  bus_off = s.state == TWAI_STATE_BUS_OFF || s.state == TWAI_STATE_RECOVERING;
  tec = s.tx_error_counter;
  stuck = s.msgs_to_tx > 0;
#else
  const canbus::CanStatus s = this->bus_->get_status();
  bus_off = s.bus_off;
  tec = s.tx_error_counter;
#endif
  if (stuck) {
    if (this->stuck_since_ == 0)
      this->stuck_since_ = now | 1;
  } else {
    this->stuck_since_ = 0;
  }
  const bool rising = tec > this->last_tec_ && tec >= TEC_LIMIT;
  this->last_tec_ = tec;
  const bool hung = this->stuck_since_ != 0 && now - this->stuck_since_ >= STUCK_TX_MS;
  if (!bus_off && tec < TEC_LIMIT && this->stuck_since_ != 0 && now - this->stuck_since_ >= LOST_TX_MS) {
    // Without an acknowledge the counter reaches 128 within a few ms. It did not, so the frame went out and
    // only the driver missed it: known ESP32 fault, the transmit interrupt gets lost now and then. The driver
    // repairs that with the next interrupt, which never comes when nobody else talks on this bus.
    this->abort_tx_();
    this->stuck_since_ = 0;
    this->lost_tx_++;
    ESP_LOGD(TAG, "Lost transmit interrupt cleared (%u so far)", (unsigned) this->lost_tx_);
    return;
  }
  if (!bus_off && !hung && !rising)
    return;
  const Fault fault = bus_off ? FAULT_BUS_OFF : (hung ? FAULT_NO_ACK : FAULT_ERRORS);
  const char *why = bus_off ? "bus-off" : (hung ? "nobody acknowledges" : "error counter");
  this->abort_tx_();
  this->stuck_since_ = 0;
  if (!this->any_reply_ && !this->proven_) {
    this->fault_ = fault;
    this->faults_++;
    this->trip_tx_block_(why);
  } else if (!this->sleeping_) {
    this->pause_(now, fault);
    ESP_LOGW(TAG, "CAN fault (%s, error counter %u) - sending pauses", why, (unsigned) tec);
  }
}

void LeafObd::pause_(uint32_t now, Fault fault) {
  this->sleeping_ = true;
  this->heard_ = false;
  this->sleep_since_ = now;
  this->probe_at_ = now;
  this->fault_ = fault;
  this->faults_++;
}

bool LeafObd::probe_due_(uint32_t now) const {
  if (this->probes_ >= PROBE_LIMIT || now - this->probe_at_ < this->probe_wait_)
    return false;
  return this->v12_at_ == 0 || now - this->v12_at_ >= V12_MAX_AGE_MS || this->v12_v_ >= PROBE_MIN_V12;
}

void LeafObd::on_probe_(bool answered) {
  this->probe_wait_ = std::min(this->probe_wait_ * 2, PROBE_MAX_MS);
  if (!answered)
    return;
  this->probes_ = 0;
  this->sleeping_ = false;
  this->quiet_cycles_ = 0;
  this->last_full_ = millis() - this->interval_;  // next cycle right away
  ESP_LOGI(TAG, "Battery unit answers again - polling resumes");
}

void LeafObd::abort_tx_() {
#ifdef LEAF_OBD_HAS_TWAI
  // stop + start drops the frame the controller keeps repeating and empties the queue
  if (twai_stop() == ESP_OK) {
    twai_start();
  } else {
    twai_clear_transmit_queue();
  }
#endif
}

void LeafObd::trip_tx_block_(const char *why) {
  this->tx_blocked_ = true;
  if (this->fail_boots_ < 255)
    this->fail_boots_++;
  this->pref_.save(&this->fail_boots_);
  global_preferences->sync();
  ESP_LOGE(TAG, "Transmit lock: %s before any answer (start %u of %u) - check CAN-High/Low wiring", why,
           (unsigned) this->fail_boots_, (unsigned) FAIL_BOOTS_LIMIT);
}

void LeafObd::clear_tx_block() {
  this->fail_boots_ = 0;
  this->pref_.save(&this->fail_boots_);
  global_preferences->sync();
  this->tx_blocked_ = false;
  this->sleeping_ = false;
  this->quiet_cycles_ = 0;
  this->stuck_since_ = 0;
  this->last_tec_ = 0;
  this->probes_ = 0;
  this->probe_wait_ = PROBE_MIN_MS;
  this->last_full_ = millis() - this->interval_;
  ESP_LOGI(TAG, "Transmit lock cleared");
}

// ---------------------------------------------------------------- ISO-TP
void LeafObd::send_request_(const Request &req, Target target) {
  uint8_t data[8] = {0};
  uint8_t payload[7];
  size_t n = hex_to_bytes(req.hex, payload, sizeof(payload));
  data[0] = n;
  memcpy(data + 1, payload, n);
  this->active_ = &req;
  this->target_ = target;
  this->rx_buf_.clear();
  this->rx_expected_ = 0;
  this->rx_seq_ = 0;
  this->rx_done_ = false;
  this->rx_failed_ = false;
  this->sent_at_ = millis();
  this->send_frame_(req.tx, data, sizeof(data));
}

void LeafObd::send_frame_(uint16_t id, const uint8_t *data, uint8_t len) {
  if (this->tx_blocked_)
    return;
  this->bus_->send_data(id, false, false, data, len);
#ifdef USE_LEAF_OBD_SD
  this->sd_log_(id, false, data, len);
#endif
}

void LeafObd::note_broadcast_(const canbus::CanFrame &frame) {
  for (auto &s : this->seen_) {
    if (s.id == frame.can_id) {
      s.count++;
      s.len = std::min<size_t>(frame.payload_length(), sizeof(s.data));
      memcpy(s.data, frame.data, s.len);
      return;
    }
  }
  if (this->seen_.size() >= MAX_SEEN)
    return;
  Seen s{};
  s.id = frame.can_id;
  s.count = 1;
  s.len = std::min<size_t>(frame.payload_length(), sizeof(s.data));
  memcpy(s.data, frame.data, s.len);
  this->seen_.push_back(s);
}

void LeafObd::on_frame_(const canbus::CanFrame &frame) {
#ifdef USE_LEAF_OBD_SD
  this->sd_log_(frame.can_id, frame.use_extended_id, frame.data, frame.payload_length());
#endif
  if (this->sleeping_ && this->active_ == nullptr)
    this->heard_ = true;
  if (!frame.use_extended_id && (frame.can_id < 0x700 || frame.can_id > 0x7FF))
    this->note_broadcast_(frame);
  const Request *req = this->active_;
  if (req == nullptr || frame.can_id != req->rx || this->rx_done_ || this->rx_failed_)
    return;
  size_t len = frame.payload_length();
  if (len < 2)
    return;
  const uint8_t *d = frame.data;
  uint8_t pci = d[0] >> 4;
  this->sent_at_ = millis();  // any frame of the reply restarts the timeout
  if (pci == 0) {  // single frame
    uint8_t n = d[0] & 0x0F;
    if (n == 0 || n > len - 1)
      return;
    if (n >= 3 && d[1] == 0x7F && d[3] == 0x78)
      return;  // response pending - keep waiting
    this->rx_buf_.assign(d + 1, d + 1 + n);
    this->rx_done_ = true;
  } else if (pci == 1) {  // first frame
    this->rx_expected_ = ((d[0] & 0x0F) << 8) | d[1];
    this->rx_buf_.assign(d + 2, d + len);
    this->rx_seq_ = 1;
    uint8_t fc[8] = {0x30, 0x00, 0x00, 0, 0, 0, 0, 0};  // continue, no block limit, no gap
    this->send_frame_(req->tx, fc, sizeof(fc));
  } else if (pci == 2) {  // consecutive frame
    if (this->rx_expected_ == 0)
      return;
    if ((d[0] & 0x0F) != this->rx_seq_) {
      this->rx_failed_ = true;
      return;
    }
    this->rx_seq_ = (this->rx_seq_ + 1) & 0x0F;
    this->rx_buf_.insert(this->rx_buf_.end(), d + 1, d + len);
    if (this->rx_buf_.size() >= this->rx_expected_) {
      this->rx_buf_.resize(this->rx_expected_);
      this->rx_done_ = true;
    }
  }
}

void LeafObd::finish_request_(bool ok) {
  const Request *req = this->active_;
  const Target target = this->target_;
  this->active_ = nullptr;
  const bool got = ok && req != nullptr && !this->rx_buf_.empty();
  if (got && !this->any_reply_) {
    this->any_reply_ = true;  // wiring proven: CAN-High/Low are right
    if (!this->proven_) {
      this->proven_ = true;
      this->proven_pref_.save(&this->proven_);
      global_preferences->sync();
    }
    if (this->fail_boots_ != 0) {
      this->fail_boots_ = 0;
      this->pref_.save(&this->fail_boots_);
      global_preferences->sync();
    }
  }
  if (target == Target::PROBE) {
    this->on_probe_(got);
    this->rx_buf_.clear();
    return;
  }
  if (target == Target::WATCH) {
    if (got) {
      this->on_watch_reply_(millis());
    } else {
      this->power_on_ = false;  // LBC silent: wait for the next cycle
    }
    return;
  }
  if (target == Target::CAPTURE) {
    if (!got || this->rx_buf_[0] == 0x7F) {
      this->extra_.clear();
      this->extra_pos_ = 0;
      this->cap_record_.clear();
      return;
    }
    // first 21 01 (trigger) is already in the record, then 21 02 and a second 21 01
    this->cap_record_ += fmt(",\"%03X:%s%s\":\"", req->tx, req->hex, req == &REQ_PACK ? "b" : "");
    hex_append(this->cap_record_, this->rx_buf_.data(), this->rx_buf_.size());
    this->cap_record_ += "\"";
    if (this->extra_pos_ >= this->extra_.size())
      this->finish_capture_();
    return;
  }
  if (!ok && req != nullptr && this->rx_buf_.empty() && this->rx_expected_ == 0)
    this->silent_.push_back(req->tx);
  if (!got)
    return;
  this->cycle_replies_++;
  this->note_state_(*req);
  trim_fault_list(this->rx_buf_);
  if (this->rx_buf_.size() > REPLY_MAX) {
    ESP_LOGW(TAG, "%03X:%s: reply of %u bytes is too long, skipped", req->tx, req->hex, (unsigned) this->rx_buf_.size());
    return;
  }
  // keep each record inside one flash sector: close it and continue in a new one
  if (this->record_.size() + this->rx_buf_.size() * 2 + 24 > RECORD_SOFT_MAX && this->record_has_values_) {
    this->record_ += "}}";
    this->storage_append_(this->record_);
    this->record_.assign(this->record_head_(this->scan_cycle_ ? "scan" : (this->fast_cycle_ ? "schnell" : "zyklus")));
    this->record_has_values_ = false;
  }
  // key "79B:2101", value = whole reply incl. SID (61 01 ... / 7F ...)
  if (this->record_has_values_)
    this->record_ += ",";
  this->record_ += fmt("\"%03X:%s\":\"", req->tx, req->hex);
  hex_append(this->record_, this->rx_buf_.data(), this->rx_buf_.size());
  this->record_ += "\"";
  this->record_has_values_ = true;
}

// car state from the replies of a cycle: decides tyre polling, DC fast cycles and the load watch
void LeafObd::note_state_(const Request &req) {
  const auto &b = this->rx_buf_;
  if (req.tx == 0x79B && strcmp(req.hex, "2101") == 0) {
    float amps, volts;  // the pack reply of a cycle also counts for the driving style
    if (this->power_on_ && !this->dc_ && pack_iv(b, amps, volts))
      this->note_power_(amps, volts, millis());
    return;
  }
  if (req.tx != 0x797 || !is_reply_to(b, req))
    return;
  if (strcmp(req.hex, "221304") == 0) {
    this->power_on_ = b[3] & 0x80;
    this->got_power_ = true;
  } else if (strcmp(req.hex, "22114E") == 0) {
    const bool dc = b[3] == 3;
    if (dc != this->dc_)
      ESP_LOGI(TAG, "DC fast charging %s", dc ? "started" : "ended");
    this->dc_ = dc;
  } else if (strcmp(req.hex, "221156") == 0) {
    this->gear_ = b[3];
  } else if (strcmp(req.hex, "22121A") == 0 && b.size() >= 5) {
    this->speed_ = (int16_t) ((b[3] << 8) | b[4]) * 0.1f;
  }
}

// --------------------------------------------------------- load capture
// Between cycles the pack current is read once a second while the car is on. On a strong
// discharge (default 120 A) the 96 cell voltages are read right away, framed by two current
// readings, and stored as a record of kind "last". Home Assistant compares them with the cells
// at rest: spread under load, weakest cell, resistance per cell.
bool LeafObd::moving() const {
  return this->driving_ || (this->last_draw_ != 0 && millis() - this->last_draw_ < MOVING_HOLD_MS);
}

void LeafObd::note_power_(float amps, float volts, uint32_t now) {
  const float kw = amps * volts / 1000.0f;
  if (this->st_last_ms_ != 0) {
    const float h = std::min<uint32_t>(now - this->st_last_ms_, STYLE_MAX_STEP_MS) / 3600000.0f;
    if (kw < 0) {
      this->st_wh_out_ += -kw * 1000.0f * h;
    } else {
      this->st_wh_regen_ += kw * 1000.0f * h;
    }
  }
  this->st_last_ms_ = now;
  this->st_any_ = true;
  this->st_kw_max_ = std::max(this->st_kw_max_, -kw);
  this->st_regen_max_ = std::max(this->st_regen_max_, kw);
  if (this->st_acc_armed_ && -kw >= HARD_ACCEL_KW) {
    this->st_acc_++;
    this->st_acc_armed_ = false;
  } else if (!this->st_acc_armed_ && -kw < ACCEL_REARM_KW) {
    this->st_acc_armed_ = true;
  }
  if (this->st_brake_armed_ && kw >= HARD_REGEN_KW) {
    this->st_brake_++;
    this->st_brake_armed_ = false;
  } else if (!this->st_brake_armed_ && kw < REGEN_REARM_KW) {
    this->st_brake_armed_ = true;
  }
}

void LeafObd::on_watch_reply_(uint32_t now) {
  float amps, volts;
  if (!pack_iv(this->rx_buf_, amps, volts))
    return;
  this->note_power_(amps, volts, now);
  if (-amps >= MOVING_AMPS)
    this->last_draw_ = now;  // only the motor draws this much: the car is moving
  if (-amps < this->load_threshold_ || now - this->last_capture_ < CAPTURE_GAP_MS || this->part_ == nullptr)
    return;
  this->last_capture_ = now;
  this->cap_record_ = this->record_head_("last");
  this->cap_record_ += "\"79B:2101\":\"";
  hex_append(this->cap_record_, this->rx_buf_.data(), this->rx_buf_.size());
  this->cap_record_ += "\"";
  this->extra_ = {&REQ_CELLS, &REQ_PACK};
  this->extra_pos_ = 0;
  ESP_LOGD(TAG, "Load %.0f A at %.1f V - reading the cells", -amps, volts);
}

void LeafObd::finish_capture_() {
  this->cap_record_ += "}}";
  if (this->storage_append_(this->cap_record_)) {
    this->captures_++;
  } else {
    ESP_LOGW(TAG, "Load capture could not be stored");
  }
  this->cap_record_.clear();
  this->extra_.clear();
  this->extra_pos_ = 0;
}

// ---------------------------------------------------------------- storage
// Record: [A5][flags: FF new, 7F published][len u16 LE][seq u32 LE][payload][pad to 4]
// Records never cross a 4 kB sector; entering a sector erases it (drops the oldest records).

void LeafObd::storage_init_() {
  this->part_ = esp_partition_find_first(ESP_PARTITION_TYPE_DATA, ESP_PARTITION_SUBTYPE_ANY,
                                         this->partition_name_.c_str());
  if (this->part_ == nullptr)
    return;
  const uint32_t sectors = this->part_->size / SECTOR;
  bool found = false;
  uint32_t max_seq = 0, max_end = 0, min_pending_seq = UINT32_MAX, min_pending_off = 0;
  uint8_t hdr[8];
  for (uint32_t s = 0; s < sectors; s++) {
    uint32_t off = s * SECTOR;
    while (off + 8 <= (s + 1) * SECTOR) {
      if (esp_partition_read(this->part_, off, hdr, 8) != ESP_OK || hdr[0] != MAGIC)
        break;
      uint16_t len = hdr[2] | (hdr[3] << 8);
      uint32_t seq = hdr[4] | (hdr[5] << 8) | (hdr[6] << 16) | ((uint32_t) hdr[7] << 24);
      uint32_t end = off + ((8 + len + 3) & ~3u);
      if (end > (s + 1) * SECTOR)
        break;
      if (!found || seq >= max_seq) {
        max_seq = seq;
        max_end = end;
        found = true;
      }
      if (hdr[1] == 0xFF) {
        this->pending_++;
        if (seq < min_pending_seq) {
          min_pending_seq = seq;
          min_pending_off = off;
        }
      }
      off = end;
    }
  }
  this->head_ = found ? max_end % this->part_->size : 0;
  this->seq_ = found ? max_seq + 1 : 0;
  this->scan_pos_ = this->pending_ ? min_pending_off : this->head_;
  ESP_LOGI(TAG, "Log: next seq %u, %u records pending", (unsigned) this->seq_, (unsigned) this->pending_);
}

bool LeafObd::storage_append_(const std::string &payload) {
  if (payload.size() > SECTOR - 8)
    return false;
#ifdef USE_LEAF_OBD_SD
  if (this->sd_enabled_) {
    // card still being mounted: keep the first records in RAM so the order stays right
    if (this->sd_state_ == 0 && !this->sdq_ready_ && this->sdq_hold_.size() < 16) {
      this->sdq_hold_.push_back(payload);
      return true;
    }
    if (this->sdq_push_(payload))
      return true;
  }
#endif
  return this->flash_append_(payload);
}

bool LeafObd::flash_append_(const std::string &payload) {
  if (this->part_ == nullptr || payload.size() > SECTOR - 8)
    return false;
  uint32_t total = (8 + payload.size() + 3) & ~3u;
  uint32_t s = this->sector_of_(this->head_);
  if (this->head_ % SECTOR != 0 && this->head_ + total > (s + 1) * SECTOR) {
    this->head_ = ((s + 1) * SECTOR) % this->part_->size;  // next sector
  }
  if (this->head_ % SECTOR == 0) {
    // drop the oldest records in this sector
    uint32_t sec = this->sector_of_(this->head_);
    uint8_t hdr[8];
    uint32_t off = sec * SECTOR;
    while (off + 8 <= (sec + 1) * SECTOR && esp_partition_read(this->part_, off, hdr, 8) == ESP_OK &&
           hdr[0] == MAGIC) {
      uint16_t len = hdr[2] | (hdr[3] << 8);
      if (hdr[1] == 0xFF && this->pending_ > 0)
        this->pending_--;
      off += (8 + len + 3) & ~3u;
    }
    if (this->sector_of_(this->scan_pos_) == sec)
      this->scan_pos_ = ((sec + 1) * SECTOR) % this->part_->size;
    if (this->has_current_ && !this->current_on_card_() && this->sector_of_(this->current_off_) == sec)
      this->has_current_ = false;  // the record on its way to Home Assistant is dropped here: nothing to mark later
    esp_partition_erase_range(this->part_, sec * SECTOR, SECTOR);
  }
  // header first: after a power cut in the middle the chain of records stays readable
  uint8_t hdr[8] = {MAGIC, 0xFF, (uint8_t) (payload.size() & 0xFF), (uint8_t) (payload.size() >> 8)};
  for (int i = 0; i < 4; i++)
    hdr[4 + i] = (this->seq_ >> (8 * i)) & 0xFF;
  if (esp_partition_write(this->part_, this->head_, hdr, sizeof(hdr)) != ESP_OK ||
      esp_partition_write(this->part_, this->head_ + sizeof(hdr), payload.data(), payload.size()) != ESP_OK)
    return false;
  if (this->pending_ == 0)
    this->scan_pos_ = this->head_;
  this->head_ = (this->head_ + total) % this->part_->size;
  this->seq_++;
  this->pending_++;
  return true;
}

bool LeafObd::load_next_() {
#ifdef USE_LEAF_OBD_UPLOAD
  if (this->up_state_.load() != UP_IDLE)
    return false;  // a hotspot upload of the current record is still running
#endif
  // The flash ring only fills while there is no usable card, mostly on earlier drives: first.
  if (this->flash_load_())
    return true;
#ifdef USE_LEAF_OBD_SD
  if (this->sdq_load_())
    return true;
#endif
  return false;
}

bool LeafObd::flash_load_() {
  if (this->part_ == nullptr)
    return false;
  uint8_t hdr[8];
  // pending_ > 0 means there is one ahead, also when the ring is full and scan_pos_ == head_
  for (int guard = 0; guard < 64 && this->pending_ > 0; guard++) {
    uint32_t off = this->scan_pos_;
    uint32_t sec_end = (this->sector_of_(off) + 1) * SECTOR;
    if (this->scanned_ > this->part_->size) {
      this->pending_ = 0;  // once around without finding any: the count was wrong
      this->scan_pos_ = this->head_;
      break;
    }
    if (off + 8 > sec_end || esp_partition_read(this->part_, off, hdr, 8) != ESP_OK || hdr[0] != MAGIC) {
      this->scan_pos_ = sec_end % this->part_->size;  // rest of sector empty
      this->scanned_ += sec_end - off;
      continue;
    }
    uint16_t len = hdr[2] | (hdr[3] << 8);
    uint32_t next = off + ((8 + len + 3) & ~3u);
    if (hdr[1] == 0xFF) {
      this->current_.assign(len, '\0');
      esp_partition_read(this->part_, off + 8, this->current_.data(), len);
      this->current_off_ = off;
      this->current_next_ = next >= this->part_->size ? 0 : next;
      this->has_current_ = true;
      this->scanned_ = 0;
#ifdef USE_LEAF_OBD_SD
      this->cur_from_sd_ = false;
#endif
      return true;
    }
    this->scan_pos_ = next >= this->part_->size ? 0 : next;
    this->scanned_ += next - off;
  }
  return false;
}

void LeafObd::mark_sent_() {
  if (!this->has_current_)
    return;
#ifdef USE_LEAF_OBD_SD
  if (this->cur_from_sd_) {
    this->sdq_mark_sent_();
    return;
  }
#endif
  uint8_t flag = 0x7F;
  esp_partition_write(this->part_, this->current_off_ + 1, &flag, 1);
  if (this->pending_ > 0)
    this->pending_--;
  this->scan_pos_ = this->current_next_;
  this->has_current_ = false;
}

// ---------------------------------------------------------------- sending
// A record leaves the store only after Home Assistant confirmed it: over the API with the action
// "record_ack" (the integration calls it), over the hotspot with HTTP 2xx. ESPHome alone would drop
// events silently while the TCP buffer is full or Home Assistant has not subscribed yet.
void LeafObd::send_records_(uint32_t now) {
  if ((int32_t) (now - this->next_send_) < 0)
    return;
  this->next_send_ = now + SEND_EVERY_MS;
#ifdef USE_API_HOMEASSISTANT_SERVICES
  if (api::global_api_server != nullptr && api::global_api_server->is_connected(true)) {
    if (this->api_waiting_) {
      if (now - this->api_sent_at_ < ACK_TIMEOUT_MS * this->api_tries_)
        return;
      this->api_waiting_ = false;
      if (this->api_tries_ >= ACK_TRIES) {
        ESP_LOGW(TAG, "Home Assistant does not confirm records - is the integration leaf_vlinker 0.7 running?");
        this->api_tries_ = 0;
        this->mark_sent_();
      }
    }
    if (!this->has_current_ && !this->load_next_())
      return;
    if (this->api_send_()) {
      this->api_waiting_ = true;
      this->api_sent_at_ = now;
      this->api_tries_++;
    } else {
      this->next_send_ = now + SEND_REFUSED_MS;  // TCP buffer full or Home Assistant not ready yet
    }
    return;
  }
  if (this->api_waiting_) {  // connection gone before the confirmation: the record stays in the store
    this->api_waiting_ = false;
    this->api_tries_ = 0;
    this->has_current_ = false;
  }
#endif
#ifdef USE_LEAF_OBD_UPLOAD
  if (this->pending_records() != 0 && wifi::global_wifi_component->is_connected() && !this->in_home_wifi())
    this->upload_step_();
#endif
}

bool LeafObd::in_home_wifi() const {
#ifdef USE_LEAF_OBD_UPLOAD
  if (this->home_ssid_.empty() || !wifi::global_wifi_component->is_connected())
    return false;
  char ssid[wifi::SSID_BUFFER_SIZE];
  return this->home_ssid_ == wifi::global_wifi_component->wifi_ssid_to(ssid);
#else
  return false;
#endif
}

bool LeafObd::api_send_() {
#ifdef USE_API_HOMEASSISTANT_SERVICES
#ifdef USE_LEAF_OBD_UPLOAD
  if (this->up_state_.load() != UP_IDLE)
    return false;  // the hotspot upload of this record is still running
#endif
  // name of the action in Home Assistant: esphome.<device>_record_ack
  static const std::string ACK = [] {
    std::string n(App.get_name().c_str(), App.get_name().size());
    std::replace(n.begin(), n.end(), '-', '_');
    return n + "_record_ack";
  }();
  api::HomeassistantActionRequest ev;
  ev.service = ProgmemStringRef(StringRef("esphome.leaf_obd_record"));
  ev.is_event = true;
  ev.data.init(2);
  auto &payload = ev.data.emplace_back();
  payload.key = ProgmemStringRef(StringRef("payload"));
  payload.value = ProgmemStringRef(StringRef(this->current_));
  auto &ack = ev.data.emplace_back();
  ack.key = ProgmemStringRef(StringRef("ack"));
  ack.value = ProgmemStringRef(StringRef(ACK));
  return api::global_api_server->send_homeassistant_action(ev);
#else
  return false;
#endif
}

void LeafObd::ack(int32_t seq) {
  if (!this->api_waiting_)
    return;
  if (seq != 0) {
    // every record starts with {"s":<number>
    const uint32_t cur = this->current_.size() > 5 ? strtoul(this->current_.c_str() + 5, nullptr, 10) : 0;
    if (cur != (uint32_t) seq)
      return;  // late confirmation of an earlier try
  }
  this->api_waiting_ = false;
  this->api_tries_ = 0;
  this->next_send_ = millis();  // next one right away
  this->mark_sent_();
}

// ----------------------------------------------------------------- memory
uint32_t LeafObd::free_heap() { return heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT); }
uint32_t LeafObd::largest_block() { return heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT); }
uint32_t LeafObd::lowest_heap() { return heap_caps_get_minimum_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT); }

// ---------------------------------------------------------- hotspot upload
// On the road the ESP joins the iPhone hotspot. Home Assistant cannot reach it there (the native
// API only works from HA to the device), so the records go out as HTTPS POSTs to a webhook of
// Home Assistant (via Nabu Casa). A background task does the network part, so the CAN polling in
// the main loop never waits for a TLS handshake. A record only counts as sent after HTTP 2xx.
#ifdef USE_LEAF_OBD_UPLOAD
static void json_escape_append(std::string &out, const char *s) {
  for (; *s; s++) {
    if (*s == '"' || *s == '\\') {
      out += '\\';
      out += *s;
    } else if ((uint8_t) *s >= 0x20) {
      out += *s;
    }
  }
}

void LeafObd::upload_step_() {
  if (this->upload_url_.empty() || this->up_state_.load() != UP_IDLE || this->test_step_ != T_IDLE)
    return;
  const uint32_t now = millis();
  if (this->up_backoff_ != 0 && (int32_t) (now - this->up_retry_at_) < 0)
    return;
  if (!this->upload_task_ready_()) {
    this->up_backoff_ = UP_BACKOFF_MAX_MS;
    this->up_retry_at_ = now + this->up_backoff_;
    return;
  }
  if (!this->load_next_())
    return;
  // {"w":"<Wi-Fi name>","d":<record>}: the Wi-Fi name tells Home Assistant whose hotspot it is
  std::string body;
  body.reserve(this->current_.size() + 64);
  body += "{\"w\":\"";
  char ssid[wifi::SSID_BUFFER_SIZE];
  json_escape_append(body, wifi::global_wifi_component->wifi_ssid_to(ssid));
  body += "\",\"d\":";
  body += this->current_;
  body += "}";
  std::string().swap(this->current_);  // read again from the store if the upload fails
  this->queue_upload_(std::move(body));
}

bool LeafObd::upload_task_ready_() {
  if (this->up_task_ != nullptr)
    return true;
  // core 0, next to the Wi-Fi stack; the ESPHome main loop runs on core 1
  if (xTaskCreatePinnedToCore(LeafObd::upload_task_, "leaf_upload", 8192, this, 2, &this->up_task_, 0) == pdPASS)
    return true;
  this->up_task_ = nullptr;
  ESP_LOGE(TAG, "Upload task could not be started");
  return false;
}

void LeafObd::queue_upload_(std::string &&body) {
  this->up_body_ = std::move(body);
  this->up_state_.store(UP_QUEUED);
  xTaskNotifyGive(this->up_task_);
}

void LeafObd::upload_poll_() {
  if (this->test_step_ == T_ANSWER)
    return;  // that answer belongs to the hotspot test
  const uint8_t st = this->up_state_.load();
  if (st == UP_OK) {
    this->mark_sent_();
    this->up_ok_++;
    this->up_fail_row_ = 0;
    this->up_backoff_ = 0;
    std::string().swap(this->up_body_);
    this->up_state_.store(UP_IDLE);
  } else if (st == UP_FAILED) {
    this->up_fail_++;
    this->up_fail_row_++;
    this->has_current_ = false;  // stays pending, the next attempt starts with it again
    this->up_backoff_ = this->up_backoff_ == 0 ? UP_BACKOFF_MIN_MS : std::min(this->up_backoff_ * 2, UP_BACKOFF_MAX_MS);
    this->up_retry_at_ = millis() + this->up_backoff_;
    ESP_LOGW(TAG, "Upload failed (HTTP %d), next try in %u s", this->up_status_.load(),
             (unsigned) (this->up_backoff_ / 1000));
    std::string().swap(this->up_body_);
    this->up_state_.store(UP_IDLE);
  }
}

// ------------------------------------------------------------ hotspot link
// Keeps the hotspot open while uploads fail (no mobile network) and remembers when it was lost.
void LeafObd::hotspot_link_step_(uint32_t now) {
  if (this->upload_url_.empty() || this->test_step_ != T_IDLE || now - this->link_check_at_ < LINK_CHECK_MS)
    return;
  this->link_check_at_ = now;
  const bool hotspot = wifi::global_wifi_component->is_connected() && !this->in_home_wifi();
  if (hotspot != this->link_up_) {
    this->link_up_ = hotspot;
    if (hotspot) {
      if (this->link_joins_++ != 0)
        this->link_gap_s_ += (now - this->link_lost_at_) / 1000;
      this->up_backoff_ = 0;  // new connection: send right away
      this->link_alive_at_ = now;
    } else {
      this->link_lost_at_ = now;
      this->link_lost_time_ = this->clock_time_();
      this->link_lost_status_ = this->up_fail_row_ != 0 ? this->up_status_.load() : 0;
      ESP_LOGW(TAG, "Hotspot lost after %u failed uploads in a row", (unsigned) this->up_fail_row_);
    }
  }
  if (hotspot && now - this->link_alive_at_ >= LINK_ALIVE_MS) {
    this->link_alive_at_ = now;
    this->link_alive_();
  }
}

// One DNS question (27 bytes) to the name server of the hotspot; the answer is not needed.
void LeafObd::link_alive_() {
  this->link_alives_++;
#ifdef LEAF_OBD_HAS_LWIP
  static const uint8_t QUERY[] = {0x4C, 0x46, 0x01, 0x00, 0, 1, 0, 0, 0, 0, 0,   0, 5,
                                  'a',  'p',  'p',  'l',  'e', 3, 'c', 'o', 'm', 0, 0, 1, 0, 1};
  const ip_addr_t *dns = dns_getserver(0);
  if (dns == nullptr || ip_addr_isany(dns))
    return;
  const int fd = lwip_socket(AF_INET, SOCK_DGRAM, 0);
  if (fd < 0)
    return;
  sockaddr_in to{};
  to.sin_family = AF_INET;
  to.sin_port = lwip_htons(53);
  to.sin_addr.s_addr = ip_2_ip4(dns)->addr;
  lwip_sendto(fd, QUERY, sizeof(QUERY), MSG_DONTWAIT, (const sockaddr *) &to, sizeof(to));
  lwip_close(fd);
#endif
}

// ------------------------------------------------------------ hotspot test
// The home Wi-Fi always wins, so at home the way over the hotspot would never be tried.
void LeafObd::start_hotspot_test() {
  if (this->test_step_ != T_IDLE || this->upload_url_.empty() || this->home_ssid_.empty() || this->networks_.empty())
    return;
  this->test_state_ = 1;
  this->test_seconds_ = 0;
  this->test_rssi_ = 0;
  this->test_tries_ = 0;
  this->test_seen_ = false;
  this->test_step_ = T_LEAVE;
  this->test_at_ = millis();
}

void LeafObd::set_networks_(bool with_home) {
  auto *wifi = wifi::global_wifi_component;
  wifi->disable();
  wifi->clear_sta();
  for (const auto &n : this->networks_) {
    if (!with_home && this->home_ssid_ == n.ssid)
      continue;
    wifi::WiFiAP ap;
    ap.set_ssid(n.ssid);
    ap.set_password(n.password);
    ap.set_priority(n.priority);
    wifi->add_sta(ap);
  }
}

void LeafObd::hotspot_test_step_(uint32_t now) {
  if (this->test_step_ == T_IDLE)
    return;
  auto *wifi = wifi::global_wifi_component;
  const uint32_t age = now - this->test_at_;
  auto go = [&](TestStep step) {
    this->test_step_ = step;
    this->test_at_ = now;
  };
  auto finish = [&](uint8_t state) {
    this->test_state_ = state;
    ESP_LOGI(TAG, "Hotspot test: result %u, HTTP %d", state, this->up_status_.load());
    go(T_RETURN);
  };
  switch (this->test_step_) {
    case T_LEAVE:
      if (age < TEST_SETTLE_MS)
        return;  // "running" reaches Home Assistant first
      this->set_networks_(false);
      go(T_SWITCH);
      return;
    case T_SWITCH:
      if (age < TEST_SETTLE_MS)
        return;
      if (!wifi->has_sta()) {
        finish(3);
        return;
      }
      wifi->enable();
      go(T_JOIN);
      return;
    case T_JOIN:
      if (wifi->is_connected()) {
        this->test_seconds_ = age / 1000;
        this->test_rssi_ = wifi->wifi_rssi();
        go(T_SEND);
        return;
      }
      for (const auto &found : wifi->get_scan_result())
        this->test_seen_ |= found.get_matches();
      if (age >= TEST_JOIN_MS)
        finish(this->test_seen_ ? 4 : 3);
      return;
    case T_SEND: {
      if (this->up_state_.load() != UP_IDLE || (this->test_tries_ > 0 && age < UP_BACKOFF_MIN_MS))
        return;
      if (!this->upload_task_ready_()) {
        finish(5);
        return;
      }
      char ssid[wifi::SSID_BUFFER_SIZE];
      std::string body = "{\"w\":\"";
      json_escape_append(body, wifi->wifi_ssid_to(ssid));
      char tail[64];
      snprintf(tail, sizeof(tail), "\",\"test\":true,\"rssi\":%d,\"sek\":%u}", this->test_rssi_,
               (unsigned) this->test_seconds_);
      body += tail;
      this->test_tries_++;
      go(T_ANSWER);
      this->queue_upload_(std::move(body));
      return;
    }
    case T_ANSWER: {
      const uint8_t st = this->up_state_.load();
      if (st == UP_QUEUED)
        return;
      std::string().swap(this->up_body_);
      this->up_state_.store(UP_IDLE);
      if (st == UP_OK) {
        finish(2);
      } else if (this->test_tries_ >= TEST_TRIES) {
        finish(5);
      } else {
        go(T_SEND);
      }
      return;
    }
    case T_RETURN:
      this->set_networks_(true);
      go(T_HOME);
      return;
    case T_HOME:
      if (age < TEST_SETTLE_MS)
        return;
      wifi->enable();
      go(T_IDLE);
      return;
    default:
      return;
  }
}

void LeafObd::upload_task_(void *arg) {
  auto *self = static_cast<LeafObd *>(arg);
  esp_http_client_handle_t client = nullptr;
  for (;;) {
    ulTaskNotifyTake(pdTRUE, client == nullptr ? portMAX_DELAY : pdMS_TO_TICKS(UP_IDLE_CLOSE_MS));
    if (self->up_state_.load() != UP_QUEUED) {
      if (client != nullptr) {
        esp_http_client_cleanup(client);  // back home or nothing to send
        client = nullptr;
      }
      continue;
    }
    if (client == nullptr) {
      esp_http_client_config_t cfg = {};
      cfg.url = self->upload_url_.c_str();
      cfg.method = HTTP_METHOD_POST;
      cfg.timeout_ms = UP_TIMEOUT_MS;
      cfg.crt_bundle_attach = esp_crt_bundle_attach;
      cfg.keep_alive_enable = true;  // one TLS handshake for many records
      client = esp_http_client_init(&cfg);
      if (client == nullptr) {
        self->up_status_.store(-1);
        self->up_state_.store(UP_FAILED);
        continue;
      }
      esp_http_client_set_header(client, "Content-Type", "application/json");
    }
    esp_http_client_set_post_field(client, self->up_body_.data(), (int) self->up_body_.size());
    const esp_err_t err = esp_http_client_perform(client);
    const int status = err == ESP_OK ? esp_http_client_get_status_code(client) : -1;
    if (err != ESP_OK || status >= 400) {
      esp_http_client_cleanup(client);  // fresh connection next time
      client = nullptr;
    }
    self->up_status_.store(status);
    self->up_state_.store(status >= 200 && status < 300 ? UP_OK : UP_FAILED);
  }
}
#else
void LeafObd::upload_step_() {}
void LeafObd::upload_poll_() {}
#endif

#ifdef USE_LEAF_OBD_SD
// ------------------------------------------------------- TF card raw log
// Every frame heard and sent, in candump log format: "(1766400000.123456) can0 79B#0221010000000000".
// The main loop fills one of two buffers; a background task writes the other one to the card.
// Files CAN00001.LOG ... rotate at 32 MB; the oldest go when less than 64 MB are free.
static constexpr size_t SD_BUF = 8192;
static constexpr uint32_t SDN_BUF0 = 1, SDN_BUF1 = 2, SDN_RECORD = 4;  // SD task notification bits
static constexpr uint32_t SDQ_FILE_MAX = 256u * 1024;                  // record files rotate at 256 kB
static constexpr uint16_t SDQ_SAVE_EVERY = 16;  // read position to NVS every 16 sent records (HA drops repeats)
static const char *const SDQ_DIR = "/sd/LEAFQ";
static constexpr uint32_t SD_FILE_MAX = 32u * 1024 * 1024;
static constexpr uint64_t SD_MIN_FREE = 64ull * 1024 * 1024;
static constexpr uint32_t SD_HANDOVER_MS = 2000;
static const char *const SD_ROOT = "/sd";

void LeafObd::sd_setup_() {
  this->sd_buf_[0] = static_cast<char *>(malloc(SD_BUF));
  this->sd_buf_[1] = static_cast<char *>(malloc(SD_BUF));
  if (this->sd_buf_[0] == nullptr || this->sd_buf_[1] == nullptr) {
    this->sd_state_ = 2;
    ESP_LOGE(TAG, "SD: no memory for buffers");
    return;
  }
  if (this->clock_ != nullptr) {
    auto t = this->clock_->now();
    if (t.is_valid())
      this->sd_epoch_us_ = (int64_t) t.timestamp * 1000000LL - esp_timer_get_time();
  }
  if (xTaskCreate(LeafObd::sd_task_, "leaf_sd", 7168, this, 1, &this->sd_task_handle_) != pdPASS) {
    this->sd_state_ = 2;
    ESP_LOGE(TAG, "SD: writer task could not start");
  }
}

void LeafObd::sd_free_buffers_() {
  // no usable card: the two raw log buffers (16 kB) go back (main loop, the only user besides the ended task)
  if (this->sd_busy_)
    return;
  for (char *&b : this->sd_buf_) {
    free(b);
    b = nullptr;
  }
}

void LeafObd::sd_log_(uint32_t id, bool ext, const uint8_t *data, uint8_t len) {
  if (this->sd_state_ == 2 || this->sd_buf_[0] == nullptr)
    return;
  const uint8_t a = this->sd_active_;
  size_t &n = this->sd_len_[a];
  if (n + 64 > SD_BUF) {
    this->sd_dropped_++;
    return;
  }
  const int64_t t = esp_timer_get_time() + this->sd_epoch_us_;
  char *p = this->sd_buf_[a] + n;
  int w = snprintf(p, 64, ext ? "(%" PRIu32 ".%06" PRIu32 ") can0 %08" PRIX32 "#"
                               : "(%" PRIu32 ".%06" PRIu32 ") can0 %03" PRIX32 "#",
                   (uint32_t) (t / 1000000), (uint32_t) (t % 1000000), id);
  if (w <= 0 || w > 40)
    return;
  len = std::min<uint8_t>(len, 8);
  for (uint8_t i = 0; i < len; i++) {
    p[w++] = HEX_DIGITS[data[i] >> 4];
    p[w++] = HEX_DIGITS[data[i] & 0x0F];
  }
  p[w++] = '\n';
  n += w;
  this->sd_frames_++;
}

void LeafObd::sd_handover_(uint32_t now) {
  if (this->sd_epoch_us_ == 0 && this->clock_ != nullptr && now - this->sd_last_handover_ >= SD_HANDOVER_MS) {
    auto t = this->clock_->now();  // clock set later (e.g. by Home Assistant): absolute times from now on
    if (t.is_valid())
      this->sd_epoch_us_ = (int64_t) t.timestamp * 1000000LL - esp_timer_get_time();
  }
  if (this->sd_state_ != 1 || this->sd_busy_)
    return;
  const uint8_t a = this->sd_active_;
  const size_t len = this->sd_len_[a];
  if (len == 0 || (len < SD_BUF * 3 / 4 && now - this->sd_last_handover_ < SD_HANDOVER_MS))
    return;
  this->sd_last_handover_ = now;
  this->sd_active_ = a ^ 1;
  this->sd_busy_ = true;
  xTaskNotify(this->sd_task_handle_, a == 0 ? SDN_BUF0 : SDN_BUF1, eSetBits);
}

static uint32_t sd_log_number(const char *name) {
  // CAN00001.LOG -> 1, anything else -> 0
  if (strlen(name) != 12 || strncasecmp(name, "CAN", 3) != 0 || strcasecmp(name + 8, ".LOG") != 0)
    return 0;
  uint32_t n = 0;
  for (int i = 3; i < 8; i++) {
    if (name[i] < '0' || name[i] > '9')
      return 0;
    n = n * 10 + (name[i] - '0');
  }
  return n;
}

static void sd_log_range(uint32_t &lowest, uint32_t &highest) {
  lowest = highest = 0;
  DIR *dir = opendir(SD_ROOT);
  if (dir == nullptr)
    return;
  struct dirent *e;
  while ((e = readdir(dir)) != nullptr) {
    uint32_t n = sd_log_number(e->d_name);
    if (n == 0)
      continue;
    if (lowest == 0 || n < lowest)
      lowest = n;
    highest = std::max(highest, n);
  }
  closedir(dir);
}

bool LeafObd::sd_open_next_() {
  char name[32];
  if (this->sd_file_ != nullptr) {
    fflush(this->sd_file_);
    fsync(fileno(this->sd_file_));
    fclose(this->sd_file_);
    this->sd_file_ = nullptr;
  }
  uint32_t lowest, highest;
  sd_log_range(lowest, highest);
  uint64_t total = 0, free_bytes = 0;
  for (int guard = 0; guard < 64 && lowest != 0 && lowest <= highest; guard++) {
    if (esp_vfs_fat_info(SD_ROOT, &total, &free_bytes) != ESP_OK || free_bytes >= SD_MIN_FREE)
      break;
    snprintf(name, sizeof(name), "%s/CAN%05u.LOG", SD_ROOT, (unsigned) lowest);
    unlink(name);  // card nearly full: the oldest log goes
    lowest++;
  }
  this->sd_file_no_ = highest >= 99999 ? 1 : highest + 1;
  snprintf(name, sizeof(name), "%s/CAN%05u.LOG", SD_ROOT, (unsigned) this->sd_file_no_);
  this->sd_file_ = fopen(name, "a");
  this->sd_file_bytes_ = 0;
  if (this->sd_file_ == nullptr) {
    ESP_LOGE(TAG, "SD: %s cannot be opened", name);
    return false;
  }
  ESP_LOGI(TAG, "SD: writing %s", name);
  return true;
}

/// Mount the TF card. `format` also creates a FAT file system, but only on a card that has none.
esp_err_t LeafObd::sd_mount_(bool format) {
  spi_bus_config_t bus = {};
  bus.mosi_io_num = GPIO_NUM_15;
  bus.miso_io_num = GPIO_NUM_2;
  bus.sclk_io_num = GPIO_NUM_14;
  bus.quadwp_io_num = -1;
  bus.quadhd_io_num = -1;
  bus.max_transfer_sz = 4096;
  sdmmc_host_t host = SDSPI_HOST_DEFAULT();
  gpio_set_pull_mode(GPIO_NUM_2, GPIO_PULLUP_ONLY);
  esp_err_t err = spi_bus_initialize(static_cast<spi_host_device_t>(host.slot), &bus, SPI_DMA_CH_AUTO);
  if (err == ESP_OK || err == ESP_ERR_INVALID_STATE) {  // INVALID_STATE: already set up by an earlier try
    sdspi_device_config_t slot = SDSPI_DEVICE_CONFIG_DEFAULT();
    slot.gpio_cs = GPIO_NUM_13;
    slot.host_id = static_cast<spi_host_device_t>(host.slot);
    esp_vfs_fat_sdmmc_mount_config_t mount = {};
    mount.format_if_mount_failed = format;  // only after the button: the card may hold other files
    mount.max_files = 4;                    // raw log, record writer, record reader, spare
    mount.allocation_unit_size = 16 * 1024;
    sdmmc_card_t *card = nullptr;
    // some cards need a moment after power-up or a slower clock: 3 tries before giving up
    for (const int khz : {20000, 10000, 4000}) {
      host.max_freq_khz = khz;
      err = esp_vfs_fat_sdspi_mount(SD_ROOT, &host, &slot, &mount, &card);
      if (err == ESP_OK || err == ESP_FAIL)  // ESP_FAIL: the card answers, but it has no FAT file system
        break;
      if (err == ESP_ERR_NOT_SUPPORTED)  // some older cards refuse CMD59 (CRC on) in SPI mode
        host.flags |= SDMMC_HOST_FLAG_SPI_IGNORE_DATA_CRC;
      vTaskDelay(pdMS_TO_TICKS(1000));
    }
  }
  this->sd_error_ = err;
  return err;
}

void LeafObd::format_sd() {
  if (this->sd_state_.load() != 2 || this->sd_error_.load() != ESP_FAIL) {
    ESP_LOGW(TAG, "SD: not formatted - only a card without a readable file system is ever formatted");
    return;
  }
  this->sd_state_ = 3;
  if (xTaskCreate(LeafObd::sd_format_task_, "leaf_sdf", 7168, this, 1, nullptr) != pdPASS)
    this->sd_state_ = 2;
}

void LeafObd::sd_format_task_(void *arg) {
  auto *self = static_cast<LeafObd *>(arg);
  const esp_err_t err = self->sd_mount_(true);
  if (err == ESP_OK) {
    self->defer([]() { App.safe_reboot(); });  // the normal start then picks the card up
  } else {
    ESP_LOGE(TAG, "SD: formatting failed (%s)", esp_err_to_name(err));
    self->sd_state_ = 2;
  }
  vTaskDelete(nullptr);
}

void LeafObd::sd_task_(void *arg) {
  auto *self = static_cast<LeafObd *>(arg);
  const esp_err_t err = self->sd_mount_(false);
  bool usable = err == ESP_OK;
  if (usable && (!self->sdq_task_init_() || !self->sd_open_next_())) {
    self->sd_error_ = ESP_ERR_INVALID_STATE;  // mounted, but files cannot be written (write protection, full)
    usable = false;
  }
  if (!usable) {
    ESP_LOGW(TAG, "SD: no usable TF card (%s) - records stay in the flash ring, no raw CAN log",
             esp_err_to_name(err));
    self->sdq_ready_ = false;
    self->sd_state_ = 2;
    vTaskDelay(pdMS_TO_TICKS(50));
    self->sdq_return_queued_();
    if (self->sdq_wr_ != nullptr) {
      fclose(self->sdq_wr_);
      self->sdq_wr_ = nullptr;
    }
    vTaskDelete(nullptr);
    return;
  }
  self->sd_state_ = 1;
  uint32_t last_sync = millis();
  for (;;) {
    uint32_t bits = 0;
    xTaskNotifyWait(0, UINT32_MAX, &bits, pdMS_TO_TICKS(1000));
    bool ok = self->sdq_task_write_();  // records first: they matter more than the raw log
    if (ok && (bits & (SDN_BUF0 | SDN_BUF1))) {
      const uint8_t idx = (bits & SDN_BUF1) ? 1 : 0;
      const size_t len = self->sd_len_[idx];
      if (self->sd_file_bytes_ + len > SD_FILE_MAX)
        ok = self->sd_open_next_();
      if (ok && len > 0) {
        ok = fwrite(self->sd_buf_[idx], 1, len, self->sd_file_) == len;
        self->sd_file_bytes_ += len;
        fflush(self->sd_file_);
        if (ok && millis() - last_sync >= 5000) {
          fsync(fileno(self->sd_file_));  // power goes with the ignition: keep the directory entry current
          last_sync = millis();
        }
      }
      self->sd_len_[idx] = 0;
      self->sd_busy_ = false;
    }
    if (!ok) {
      ESP_LOGE(TAG, "SD: write failed - records go to the flash ring, raw CAN log off");
      self->sd_error_ = ESP_ERR_INVALID_STATE;
      self->sdq_ready_ = false;
      self->sd_state_ = 2;
      vTaskDelay(pdMS_TO_TICKS(50));  // a record pushed just before the flag changed is caught too
      self->sdq_return_queued_();
      for (FILE **f : {&self->sd_file_, &self->sdq_wr_}) {
        if (*f != nullptr) {
          fclose(*f);
          *f = nullptr;
        }
      }
      self->sd_busy_ = false;
      vTaskDelete(nullptr);
      return;
    }
  }
}

// ------------------------------------------------------ record queue on the card
static void sdq_name(char *out, size_t n, uint32_t no) { snprintf(out, n, "%s/Q%07u.REC", SDQ_DIR, (unsigned) no); }

static uint32_t sdq_number(const char *name) {
  // Q0000001.REC -> 1, anything else -> 0
  if (strlen(name) != 12 || (name[0] != 'Q' && name[0] != 'q') || strcasecmp(name + 8, ".REC") != 0)
    return 0;
  uint32_t n = 0;
  for (int i = 1; i < 8; i++) {
    if (name[i] < '0' || name[i] > '9')
      return 0;
    n = n * 10 + (name[i] - '0');
  }
  return n;
}

bool LeafObd::sdq_task_init_() {
  mkdir(SDQ_DIR, 0777);  // fails harmlessly when it exists
  DIR *dir = opendir(SDQ_DIR);
  if (dir == nullptr) {
    ESP_LOGE(TAG, "SD: folder LEAFQ cannot be created");
    return false;
  }
  uint32_t lowest = 0, highest = 0;
  struct dirent *e;
  while ((e = readdir(dir)) != nullptr) {
    const uint32_t n = sdq_number(e->d_name);
    if (n == 0)
      continue;
    if (lowest == 0 || n < lowest)
      lowest = n;
    highest = std::max(highest, n);
  }
  closedir(dir);

  uint64_t pos = 0;
  if (this->nvs_ok_)
    nvs_get_u64(this->nvs_, "sdq", &pos);
  uint32_t rd_no = pos >> 32, rd_off = pos & 0xFFFFFFFFu;
  if (lowest == 0) {
    rd_no = highest = 1;
    rd_off = 0;
  } else if (rd_no < lowest || rd_no > highest) {
    rd_no = lowest;  // files were removed (or the card is new): start with the oldest
    rd_off = 0;
  }

  char name[40];
  struct stat st;
  sdq_name(name, sizeof(name), rd_no);
  if (rd_off > 0 && (stat(name, &st) != 0 || (uint32_t) st.st_size < rd_off))
    rd_off = 0;  // position does not fit the file (other card): read the file from the start

  // count the waiting records and make sure the last file ends with a complete line
  uint32_t pending = 0;
  char buf[512];
  for (uint32_t n = rd_no; lowest != 0 && n <= highest; n++) {
    sdq_name(name, sizeof(name), n);
    FILE *f = fopen(name, "r");
    if (f == nullptr)
      continue;
    if (n == rd_no && rd_off > 0)
      fseek(f, rd_off, SEEK_SET);
    size_t got;
    char last = '\n';
    while ((got = fread(buf, 1, sizeof(buf), f)) > 0) {
      for (size_t i = 0; i < got; i++)
        pending += buf[i] == '\n';
      last = buf[got - 1];
    }
    fclose(f);
    if (n == highest && last != '\n') {
      FILE *a = fopen(name, "a");  // power was cut in the middle of a record: close that line
      if (a != nullptr) {
        fputc('\n', a);
        fclose(a);
        pending++;
      }
    }
  }

  sdq_name(name, sizeof(name), highest);
  if (stat(name, &st) == 0 && (uint32_t) st.st_size >= SDQ_FILE_MAX) {
    highest++;
    sdq_name(name, sizeof(name), highest);
  }
  this->sdq_wr_ = fopen(name, "a");
  if (this->sdq_wr_ == nullptr) {
    ESP_LOGE(TAG, "SD: %s cannot be opened", name);
    return false;
  }
  this->sdq_wr_bytes_ = stat(name, &st) == 0 ? st.st_size : 0;
  this->sdq_rd_no_ = rd_no;
  this->sdq_rd_off_ = rd_off;
  this->sdq_wr_no_ = highest;
  this->sdq_pending_ = pending;
  this->sdq_ready_ = true;
  ESP_LOGI(TAG, "SD: records in LEAFQ, %u waiting, writing Q%07u.REC", (unsigned) pending, (unsigned) highest);
  return true;
}

bool LeafObd::sdq_push_(const std::string &payload) {
  if (!this->sdq_ready_ || this->sdq_in_ == nullptr || this->sd_task_handle_ == nullptr)
    return false;
  auto *rec = new std::string(payload);
  for (char &c : *rec) {
    if (c == '\n' || c == '\r')
      c = ' ';  // one record per line
  }
  if (xQueueSend(this->sdq_in_, &rec, 0) != pdTRUE) {
    delete rec;
    return false;
  }
  xTaskNotify(this->sd_task_handle_, SDN_RECORD, eSetBits);
  return true;
}

bool LeafObd::sdq_task_write_() {
  std::string *rec = nullptr;
  while (xQueuePeek(this->sdq_in_, &rec, 0) == pdTRUE) {
    if (this->sdq_wr_bytes_ >= SDQ_FILE_MAX) {
      char name[40];
      fclose(this->sdq_wr_);
      const uint32_t no = this->sdq_wr_no_.load() + 1;
      sdq_name(name, sizeof(name), no);
      this->sdq_wr_ = fopen(name, "a");
      this->sdq_wr_bytes_ = 0;
      if (this->sdq_wr_ == nullptr)
        return false;  // the record stays queued and goes back to the main loop
      this->sdq_wr_no_ = no;
    }
    FILE *f = this->sdq_wr_;
    const bool ok = fwrite(rec->data(), 1, rec->size(), f) == rec->size() && fputc('\n', f) != EOF &&
                    fflush(f) == 0 && fsync(fileno(f)) == 0;
    if (!ok)
      return false;
    xQueueReceive(this->sdq_in_, &rec, 0);
    this->sdq_wr_bytes_ += rec->size() + 1;
    delete rec;
    this->sdq_pending_++;  // only now: the line is on the card and its size is in the directory entry
  }
  return true;
}

void LeafObd::sdq_return_queued_() {
  std::string *rec = nullptr;
  while (this->sdq_in_ != nullptr && xQueueReceive(this->sdq_in_, &rec, 0) == pdTRUE) {
    if (this->sdq_back_ == nullptr || xQueueSend(this->sdq_back_, &rec, pdMS_TO_TICKS(100)) != pdTRUE)
      delete rec;
  }
}

bool LeafObd::sdq_load_() {
  if (!this->sdq_ready_ || this->sdq_pending_.load() == 0)
    return false;
  char name[40];
  for (int guard = 0; guard < 8; guard++) {
    const uint32_t wr_no = this->sdq_wr_no_.load();
    sdq_name(name, sizeof(name), this->sdq_rd_no_);
    bool fresh = false;
    if (this->sdq_rd_ == nullptr) {
      fresh = true;
      this->sdq_rd_ = fopen(name, "r");
      if (this->sdq_rd_ == nullptr) {
        if (this->sdq_rd_no_ < wr_no) {
          this->sdq_rd_no_++;  // file gone: next one
          this->sdq_rd_off_ = 0;
          continue;
        }
        return false;
      }
      if (fseek(this->sdq_rd_, this->sdq_rd_off_, SEEK_SET) != 0) {
        fclose(this->sdq_rd_);
        this->sdq_rd_ = nullptr;
        return false;
      }
    }
    if ((uint32_t) ftell(this->sdq_rd_) != this->sdq_rd_off_ && fseek(this->sdq_rd_, this->sdq_rd_off_, SEEK_SET) != 0) {
      fclose(this->sdq_rd_);  // the last record was not confirmed: read it again
      this->sdq_rd_ = nullptr;
      return false;
    }
    this->current_.resize(SDQ_LINE);
    char *line = this->current_.data();
    const bool got = fgets(line, SDQ_LINE, this->sdq_rd_) != nullptr;
    const long end = got ? ftell(this->sdq_rd_) : -1;  // not strlen: a damaged card may hold zero bytes
    const size_t len = end > (long) this->sdq_rd_off_ ? end - this->sdq_rd_off_ : 0;
    if (len == SDQ_LINE - 1 && line[len - 1] != '\n') {
      this->sdq_rd_off_ += len;  // longer than any record: damaged, skip it piece by piece
      continue;
    }
    const bool complete = len > 0 && len < SDQ_LINE && line[len - 1] == '\n';
    if (!complete) {  // end of file
      fclose(this->sdq_rd_);
      this->sdq_rd_ = nullptr;
      if (this->sdq_rd_no_ < wr_no) {
        unlink(name);  // every record of this file went out
        this->sdq_rd_no_++;
        this->sdq_rd_off_ = 0;
        this->sdq_save_pos_();
        continue;
      }
      if (fresh && got == false && len == 0)
        this->sdq_pending_ = 0;  // nothing behind the read position although records were counted: recount
      return false;  // file being written: reopen next time to see the new lines
    }
    const uint32_t next = this->sdq_rd_off_ + len;
    if (line[0] != '{' || len < 3 || line[len - 2] != '}') {  // remains of a record cut by a power loss
      this->sdq_rd_off_ = next;
      if (this->sdq_pending_.load() > 0)
        this->sdq_pending_--;
      continue;
    }
    this->current_.resize(len - 1);  // without the line end
    this->sdq_cur_next_ = next;
    this->cur_from_sd_ = true;
    this->has_current_ = true;
    return true;
  }
  return false;
}

void LeafObd::sdq_mark_sent_() {
  this->sdq_rd_off_ = this->sdq_cur_next_;
  if (this->sdq_pending_.load() > 0)
    this->sdq_pending_--;
  this->has_current_ = false;
  this->cur_from_sd_ = false;
  if (++this->sdq_unsaved_ >= SDQ_SAVE_EVERY || this->sdq_pending_.load() == 0)
    this->sdq_save_pos_();
}

void LeafObd::sdq_save_pos_() {
  this->sdq_unsaved_ = 0;
  if (!this->nvs_ok_)
    return;
  nvs_set_u64(this->nvs_, "sdq", ((uint64_t) this->sdq_rd_no_ << 32) | this->sdq_rd_off_);
  nvs_commit(this->nvs_);
}
#endif

}  // namespace leaf_obd
}  // namespace esphome
