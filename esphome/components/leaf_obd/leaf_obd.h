#pragma once

#include <atomic>
#include <cmath>
#include <string>
#include <vector>

#include "esphome/core/defines.h"
#include "esphome/core/component.h"
#include "esphome/core/helpers.h"
#include "esphome/core/preferences.h"
#include "esphome/components/canbus/canbus.h"
#include "esphome/components/time/real_time_clock.h"

#include <esp_partition.h>

#if defined(USE_LEAF_OBD_SD) || defined(USE_LEAF_OBD_UPLOAD)
#include <cstdio>
#include <freertos/FreeRTOS.h>
#include <freertos/queue.h>
#include <freertos/task.h>
#endif
#ifdef USE_LEAF_OBD_SD
#include <nvs.h>
#endif

namespace esphome {
namespace leaf_obd {

enum Fault : uint8_t { FAULT_NONE, FAULT_BUS_OFF, FAULT_NO_ACK, FAULT_ERRORS, FAULT_SILENT };

/// One read-only diagnostic request (ISO-TP over 11-bit CAN).
struct Request {
  uint16_t tx;
  uint16_t rx;
  const char *hex;  // service + data, e.g. "2101"
  uint8_t every;    // 1 = every cycle, 5 = heavy, 60 = rare, 0 = full scan only
  uint8_t flags;    // F_DRIVE / F_CHARGE
};

static constexpr uint8_t F_DRIVE = 1;   // every cycle while the car is driving (tyre pressures)
static constexpr uint8_t F_CHARGE = 2;  // part of the short cycles while DC fast charging

class LeafObd : public Component {
 public:
  void set_canbus(canbus::Canbus *bus) { this->bus_ = bus; }
  void set_time(time::RealTimeClock *clock) { this->clock_ = clock; }
  void set_interval(uint32_t ms) { this->interval_ = ms; }
  void set_fast_interval(uint32_t ms) { this->fast_interval_ = ms; }
  void set_partition(const std::string &p) { this->partition_name_ = p; }
  void set_load_threshold(float amps) { this->load_threshold_ = amps; }
  void set_sd_card(bool on) { this->sd_enabled_ = on; }
#ifdef USE_LEAF_OBD_UPLOAD
  void set_upload_url(const std::string &url) { this->upload_url_ = url; }
  void set_home_ssid(const std::string &ssid) { this->home_ssid_ = ssid; }
  /// the networks of the wifi: block, for the hotspot test (the strings stay in flash)
  void add_network(const char *ssid, const char *password, int8_t priority) {
    this->networks_.push_back({ssid, password, priority});
  }
  /// Try the way over the hotspot while at home: leave the home Wi-Fi, join one of the other networks,
  /// send {"w":..,"test":true} to the webhook, then go back home (5 minutes at most).
  void start_hotspot_test();
  /// 0 = never tried, 1 = running, 2 = sent, 3 = no hotspot in sight, 4 = hotspot does not let us in,
  /// 5 = connected, but the webhook was not reached
  uint8_t hotspot_test_state() const { return this->test_state_; }
  uint32_t hotspot_test_seconds() const { return this->test_seconds_; }  // until connected
  int hotspot_test_rssi() const { return this->test_rssi_; }
  int hotspot_test_status() const { return this->up_status_.load(); }  // HTTP status, -1 = no connection
  /// The hotspot since the start of the logger: how often joined, seconds without it in between, when
  /// it was lost the last time (Unix time, 0 = never) and the failed upload before that (0 = none failed)
  bool hotspot_up() const { return this->link_up_; }
  uint32_t hotspot_joins() const { return this->link_joins_; }
  uint32_t hotspot_gap_seconds() const { return this->link_gap_s_; }
  uint32_t hotspot_lost_time() const { return this->link_lost_time_; }
  int hotspot_lost_status() const { return this->link_lost_status_; }
#endif

  void setup() override;
  void loop() override;
  void dump_config() override;
  float get_setup_priority() const override { return setup_priority::AFTER_CONNECTION; }

  /// Ask for a full read-out (fault codes of all units) in the next cycle.
  void request_scan() { this->scan_requested_ = true; }
  uint32_t pending_records() const {
#ifdef USE_LEAF_OBD_SD
    return this->pending_ + this->sdq_pending_.load();
#else
    return this->pending_;
#endif
  }
  /// records waiting on the TF card (0 without card)
  uint32_t sd_pending_records() const {
#ifdef USE_LEAF_OBD_SD
    return this->sdq_pending_.load();
#else
    return 0;
#endif
  }
  /// Home Assistant confirms a record (API action "record_ack"): only then it counts as sent.
  /// seq = "s" of the record, 0 = the one just sent (Home Assistant could not read it).
  void ack(int32_t seq);
  uint32_t cycles() const { return this->cycle_; }

  /// Transmit lock: set after CAN errors (e.g. CAN-High/Low swapped). Listening goes on.
  bool tx_blocked() const { return this->tx_blocked_; }
  uint8_t failed_boots() const { return this->fail_boots_; }
  /// 0 = no answer yet, 1 = polling, 2 = pausing after a fault, 3 = transmit lock
  uint8_t can_state() const { return this->tx_blocked_ ? 3 : (this->sleeping_ ? 2 : (this->any_reply_ ? 1 : 0)); }
  Fault last_fault() const { return this->fault_; }
  uint16_t faults() const { return this->faults_; }
  bool in_home_wifi() const;
  void clear_tx_block();
  bool driving() const { return this->driving_; }
  // driving gear seen in the last cycle, or a strong discharge in the last minute (for "Leaf zu Hause")
  bool moving() const;
  bool dc_charging() const { return this->dc_; }
  uint32_t load_captures() const { return this->captures_; }
  /// 0 = no card configured, 1 = writing, 2 = card missing or failed, 3 = being formatted
  uint8_t sd_state() const { return this->sd_state_.load(); }
  /// create a FAT file system on a card that has none (never touches a readable card), then restart
  void format_sd();
  /// why the card is not used (ESP_OK while it works): for the status text in HA
  esp_err_t sd_error() const { return this->sd_error_.load(); }
  uint32_t sd_frames() const { return this->sd_frames_; }
  uint32_t sd_dropped() const { return this->sd_dropped_; }

  uint32_t uploaded() const { return this->up_ok_; }
  uint32_t upload_failures() const { return this->up_fail_; }

  /// 12 V battery from the Victron SmartShunt (BLE); sent as "v" with every cycle record
  void set_12v(float volts, float amps, float soc) {
    this->v12_v_ = volts;
    this->v12_a_ = amps;
    this->v12_soc_ = soc;
    this->v12_at_ = millis() | 1;
  }

  /// memory figures for the diagnostic sensors (bytes): free now, largest block, lowest since start
  static uint32_t free_heap();
  static uint32_t largest_block();
  static uint32_t lowest_heap();

 protected:
  enum class Target : uint8_t { CYCLE, WATCH, CAPTURE, PROBE };

  // ---- CAN / ISO-TP
  void on_frame_(const canbus::CanFrame &frame);
  void send_request_(const Request &req, Target target);
  void send_frame_(uint16_t id, const uint8_t *data, uint8_t len);
  void finish_request_(bool ok);
  void note_broadcast_(const canbus::CanFrame &frame);
  void check_bus_(uint32_t now);
  void abort_tx_();
  void trip_tx_block_(const char *why);
  void pause_(uint32_t now, Fault fault);
  bool probe_due_(uint32_t now) const;
  void on_probe_(bool answered);

  // ---- polling
  void start_cycle_(uint32_t now, bool fast);
  void next_request_();
  void close_cycle_record_();
  void note_state_(const Request &req);
  void on_watch_reply_(uint32_t now);
  void finish_capture_();
  std::string record_head_(const char *kind);
  uint32_t clock_time_();  // Unix time from the RTC, 0 = not set
  void note_power_(float amps, float volts, uint32_t now);

  // ---- storage (append-only ring of records in a raw data partition; with a TF card the card is used)
  void storage_init_();
  bool storage_append_(const std::string &payload);
  bool load_next_();  // oldest record not yet sent -> current_
  void mark_sent_();
  bool current_on_card_() const {
#ifdef USE_LEAF_OBD_SD
    return this->cur_from_sd_;
#else
    return false;
#endif
  }

  // ---- sending: at home as Home Assistant event over the API, on the road over the phone hotspot
  void send_records_(uint32_t now);
  bool api_send_();
  uint32_t next_send_{0};
  uint32_t api_sent_at_{0};
  uint8_t api_tries_{0};
  bool api_waiting_{false};  // event is out, record_ack still missing
  bool flash_append_(const std::string &payload);
  bool flash_load_();
  uint32_t sector_of_(uint32_t off) const { return off / SECTOR; }

#ifdef USE_LEAF_OBD_SD
  // ---- raw CAN log on the TF card (candump format), written by a background task
  void sd_setup_();
  void sd_log_(uint32_t id, bool ext, const uint8_t *data, uint8_t len);
  void sd_handover_(uint32_t now);
  bool sd_open_next_();
  static void sd_task_(void *arg);
  static void sd_format_task_(void *arg);
  esp_err_t sd_mount_(bool format);
  FILE *sd_file_{nullptr};
  uint32_t sd_file_no_{0};
  uint32_t sd_file_bytes_{0};
  char *sd_buf_[2]{nullptr, nullptr};
  size_t sd_len_[2]{0, 0};
  uint8_t sd_active_{0};
  std::atomic<bool> sd_busy_{false};
  TaskHandle_t sd_task_handle_{nullptr};
  uint32_t sd_last_handover_{0};
  int64_t sd_epoch_us_{0};  // wall clock at esp_timer 0, 0 = unknown (relative time)

  // ---- record queue on the TF card: files LEAFQ/Q0000001.REC, one JSON record per line.
  // The SD task writes (fsync after every record), the main loop reads; the read position is kept in NVS.
  bool sdq_push_(const std::string &payload);
  bool sdq_load_();
  void sdq_mark_sent_();
  void sdq_save_pos_();
  void sd_free_buffers_();
  void sdq_return_queued_();
  bool sdq_task_init_();
  bool sdq_task_write_();
  QueueHandle_t sdq_in_{nullptr};    // main loop -> SD task (std::string *)
  QueueHandle_t sdq_back_{nullptr};  // SD task -> main loop after a card failure (records go to flash)
  std::vector<std::string> sdq_hold_;  // records made while the card is still being mounted
  FILE *sdq_wr_{nullptr};              // SD task only
  uint32_t sdq_wr_bytes_{0};
  std::atomic<uint32_t> sdq_wr_no_{0};
  std::atomic<uint32_t> sdq_pending_{0};
  std::atomic<bool> sdq_ready_{false};
  FILE *sdq_rd_{nullptr};  // main loop only
  uint32_t sdq_rd_no_{0};
  uint32_t sdq_rd_off_{0};
  uint32_t sdq_cur_next_{0};
  uint16_t sdq_unsaved_{0};
  bool cur_from_sd_{false};
  nvs_handle_t nvs_{0};
  bool nvs_ok_{false};
#endif

  // 12 V battery (Victron SmartShunt over BLE)
  float v12_v_{NAN}, v12_a_{NAN}, v12_soc_{NAN};
  uint32_t v12_at_{0};

  struct Seen {
    uint16_t id;
    uint32_t count;
    uint8_t len;
    uint8_t data[8];
  };
  static constexpr size_t MAX_SEEN = 48;
  std::vector<Seen> seen_;
  std::vector<uint16_t> silent_;

  static constexpr uint32_t SECTOR = 4096;
  static constexpr uint8_t MAGIC = 0xA5;

  canbus::Canbus *bus_{nullptr};
  time::RealTimeClock *clock_{nullptr};
  std::string partition_name_{"leaflog"};
  uint32_t interval_{60000};
  uint32_t fast_interval_{15000};
  float load_threshold_{120.0f};
  bool sd_enabled_{false};
  HighFrequencyLoopRequester high_freq_;

  // request queue of the running cycle
  std::vector<const Request *> queue_;
  size_t queue_pos_{0};
  bool cycle_running_{false};
  bool scan_cycle_{false};
  bool fast_cycle_{false};
  bool scan_requested_{true};  // first cycle after power-on does a full read-out
  uint32_t cycle_{0};
  uint32_t full_cycles_{0};
  uint32_t last_cycle_start_{0};
  uint32_t last_full_{0};
  std::string record_;  // JSON being built for the running cycle
  bool record_has_values_{false};

  // car state, taken from the replies of each cycle
  bool power_on_{false};
  bool dc_{false};
  bool driving_{false};
  uint8_t gear_{0};
  float speed_{0};
  bool got_power_{false};
  uint16_t cycle_replies_{0};
  uint8_t quiet_cycles_{0};
  bool sleeping_{false};  // bus fault or no answers: polling pauses, only a rare probe is sent
  bool heard_{false};
  uint32_t sleep_since_{0};
  uint32_t probe_at_{0};
  uint32_t probe_wait_{5000};
  uint8_t probes_{0};  // unanswered in a row
  Fault fault_{FAULT_NONE};
  uint16_t faults_{0};

  // load watch (pack current about once a second while the car is on) and captures
  std::vector<const Request *> extra_;
  size_t extra_pos_{0};
  uint32_t last_watch_{0};
  uint32_t last_draw_{0};
  uint32_t last_capture_{0};
  uint32_t captures_{0};
  std::string cap_record_;

  // driving style: pack power sampled by the watch, sent as "f" with every cycle record
  float st_wh_out_{0}, st_wh_regen_{0};  // Wh since boot (sampled about once a second)
  uint16_t st_acc_{0}, st_brake_{0};     // hard accelerations / strong regenerative brakings since boot
  float st_kw_max_{0}, st_regen_max_{0};  // peaks since the last record
  bool st_acc_armed_{true}, st_brake_armed_{true}, st_any_{false};
  uint32_t st_last_ms_{0};

  // hotspot upload
  void upload_step_();  // starts the upload of one record in the background task
  void upload_poll_();
  uint32_t up_ok_{0};
  uint32_t up_fail_{0};
#ifdef USE_LEAF_OBD_UPLOAD
  static void upload_task_(void *arg);
  std::string upload_url_;
  std::string home_ssid_;  // in this Wi-Fi the API is used, never the webhook
  std::string up_body_;            // handed to the task while up_state_ == UP_QUEUED
  std::atomic<uint8_t> up_state_{0};
  std::atomic<int> up_status_{0};  // HTTP status of the last attempt, -1 = no connection
  TaskHandle_t up_task_{nullptr};
  uint32_t up_retry_at_{0};
  uint32_t up_backoff_{0};
  uint32_t up_fail_row_{0};  // failed uploads since the last good one
  bool upload_task_ready_();
  void queue_upload_(std::string &&body);

  // hotspot link
  void hotspot_link_step_(uint32_t now);
  void link_alive_();
  bool link_up_{false};
  uint32_t link_check_at_{0};
  uint32_t link_alive_at_{0};
  uint32_t link_alives_{0};
  uint32_t link_joins_{0};
  uint32_t link_gap_s_{0};
  uint32_t link_lost_at_{0};
  uint32_t link_lost_time_{0};
  int link_lost_status_{0};

  // hotspot test
  enum TestStep : uint8_t { T_IDLE, T_LEAVE, T_SWITCH, T_JOIN, T_SEND, T_ANSWER, T_RETURN, T_HOME };
  void hotspot_test_step_(uint32_t now);
  void set_networks_(bool with_home);
  struct Network {
    const char *ssid;
    const char *password;
    int8_t priority;
  };
  std::vector<Network> networks_;
  uint32_t test_at_{0};
  uint32_t test_seconds_{0};
  int test_rssi_{0};
  uint8_t test_state_{0};
  uint8_t test_tries_{0};
  TestStep test_step_{T_IDLE};
  bool test_seen_{false};
#endif

  // transmit lock
  bool tx_blocked_{false};
  bool any_reply_{false};
  uint8_t fail_boots_{0};
  uint8_t last_tec_{0};
  uint32_t stuck_since_{0};
  uint16_t lost_tx_{0};  // transmit interrupts lost by the ESP32, cleared without a pause
  uint32_t last_bus_check_{0};
  ESPPreferenceObject pref_;
  bool proven_{false};  // answers were received with this wiring at some time (kept in flash)
  ESPPreferenceObject proven_pref_;

  // ISO-TP state of the request in flight
  const Request *active_{nullptr};
  Target target_{Target::CYCLE};
  uint32_t sent_at_{0};
  std::vector<uint8_t> rx_buf_;
  uint16_t rx_expected_{0};
  uint8_t rx_seq_{0};
  bool rx_done_{false};
  bool rx_failed_{false};

  // storage
  const esp_partition_t *part_{nullptr};
  uint32_t head_{0};      // next write offset
  uint32_t seq_{0};       // next sequence number in the flash ring
  uint32_t record_no_{0};  // "s" of the records: start number << 16 | count, never the same twice
  uint32_t pending_{0};   // records not yet published
  uint32_t scan_pos_{0};  // upload cursor
  uint32_t scanned_{0};   // bytes passed since the last record found
  std::string current_;
  uint32_t current_off_{0};
  uint32_t current_next_{0};
  bool has_current_{false};

  // SD statistics (also used without a card: always 0)
  std::atomic<uint8_t> sd_state_{0};
  std::atomic<esp_err_t> sd_error_{ESP_OK};
  uint32_t sd_frames_{0};
  uint32_t sd_dropped_{0};
};

}  // namespace leaf_obd
}  // namespace esphome
