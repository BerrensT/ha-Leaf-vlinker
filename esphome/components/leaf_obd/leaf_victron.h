#pragma once

#include "esphome/core/defines.h"

#ifdef USE_LEAF_OBD_VICTRON
#include <array>

#include "esphome/core/component.h"
#include "esphome/components/esp32_ble_tracker/esp32_ble_tracker.h"

namespace esphome {
namespace leaf_obd {

class LeafObd;

/// Victron SmartShunt "instant readout" (BLE advertisements, AES-CTR with the bindkey).
/// Only listens - it never connects to the shunt. Hands voltage, current and state of charge
/// to the logger, which sends them with every cycle record (key "v").
class LeafVictron : public Component, public esp32_ble_tracker::ESPBTDeviceListener {
 public:
  void set_parent(LeafObd *parent) { this->parent_ = parent; }
  void set_address(uint64_t address) { this->address_ = address; }
  void set_bindkey(const std::array<uint8_t, 16> &key) { this->key_ = key; }
  bool parse_device(const esp32_ble_tracker::ESPBTDevice &device) override;
  void dump_config() override;
  uint32_t packets() const { return this->packets_; }

 protected:
  LeafObd *parent_{nullptr};
  uint64_t address_{0};
  std::array<uint8_t, 16> key_{};
  uint16_t last_counter_{0xFFFF};
  uint32_t packets_{0};
  bool warned_key_{false};
};

}  // namespace leaf_obd
}  // namespace esphome
#endif
