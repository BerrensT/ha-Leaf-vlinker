#pragma once

#include <string>
#include <vector>

#include "esphome/core/component.h"
#include "esphome/components/canbus/canbus.h"
#include "esphome/components/time/real_time_clock.h"

#include <esp_partition.h>

namespace esphome {
namespace leaf_obd {

/// One read-only diagnostic request (ISO-TP over 11-bit CAN).
struct Request {
  uint16_t tx;
  uint16_t rx;
  const char *hex;  // service + data, e.g. "2101"
  uint8_t every;    // 1 = every cycle, 5 = heavy, 60 = rare, 0 = full scan only
};

class LeafObd : public Component {
 public:
  void set_canbus(canbus::Canbus *bus) { this->bus_ = bus; }
  void set_time(time::RealTimeClock *clock) { this->clock_ = clock; }
  void set_interval(uint32_t ms) { this->interval_ = ms; }
  void set_partition(const std::string &p) { this->partition_name_ = p; }

  void setup() override;
  void loop() override;
  void dump_config() override;
  float get_setup_priority() const override { return setup_priority::AFTER_CONNECTION; }

  /// Ask for a full read-out (fault codes of all units) in the next cycle.
  void request_scan() { this->scan_requested_ = true; }
  uint32_t pending_records() const { return this->pending_; }
  /// Upload from YAML: load_next() fills current_record(), mark_sent() after the event went out.
  bool load_next();
  const std::string &current_record() const { return this->current_; }
  void mark_sent();
  uint32_t cycles() const { return this->cycle_; }

 protected:
  // ---- CAN / ISO-TP
  void on_frame_(const canbus::CanFrame &frame);
  void send_request_(const Request &req);
  void finish_request_(bool ok);
  void note_broadcast_(const canbus::CanFrame &frame);

  // ---- polling
  void start_cycle_(uint32_t now);
  void next_request_();

  // ---- storage (append-only ring of records in a raw data partition)
  void storage_init_();
  bool storage_append_(const std::string &payload);
  uint32_t sector_of_(uint32_t off) const { return off / SECTOR; }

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

  // request queue of the running cycle
  std::vector<const Request *> queue_;
  size_t queue_pos_{0};
  bool cycle_running_{false};
  bool scan_cycle_{false};
  bool scan_requested_{true};  // first cycle after power-on does a full read-out
  uint32_t cycle_{0};
  uint32_t last_cycle_start_{0};
  std::string record_;  // JSON being built for the running cycle
  bool record_has_values_{false};

  // ISO-TP state of the request in flight
  const Request *active_{nullptr};
  uint32_t sent_at_{0};
  std::vector<uint8_t> rx_buf_;
  uint16_t rx_expected_{0};
  uint8_t rx_seq_{0};
  bool rx_done_{false};
  bool rx_failed_{false};

  // storage
  const esp_partition_t *part_{nullptr};
  uint32_t head_{0};      // next write offset
  uint32_t seq_{0};       // next record sequence number
  uint32_t pending_{0};   // records not yet published
  uint32_t scan_pos_{0};  // upload cursor
  std::string current_;
  uint32_t current_off_{0};
  uint32_t current_next_{0};
  bool has_current_{false};
};

}  // namespace leaf_obd
}  // namespace esphome
