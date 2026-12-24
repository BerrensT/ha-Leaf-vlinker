#include "leaf_victron.h"

#ifdef USE_LEAF_OBD_VICTRON
#include "leaf_obd.h"
#include "esphome/core/hal.h"
#include "esphome/core/log.h"

#include <aes/esp_aes.h>
#include <algorithm>
#include <cmath>
#include <cstring>
#include <esp_bt.h>

namespace esphome {
namespace leaf_obd {

static const char *const TAG = "leaf_obd.victron";
static constexpr uint16_t VICTRON_ID = 0x02E1;
static constexpr uint8_t PRODUCT_ADVERTISEMENT = 0x10;
static constexpr uint8_t RECORD_BATTERY_MONITOR = 0x02;
static constexpr size_t HEADER = 8;  // 10 len product(2) record counter(2) key0

// while a burst runs the receiver is open all the time (units of 0.625 ms), Wi-Fi still gets its share
static constexpr uint16_t SCAN_INTERVAL = 512, SCAN_WINDOW = 512;
static constexpr uint32_t LISTEN_MS = 4000;      // longest burst, normally the shunt is heard much sooner
static constexpr uint32_t PAUSE_MS = 20000;      // between two bursts while the shunt is in reach
static constexpr uint32_t HOME_CHECK_MS = 5000;   // home Wi-Fi: Home Assistant hears the shunt itself
static constexpr uint32_t PAUSE_MAX_MS = 120000;  // out of reach: 20, 40, 80, 120 s
static constexpr uint8_t RESTART_MISSES = 10;    // nothing heard that often: start the controller afresh
static constexpr uint32_t ANSWER_TIMEOUT_MS = 2000;
static constexpr uint32_t RETRY_MS = 5000;
static constexpr uint8_t MAX_TRIES = 5;

static LeafVictron *instance = nullptr;

// ------------------------------------------------------------- controller
void LeafVictron::setup() {
  instance = this;
  // before the controller starts: the memory of classic Bluetooth goes back to the heap
  esp_bt_controller_mem_release(ESP_BT_MODE_CLASSIC_BT);
  esp_bt_controller_config_t cfg = BT_CONTROLLER_INIT_CONFIG_DEFAULT();
  cfg.mode = ESP_BT_MODE_BLE;
  esp_err_t err = esp_bt_controller_init(&cfg);
  if (err == ESP_OK)
    err = esp_bt_controller_enable(ESP_BT_MODE_BLE);
  static const esp_vhci_host_callback_t CALLBACKS = {[]() {}, LeafVictron::on_hci_};
  if (err == ESP_OK)
    err = esp_vhci_host_register_callback(&CALLBACKS);
  if (err != ESP_OK) {
    ESP_LOGE(TAG, "Bluetooth does not start (%s) - no 12 V values, everything else goes on", esp_err_to_name(err));
    this->status_set_warning();
    return;
  }
#ifdef USE_OTA_STATE_LISTENER
  ota::get_global_ota_callback()->add_global_state_listener(this);
#endif
  this->step_ = RESET;
}

#ifdef USE_OTA_STATE_LISTENER
void LeafVictron::on_ota_global_state(ota::OTAState state, float progress, uint8_t error, ota::OTAComponent *comp) {
  // the main loop stands still during an update: hand the radio to Wi-Fi first
  if (state == ota::OTA_STARTED && this->step_ == LISTENING && esp_vhci_host_check_send_available()) {
    this->step_ = SCAN_OFF;
    this->pause_ms_ = PAUSE_MS;
    this->send_step_(millis());
  }
}
#endif

void LeafVictron::dump_config() {
  ESP_LOGCONFIG(TAG, "Victron SmartShunt (instant readout, listen only): %s", this->step_ == OFF ? "OFF" : "on");
  ESP_LOGCONFIG(TAG, "  Address: %02X:%02X:%02X:%02X:%02X:%02X", (unsigned) (this->address_ >> 40) & 0xFF,
                (unsigned) (this->address_ >> 32) & 0xFF, (unsigned) (this->address_ >> 24) & 0xFF,
                (unsigned) (this->address_ >> 16) & 0xFF, (unsigned) (this->address_ >> 8) & 0xFF,
                (unsigned) this->address_ & 0xFF);  // the bindkey is never logged
}

void LeafVictron::loop() {
  if (this->step_ == OFF)
    return;
  const uint32_t now = millis();
  bool heard = false;
  if (this->slot_full_.load(std::memory_order_acquire)) {
    uint8_t d[SLOT];
    const size_t len = this->slot_len_;
    memcpy(d, this->slot_, len);
    this->slot_full_.store(false, std::memory_order_release);
    heard = this->decode_(d, len);
  }
  if (this->step_ == LISTENING) {
    if (heard) {
      this->misses_ = 0;
      this->pause_ms_ = PAUSE_MS;
    } else if (now - this->listen_since_ > LISTEN_MS) {
      this->pause_ms_ = this->misses_ == 0 ? PAUSE_MS : std::min(this->pause_ms_ * 2, PAUSE_MAX_MS);
      if (this->misses_ < 255)
        this->misses_++;
    } else {
      return;
    }
    this->step_ = SCAN_OFF;
  }
  if (this->waiting_) {
    const uint32_t answer = this->answer_.load();
    if ((answer >> 8) == this->opcode_) {
      this->waiting_ = false;
      if ((answer & 0xFF) != 0) {
        this->failed_("command refused", now);
        return;
      }
      this->step_ = static_cast<Step>(this->step_ + 1);
      if (this->step_ == LISTENING) {
        this->listen_since_ = now;
        this->tries_ = 0;
      } else if (this->step_ == PAUSE) {
        this->wait_until_ = (now + this->pause_ms_) | 1;
      }
    } else if (now - this->sent_at_ > ANSWER_TIMEOUT_MS) {
      this->waiting_ = false;
      this->failed_("no answer", now);
    }
    return;
  }
  if (this->wait_until_ != 0 && (int32_t) (now - this->wait_until_) < 0)
    return;
  this->wait_until_ = 0;
  if (this->step_ == PAUSE) {
    if (this->parent_->in_home_wifi()) {
      // the signal at the parking space is weak: the whole radio time for Wi-Fi
      this->wait_until_ = (now + HOME_CHECK_MS) | 1;
      return;
    }
    const bool afresh = this->misses_ != 0 && this->misses_ % RESTART_MISSES == 0;
    this->step_ = afresh ? RESET : SCAN_ON;
  }
  if (esp_vhci_host_check_send_available())
    this->send_step_(now);
}

void LeafVictron::failed_(const char *why, uint32_t now) {
  ESP_LOGW(TAG, "Bluetooth controller: %s (step %u)", why, (unsigned) this->step_);
  this->step_ = RESET;
  this->wait_until_ = (now + RETRY_MS) | 1;
  if (++this->tries_ >= MAX_TRIES) {
    this->step_ = OFF;
    this->status_set_warning();
  }
}

void LeafVictron::send_step_(uint32_t now) {
  uint8_t p[8] = {0};
  uint8_t n = 0;
  auto u16 = [&](uint16_t v) {
    p[n++] = v & 0xFF;
    p[n++] = v >> 8;
  };
  switch (this->step_) {
    case RESET:
      this->opcode_ = 0x0C03;
      break;
    case EVENT_MASK:
      this->opcode_ = 0x0C01;
      n = 8;
      p[7] = 0x20;  // bit 61: LE meta events (advertising reports), nothing else
      break;
    case ACCEPT_PUBLIC:  // the shunt's address, once as public and once as random address
    case ACCEPT_RANDOM:
      this->opcode_ = 0x2011;
      p[n++] = this->step_ == ACCEPT_RANDOM ? 1 : 0;
      for (int i = 0; i < 6; i++)
        p[n++] = (this->address_ >> (8 * i)) & 0xFF;
      break;
    case SCAN_PARAMS:
      this->opcode_ = 0x200B;
      p[n++] = 0;  // passive: never sends a scan request
      u16(SCAN_INTERVAL);
      u16(SCAN_WINDOW);
      p[n++] = 0;  // own address: public (unused when passive)
      p[n++] = 1;  // only devices on the accept list
      break;
    case SCAN_ON:
    case SCAN_OFF:
      this->opcode_ = 0x200C;
      p[n++] = this->step_ == SCAN_ON ? 1 : 0;
      p[n++] = 0;  // no duplicate filter: the values change, the address does not
      break;
    default:
      return;
  }
  this->cmd_[0] = 0x01;  // H4: command
  this->cmd_[1] = this->opcode_ & 0xFF;
  this->cmd_[2] = this->opcode_ >> 8;
  this->cmd_[3] = n;
  memcpy(this->cmd_ + 4, p, n);
  this->answer_.store(0);
  this->waiting_ = true;
  this->sent_at_ = now;
  esp_vhci_host_send_packet(this->cmd_, 4 + n);
}

int LeafVictron::on_hci_(uint8_t *data, uint16_t len) {
  LeafVictron *self = instance;
  if (self == nullptr || len < 7 || data[0] != 0x04)  // H4: event
    return 0;
  if (data[1] == 0x0E) {  // command complete: len, credits, opcode(2), status
    self->answer_.store((uint32_t) (data[4] | (data[5] << 8)) << 8 | data[6]);
  } else if (data[1] == 0x0F) {  // command status: len, status, credits, opcode(2)
    self->answer_.store((uint32_t) (data[5] | (data[6] << 8)) << 8 | data[3]);
  } else if (data[1] == 0x3E && data[3] == 0x02 && data[4] == 1 && len >= 14) {
    // one advertising report: type, address type, address(6), length, data, RSSI
    const uint8_t *ad = data + 14;
    const size_t ad_len = std::min<size_t>(data[13], len - 14);
    for (size_t i = 0; i + 1 < ad_len && ad[i] != 0 && i + 1 + ad[i] <= ad_len; i += ad[i] + 1) {
      const size_t field = ad[i];  // type + content
      if (ad[i + 1] != 0xFF || field < 4 || (ad[i + 2] | (ad[i + 3] << 8)) != VICTRON_ID)
        continue;
      if (field - 3 <= SLOT && !self->slot_full_.load(std::memory_order_acquire)) {
        memcpy(self->slot_, ad + i + 4, field - 3);
        self->slot_len_ = field - 3;
        self->slot_full_.store(true, std::memory_order_release);
      }
      break;
    }
  }
  return 0;
}

// ---------------------------------------------------------- advertisement
bool LeafVictron::decode_(const uint8_t *d, size_t size) {
  if (size <= HEADER || size > HEADER + 16 || d[0] != PRODUCT_ADVERTISEMENT || d[4] != RECORD_BATTERY_MONITOR)
    return false;
  if (d[7] != this->key_[0]) {
    if (!this->warned_key_)
      ESP_LOGW(TAG, "Bindkey does not fit this shunt");
    this->warned_key_ = true;
    return false;
  }
  const uint16_t counter = d[5] | (d[6] << 8);
  if (this->have_counter_ && counter == this->last_counter_)
    return true;  // same reading again
  this->last_counter_ = counter;
  this->have_counter_ = true;

  // AES-128-CTR, counter block = data counter (little endian) followed by zeros
  uint8_t plain[16] = {0}, nonce[16] = {0}, stream[16] = {0};
  nonce[0] = d[5];
  nonce[1] = d[6];
  size_t off = 0;
  const size_t len = size - HEADER;
  esp_aes_context ctx;
  esp_aes_init(&ctx);
  const bool ok = esp_aes_setkey(&ctx, this->key_.data(), 128) == 0 &&
                  esp_aes_crypt_ctr(&ctx, len, &off, nonce, stream, d + HEADER, plain) == 0;
  esp_aes_free(&ctx);
  if (!ok || len < 15)
    return false;

  // battery monitor record: TTG u16, voltage s16 (10 mV), alarm u16, aux u16,
  // then bit-packed: aux type 2, current 22 (mA, signed), consumed Ah 20 (0.1 Ah), SOC 10 (0.1 %)
  const int16_t raw_v = (int16_t) (plain[2] | (plain[3] << 8));
  uint64_t bits = 0;
  for (int i = 0; i < 8; i++)
    bits |= (uint64_t) plain[8 + i] << (8 * i);
  const uint32_t raw_a = (bits >> 2) & 0x3FFFFF;
  const uint32_t raw_soc = (bits >> 44) & 0x3FF;
  const float volts = raw_v == 0x7FFF ? NAN : raw_v * 0.01f;
  float amps = NAN;
  if (raw_a != 0x1FFFFF) {
    const int32_t a = (raw_a & 0x200000) ? (int32_t) (raw_a | 0xFFC00000u) : (int32_t) raw_a;  // 22-bit sign
    amps = a * 0.001f;
  }
  const float soc = raw_soc == 0x3FF ? NAN : raw_soc * 0.1f;
  if (this->packets_++ == 0)
    ESP_LOGI(TAG, "SmartShunt heard: %.2f V", volts);
  if (this->parent_ != nullptr)
    this->parent_->set_12v(volts, amps, soc);
  ESP_LOGD(TAG, "12 V: %.2f V, %.2f A, %.1f %%", volts, amps, soc);
  return true;
}

}  // namespace leaf_obd
}  // namespace esphome
#endif
