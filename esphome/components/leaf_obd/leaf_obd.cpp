#include "leaf_obd.h"

#include "esphome/core/log.h"
#include "esphome/core/hal.h"
#include "esphome/core/helpers.h"

#include <algorithm>
#include <cstdarg>
#include <cstdio>
#include <cstring>

namespace esphome {
namespace leaf_obd {

static const char *const TAG = "leaf_obd";

static constexpr uint32_t REPLY_TIMEOUT_MS = 250;  // per frame

// Same requests as the vLinker path of the integration (read-only services 21/22/19/18 only).
// every: 1 = each cycle, 5 = every 5th cycle, 60 = every 60th cycle, 0 = full read-out only
static const Request REQUESTS[] = {
    // car state first
    {0x797, 0x79A, "221304", 1},  // power switch
    {0x797, 0x79A, "22114E", 1},  // charge mode
    {0x797, 0x79A, "221234", 1},  // plug state
    {0x79B, 0x7BB, "2101", 1},    // battery: SOC, Ah, Hx, V, A, 12 V, isolation
    {0x79B, 0x7BB, "2103", 1},    // min/max cell voltage
    {0x797, 0x79A, "221183", 1},  // 12 V current
    {0x743, 0x763, "220E01", 1},  // odometer
    {0x797, 0x79A, "221236", 1},  // OBC power
    {0x797, 0x79A, "221156", 1},  // gear
    {0x797, 0x79A, "22121A", 1},  // speed
    {0x797, 0x79A, "221146", 1},  // motor power
    {0x797, 0x79A, "221255", 1},  // motor rpm
    {0x797, 0x79A, "221152", 1},  // aux power
    {0x797, 0x79A, "221151", 1},  // climate power
    {0x797, 0x79A, "221248", 1},  // HV current (VCM)
    {0x797, 0x79A, "221254", 1},  // motor torque
    {0x740, 0x760, "221115", 1},  // accelerator pedal (READY only)
    {0x740, 0x760, "221208", 1},  // steering angle
    {0x740, 0x760, "221209", 1},  // brake pressure
    // heavy
    {0x79B, 0x7BB, "2102", 5},    // 96 cells
    {0x79B, 0x7BB, "2104", 5},    // temperatures
    {0x79B, 0x7BB, "2106", 5},    // balancing shunts
    {0x797, 0x79A, "22115D", 5},  // ambient
    {0x797, 0x79A, "221261", 5},
    {0x797, 0x79A, "221262", 5},
    {0x797, 0x79A, "221103", 5},
    {0x797, 0x79A, "221106", 5},
    {0x797, 0x79A, "22110F", 5},
    {0x797, 0x79A, "221318", 5},
    {0x797, 0x79A, "22131A", 5},
    {0x743, 0x763, "220E25", 5},  // tyre pressures (sensors only send while driving)
    {0x743, 0x763, "220E26", 5},
    {0x743, 0x763, "220E27", 5},
    {0x743, 0x763, "220E28", 5},
    {0x743, 0x763, "220E2E", 5},  // range on the dash
    {0x743, 0x763, "220E2D", 5},  // SOC on the dash
    {0x744, 0x764, "2110", 5},    // climate: cabin, evaporator, compressor
    {0x784, 0x78C, "221121", 5},  // motor temperature
    {0x784, 0x78C, "221225", 5},  // inverter torque
    {0x797, 0x79A, "221128", 5},  // requested torque
    {0x740, 0x760, "221102", 5},  // wheel speeds
    {0x740, 0x760, "221103", 5},
    {0x740, 0x760, "221104", 5},
    {0x740, 0x760, "221105", 5},
    {0x745, 0x765, "2109", 5},    // stalk switches (lights, wipers)
    // rare
    {0x79B, 0x7BB, "2161", 60},   // SOH
    {0x797, 0x79A, "221203", 60}, // QC count
    {0x797, 0x79A, "221205", 60}, // AC count
    {0x797, 0x79A, "2181", 60},   // VIN
    {0x79B, 0x7BB, "2162", 60},   // lifetime counters and histograms
    {0x79B, 0x7BB, "210C", 60},   // LBC counter
    {0x79B, 0x7BB, "2183", 60},   // battery part number
    {0x79B, 0x7BB, "2184", 60},   // battery serial number
};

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

static void hex_append(std::string &out, const uint8_t *d, size_t n) {
  static const char *H = "0123456789ABCDEF";
  for (size_t i = 0; i < n; i++) {
    out.push_back(H[d[i] >> 4]);
    out.push_back(H[d[i] & 0x0F]);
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

// ------------------------------------------------------------------ setup
void LeafObd::setup() {
  if (scan_list.empty()) {
    for (auto &e : ECUS)
      for (auto *r : SCAN_REQUESTS)
        scan_list.push_back({e[0], e[1], r, 0});
  }
  this->bus_->add_frame_callback([this](const canbus::CanFrame &frame) { this->on_frame_(frame); });
  this->storage_init_();
}

void LeafObd::dump_config() {
  ESP_LOGCONFIG(TAG, "Leaf OBD logger (read-only)");
  ESP_LOGCONFIG(TAG, "  Interval: %u ms", (unsigned) this->interval_);
  if (this->part_ != nullptr) {
    ESP_LOGCONFIG(TAG, "  Log partition '%s': %u kB, %u records pending", this->partition_name_.c_str(),
                  (unsigned) (this->part_->size / 1024), (unsigned) this->pending_);
  } else {
    ESP_LOGE(TAG, "  Log partition '%s' not found – records are not buffered!", this->partition_name_.c_str());
  }
}

// ------------------------------------------------------------------- loop
void LeafObd::loop() {
  uint32_t now = millis();
  if (this->active_ != nullptr) {
    if (this->rx_done_ || this->rx_failed_) {
      this->finish_request_(this->rx_done_);
    } else if (now - this->sent_at_ > REPLY_TIMEOUT_MS) {
      this->finish_request_(false);  // no answer
    }
  } else if (this->cycle_running_) {
    this->next_request_();
  } else if (this->cycle_ == 0 || now - this->last_cycle_start_ >= this->interval_) {
    // give the car 5 s after power-on before the first request
    if (now > 5000)
      this->start_cycle_(now);
  }
}

void LeafObd::start_cycle_(uint32_t now) {
  this->last_cycle_start_ = now;
  this->cycle_++;
  this->queue_.clear();
  this->queue_pos_ = 0;
  this->scan_cycle_ = this->scan_requested_;
  this->scan_requested_ = false;
  this->silent_.clear();
  uint32_t c = this->cycle_ - 1;
  for (auto &r : REQUESTS) {
    if (r.every == 1 || (r.every > 1 && c % r.every == 0))
      this->queue_.push_back(&r);
  }
  if (this->scan_cycle_) {
    for (auto &r : scan_list)
      this->queue_.push_back(&r);
  }
  uint32_t ts = 0;
  if (this->clock_ != nullptr) {
    auto t = this->clock_->now();
    if (t.is_valid())
      ts = t.timestamp;
  }
  this->record_ = fmt("{\"s\":%u,\"t\":%u,\"c\":%u,\"k\":\"%s\",\"r\":{", (unsigned) this->seq_,
                              (unsigned) ts, (unsigned) this->cycle_, this->scan_cycle_ ? "scan" : "zyklus");
  this->record_has_values_ = false;
  this->cycle_running_ = true;
}

void LeafObd::next_request_() {
  if (this->queue_pos_ >= this->queue_.size()) {
    this->cycle_running_ = false;
    this->record_ += "}";
    if ((this->cycle_ - 1) % BROADCAST_EVERY == 0 && !this->seen_.empty()) {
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
    } else {
      ESP_LOGD(TAG, "Cycle %u: no answers (car off?)", (unsigned) this->cycle_);
    }
    this->record_.clear();
    return;
  }
  const Request *req = this->queue_[this->queue_pos_++];
  for (uint16_t tx : this->silent_) {
    if (tx == req->tx)
      return;  // unit did not answer earlier in this cycle (e.g. ABS with the car not in READY)
  }
  this->send_request_(*req);
}

// ---------------------------------------------------------------- ISO-TP
void LeafObd::send_request_(const Request &req) {
  uint8_t data[8] = {0};
  uint8_t payload[7];
  size_t n = hex_to_bytes(req.hex, payload, sizeof(payload));
  data[0] = n;
  memcpy(data + 1, payload, n);
  this->active_ = &req;
  this->rx_buf_.clear();
  this->rx_expected_ = 0;
  this->rx_seq_ = 0;
  this->rx_done_ = false;
  this->rx_failed_ = false;
  this->sent_at_ = millis();
  this->bus_->send_data(req.tx, false, false, data, sizeof(data));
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
      return;  // response pending – keep waiting
    this->rx_buf_.assign(d + 1, d + 1 + n);
    this->rx_done_ = true;
  } else if (pci == 1) {  // first frame
    this->rx_expected_ = ((d[0] & 0x0F) << 8) | d[1];
    this->rx_buf_.assign(d + 2, d + len);
    this->rx_seq_ = 1;
    uint8_t fc[8] = {0x30, 0x00, 0x00, 0, 0, 0, 0, 0};  // continue, no block limit, no gap
    this->bus_->send_data(req->tx, false, false, fc, sizeof(fc));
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
  this->active_ = nullptr;
  if (!ok && req != nullptr && this->rx_buf_.empty() && this->rx_expected_ == 0)
    this->silent_.push_back(req->tx);
  if (!ok || req == nullptr || this->rx_buf_.empty())
    return;
  // keep each record inside one flash sector: close it and continue in a new one
  if (this->record_.size() + this->rx_buf_.size() * 2 + 24 > 3800 && this->record_has_values_) {
    this->record_ += "}}";
    this->storage_append_(this->record_);
    uint32_t ts = 0;
    if (this->clock_ != nullptr && this->clock_->now().is_valid())
      ts = this->clock_->now().timestamp;
    this->record_ = fmt("{\"s\":%u,\"t\":%u,\"c\":%u,\"k\":\"%s\",\"r\":{", (unsigned) this->seq_,
                                (unsigned) ts, (unsigned) this->cycle_, this->scan_cycle_ ? "scan" : "zyklus");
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
    if (this->sector_of_(this->scan_pos_) == sec && this->scan_pos_ != this->head_)
      this->scan_pos_ = ((sec + 1) * SECTOR) % this->part_->size;
    esp_partition_erase_range(this->part_, sec * SECTOR, SECTOR);
  }
  std::vector<uint8_t> buf(total, 0xFF);
  buf[0] = MAGIC;
  buf[1] = 0xFF;
  buf[2] = payload.size() & 0xFF;
  buf[3] = payload.size() >> 8;
  for (int i = 0; i < 4; i++)
    buf[4 + i] = (this->seq_ >> (8 * i)) & 0xFF;
  memcpy(buf.data() + 8, payload.data(), payload.size());
  if (esp_partition_write(this->part_, this->head_, buf.data(), total) != ESP_OK)
    return false;
  if (this->pending_ == 0)
    this->scan_pos_ = this->head_;
  this->head_ = (this->head_ + total) % this->part_->size;
  this->seq_++;
  this->pending_++;
  return true;
}

bool LeafObd::load_next() {
  // Oldest unpublished record into current_; the YAML sends it as a Home Assistant event.
  if (this->part_ == nullptr)
    return false;
  uint8_t hdr[8];
  for (int guard = 0; guard < 64 && this->pending_ > 0 && this->scan_pos_ != this->head_; guard++) {
    uint32_t off = this->scan_pos_;
    uint32_t sec_end = (this->sector_of_(off) + 1) * SECTOR;
    if (off + 8 > sec_end || esp_partition_read(this->part_, off, hdr, 8) != ESP_OK || hdr[0] != MAGIC) {
      this->scan_pos_ = sec_end % this->part_->size;  // rest of sector empty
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
      return true;
    }
    this->scan_pos_ = next >= this->part_->size ? 0 : next;
  }
  return false;
}

void LeafObd::mark_sent() {
  if (!this->has_current_)
    return;
  uint8_t flag = 0x7F;
  esp_partition_write(this->part_, this->current_off_ + 1, &flag, 1);
  if (this->pending_ > 0)
    this->pending_--;
  this->scan_pos_ = this->current_next_;
  this->has_current_ = false;
}

}  // namespace leaf_obd
}  // namespace esphome
