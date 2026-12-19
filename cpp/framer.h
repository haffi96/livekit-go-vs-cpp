// Splits a camera's length-prefixed (hev1) H.265 byte stream into Annex-B access units.
//
// An access unit is emitted as soon as its slice arrives (the camera encodes one slice per
// picture), the suffix SEI that follows it is dropped, and everything before the first keyframe
// is dropped.
#pragma once

#include <algorithm>
#include <cstddef>
#include <cstdint>
#include <iterator>
#include <optional>
#include <utility>
#include <vector>

struct AccessUnit {
  std::vector<uint8_t> data;  // Annex-B
  bool is_keyframe = false;
  std::optional<uint64_t> user_timestamp_us;
  std::optional<uint32_t> frame_id;
};

// Reads the LKTS capture timestamp and frame id out of the camera's prefix SEI.
inline void ParseSei(const uint8_t* nal, size_t size, AccessUnit& unit) {
  constexpr uint8_t kSeiUuid[16] = {0x3f, 0xa8, 0x5f, 0x64, 0x57, 0x17, 0x45, 0x62,
                                    0xb3, 0xfc, 0x2c, 0x96, 0x3f, 0x66, 0xaf, 0xa6};
  const auto* uuid = std::search(nal, nal + size, std::begin(kSeiUuid), std::end(kSeiUuid));
  const auto* pos = uuid + sizeof(kSeiUuid);
  if (uuid == nal + size || pos + 16 > nal + size) { return; }
  const auto read = [](const uint8_t* p, int n) {
    uint64_t value = 0;
    for (int i = 0; i < n; ++i) { value = (value << 8U) | static_cast<uint8_t>(~p[i]); }
    return value;
  };
  unit.user_timestamp_us = read(pos + 2, 8);
  unit.frame_id = static_cast<uint32_t>(read(pos + 12, 4));
}

class Framer {
 public:
  template <typename Callback>
  void Push(const uint8_t* data, size_t size, Callback&& on_unit) {
    buffer_.insert(buffer_.end(), data, data + size);
    size_t pos = 0;
    while (buffer_.size() - pos >= 4) {
      const uint8_t* p = buffer_.data() + pos;
      const size_t nal_size = (size_t{p[0]} << 24U) | (size_t{p[1]} << 16U) |
                              (size_t{p[2]} << 8U) | size_t{p[3]};
      if (buffer_.size() - pos - 4 < nal_size) { break; }
      pos += 4 + nal_size;
      const uint8_t* nal = p + 4;
      const int type = (nal[0] >> 1U) & 0x3F;
      if (type == 40) { continue; }
      constexpr uint8_t kStartCode[4] = {0, 0, 0, 1};
      unit_.data.insert(unit_.data.end(), std::begin(kStartCode), std::end(kStartCode));
      unit_.data.insert(unit_.data.end(), nal, nal + nal_size);
      if (type == 39) { ParseSei(nal, nal_size, unit_); }
      if (type > 31) { continue; }
      unit_.is_keyframe = type >= 16 && type <= 21;
      seen_keyframe_ = seen_keyframe_ || unit_.is_keyframe;
      if (seen_keyframe_) { on_unit(std::move(unit_)); }
      unit_ = AccessUnit{};
    }
    buffer_.erase(buffer_.begin(), buffer_.begin() + static_cast<std::ptrdiff_t>(pos));
  }

 private:
  std::vector<uint8_t> buffer_;
  AccessUnit unit_;
  bool seen_keyframe_ = false;
};
