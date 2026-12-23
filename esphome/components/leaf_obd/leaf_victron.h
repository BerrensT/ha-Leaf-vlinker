#pragma once

#include "esphome/core/defines.h"

#ifdef USE_LEAF_OBD_VICTRON
#include <array>
#include <atomic>

#include "esphome/core/component.h"
#ifdef USE_OTA_STATE_LISTENER
#include "esphome/components/ota/ota_backend.h"
#endif

namespace esphome {
namespace leaf_obd {

class LeafObd;

/// Victron SmartShunt "instant readout" (BLE advertisements, AES-CTR with the bindkey).
/// Only listens - it never connects to the shunt. Hands voltage, current and state of charge
/// to the logger, which sends them with every cycle record (key "v").
///
/// Talks to the Bluetooth controller directly (VHCI, six commands) instead of using the Bluedroid
/// host stack: that saves about 230 kB of flash and some 50 kB of RAM. The controller itself drops
/// every advertisement that is not from this shunt (filter accept list).
///
/// Listens in short bursts: until the shunt was heard once, a few seconds at most, then the radio
/// belongs to Wi-Fi alone until the next burst. Listening all the time made Wi-Fi miss the beacons
/// of the access point, answers then took up to ten seconds.
class LeafVictron : public Component
#ifdef USE_OTA_STATE_LISTENER
    ,
                    public ota::OTAGlobalStateListener
#endif
{
 public:
  void set_parent(LeafObd *parent) { this->parent_ = parent; }
  void set_address(uint64_t address) { this->address_ = address; }
  void set_bindkey(const std::array<uint8_t, 16> &key) { this->key_ = key; }
  void setup() override;
  void loop() override;
  void dump_config() override;
  float get_setup_priority() const override { return setup_priority::BLUETOOTH; }
  uint32_t packets() const { return this->packets_; }
#ifdef USE_OTA_STATE_LISTENER
  void on_ota_global_state(ota::OTAState state, float progress, uint8_t error, ota::OTAComponent *comp) override;
#endif

 protected:
  enum Step : uint8_t {
    RESET,
    EVENT_MASK,
    ACCEPT_PUBLIC,
    ACCEPT_RANDOM,
    SCAN_PARAMS,
    SCAN_ON,
    LISTENING,
    SCAN_OFF,
    PAUSE,
    OFF
  };

  static int on_hci_(uint8_t *data, uint16_t len);  // runs in the controller task
  void send_step_(uint32_t now);
  void failed_(const char *why, uint32_t now);
  bool decode_(const uint8_t *d, size_t len);  // true: a reading of this shunt

  LeafObd *parent_{nullptr};
  uint64_t address_{0};
  std::array<uint8_t, 16> key_{};
  uint16_t last_counter_{0};
  bool have_counter_{false};
  bool warned_key_{false};
  uint32_t packets_{0};

  // command sequence (main loop); the answers come from the controller task
  Step step_{OFF};
  bool waiting_{false};
  uint8_t tries_{0};
  uint16_t opcode_{0};
  uint32_t sent_at_{0};
  uint32_t wait_until_{0};
  uint32_t listen_since_{0};
  uint32_t pause_ms_{0};
  uint8_t misses_{0};  // bursts in a row without the shunt
  uint8_t cmd_[16];
  std::atomic<uint32_t> answer_{0};  // opcode << 8 | status, 0 = none

  // one advertisement: written by the controller task while slot_full_ is false, read by the main loop
  static constexpr size_t SLOT = 28;
  uint8_t slot_[SLOT];
  uint8_t slot_len_{0};
  std::atomic<bool> slot_full_{false};
};

}  // namespace leaf_obd
}  // namespace esphome
#endif
