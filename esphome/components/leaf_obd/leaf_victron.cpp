#include "leaf_victron.h"

#ifdef USE_LEAF_OBD_VICTRON
#include "leaf_obd.h"
#include "esphome/core/log.h"

#include <aes/esp_aes.h>
#include <cmath>
#include <cstring>

namespace esphome {
namespace leaf_obd {

static const char *const TAG = "leaf_obd.victron";
static constexpr uint16_t VICTRON_ID = 0x02E1;
static constexpr uint8_t PRODUCT_ADVERTISEMENT = 0x10;
static constexpr uint8_t RECORD_BATTERY_MONITOR = 0x02;
static constexpr size_t HEADER = 8;  // 10 len product(2) record counter(2) key0

void LeafVictron::dump_config() {
  ESP_LOGCONFIG(TAG, "Victron SmartShunt (instant readout, listen only)");
  ESP_LOGCONFIG(TAG, "  Address: %02X:%02X:%02X:%02X:%02X:%02X", (unsigned) (this->address_ >> 40) & 0xFF,
                (unsigned) (this->address_ >> 32) & 0xFF, (unsigned) (this->address_ >> 24) & 0xFF,
                (unsigned) (this->address_ >> 16) & 0xFF, (unsigned) (this->address_ >> 8) & 0xFF,
                (unsigned) this->address_ & 0xFF);  // the bindkey is never logged
}

bool LeafVictron::parse_device(const esp32_ble_tracker::ESPBTDevice &device) {
  if (device.address_uint64() != this->address_)
    return false;
  for (const auto &md : device.get_manufacturer_datas()) {
    if (md.uuid != esp32_ble_tracker::ESPBTUUID::from_uint16(VICTRON_ID))
      continue;
    const auto &d = md.data;
    if (d.size() <= HEADER || d.size() > HEADER + 16 || d[0] != PRODUCT_ADVERTISEMENT ||
        d[4] != RECORD_BATTERY_MONITOR)
      continue;
    if (d[7] != this->key_[0]) {
      if (!this->warned_key_)
        ESP_LOGW(TAG, "Bindkey does not fit this shunt");
      this->warned_key_ = true;
      return false;
    }
    const uint16_t counter = d[5] | (d[6] << 8);
    if (counter == this->last_counter_)
      return true;  // same reading again
    this->last_counter_ = counter;

    // AES-128-CTR, counter block = data counter (little endian) followed by zeros
    uint8_t plain[16] = {0}, nonce[16] = {0}, stream[16] = {0};
    nonce[0] = d[5];
    nonce[1] = d[6];
    size_t off = 0;
    const size_t len = d.size() - HEADER;
    esp_aes_context ctx;
    esp_aes_init(&ctx);
    bool ok = esp_aes_setkey(&ctx, this->key_.data(), 128) == 0 &&
              esp_aes_crypt_ctr(&ctx, len, &off, nonce, stream, d.data() + HEADER, plain) == 0;
    esp_aes_free(&ctx);
    if (!ok || len < 15)
      return true;

    // battery monitor record: TTG u16, voltage s16 (10 mV), alarm u16, aux u16,
    // then bit-packed: aux type 2, current 22 (mA, signed), consumed Ah 20 (0.1 Ah), SOC 10 (0.1 %)
    const int16_t raw_v = (int16_t) (plain[2] | (plain[3] << 8));
    uint64_t bits = 0;
    for (int i = 0; i < 8; i++)
      bits |= (uint64_t) plain[8 + i] << (8 * i);
    uint32_t raw_a = (bits >> 2) & 0x3FFFFF;
    const uint32_t raw_soc = (bits >> 44) & 0x3FF;
    const float volts = raw_v == 0x7FFF ? NAN : raw_v * 0.01f;
    float amps = NAN;
    if (raw_a != 0x1FFFFF) {
      int32_t a = (raw_a & 0x200000) ? (int32_t) (raw_a | 0xFFC00000u) : (int32_t) raw_a;  // 22-bit sign
      amps = a * 0.001f;
    }
    const float soc = raw_soc == 0x3FF ? NAN : raw_soc * 0.1f;
    this->packets_++;
    if (this->parent_ != nullptr) {
      if (std::isfinite(volts))
        this->parent_->set_12v_voltage(volts);
      if (std::isfinite(amps))
        this->parent_->set_12v_current(amps);
      if (std::isfinite(soc))
        this->parent_->set_12v_soc(soc);
    }
    ESP_LOGD(TAG, "12 V: %.2f V, %.2f A, %.1f %%", volts, amps, soc);
    return true;
  }
  return false;
}

}  // namespace leaf_obd
}  // namespace esphome
#endif
