// Publishes the cameras through the LiveKit C++ SDK (libwebrtc), one EncodedVideoSource per camera.
//
// See "Publisher settings" in README.md for what this copies. No field trials, and takeFeedback()
// is only logged.

#include <arpa/inet.h>
#include <fcntl.h>
#include <netdb.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <sys/socket.h>
#include <unistd.h>

#include <algorithm>
#include <atomic>
#include <cerrno>
#include <chrono>
#include <csignal>
#include <cstdint>
#include <cstring>
#include <fstream>
#include <future>
#include <iostream>
#include <memory>
#include <mutex>
#include <optional>
#include <sstream>
#include <string>
#include <thread>
#include <utility>
#include <variant>
#include <vector>

#include <livekit/encoded_video_source.h>
#include <livekit/livekit.h>

#include "framer.h"

namespace {

using Clock = std::chrono::steady_clock;

constexpr auto kMinBurstFrameInterval = std::chrono::milliseconds(33);
constexpr uint64_t kMaxBitrateBps = 2'000'000;
constexpr double kMaxFramerate = 30.0;

std::atomic<bool> g_running{true};

// One whole line per call, so lines from the camera threads never mix.
std::mutex g_log_mutex;
void Log(const std::string& line) {
  const std::string text = line + '\n';
  const std::lock_guard<std::mutex> lock(g_log_mutex);
  std::cerr.write(text.data(), static_cast<std::streamsize>(text.size()));
  std::cerr.flush();
}

// Measurement only: the frame id of every access unit read from a camera socket, logged before
// it is handed to the SDK.
std::mutex g_inputs_mutex;
std::ofstream g_inputs;

struct Camera {
  std::string name;
  std::string host;
  std::string port;
  int width = 1920;
  int height = 1080;
  std::shared_ptr<livekit::EncodedVideoSource> source;
  std::shared_ptr<livekit::LocalVideoTrack> track;

  // Frames that arrive back to back (connect burst, TCP coalescing) are spaced 33 ms apart;
  // live 10 fps frames go straight through.
  Clock::time_point next_send{};
  int64_t last_timestamp_us = 0;

  void Send(AccessUnit&& unit) {
    std::this_thread::sleep_until(next_send);
    const auto now = Clock::now();
    next_send = now + kMinBurstFrameInterval;
    // Monotonic, and at least 1 ms apart: libwebrtc truncates capture times to milliseconds.
    const int64_t now_us =
        std::chrono::duration_cast<std::chrono::microseconds>(now.time_since_epoch()).count();
    last_timestamp_us = std::max(now_us, last_timestamp_us + 1000);

    livekit::EncodedVideoSource::Frame frame;
    frame.is_keyframe = unit.is_keyframe;
    frame.width = static_cast<uint32_t>(width);
    frame.height = static_cast<uint32_t>(height);
    frame.timestamp_us = last_timestamp_us;
    if (unit.user_timestamp_us || unit.frame_id) {
      livekit::VideoFrameMetadata metadata;
      metadata.user_timestamp_us = unit.user_timestamp_us;
      metadata.frame_id = unit.frame_id;
      frame.metadata = metadata;
    }
    frame.data = std::move(unit.data);
    try {
      if (!source->captureFrame(frame)) { Log(name + ": captureFrame refused"); }
    } catch (const std::exception& e) {
      Log(name + ": captureFrame failed: " + e.what());
    }
  }
};

// Non-blocking connect with a 1 s timeout, 1 MiB receive buffer, TCP_NODELAY. The reader then
// polls every 200 ms and drains the socket on each wake-up.
int Connect(const Camera& camera) {
  addrinfo hints{};
  hints.ai_family = AF_INET;
  hints.ai_socktype = SOCK_STREAM;
  addrinfo* result = nullptr;
  if (getaddrinfo(camera.host.c_str(), camera.port.c_str(), &hints, &result) != 0 ||
      result == nullptr) {
    return -1;
  }
  const int fd = socket(result->ai_family, result->ai_socktype, 0);
  if (fd < 0) {
    freeaddrinfo(result);
    return -1;
  }
  const int buffer = 1024 * 1024;
  setsockopt(fd, SOL_SOCKET, SO_RCVBUF, &buffer, sizeof(buffer));
  fcntl(fd, F_SETFL, fcntl(fd, F_GETFL, 0) | O_NONBLOCK);
  int rc = connect(fd, result->ai_addr, result->ai_addrlen);
  freeaddrinfo(result);
  if (rc < 0 && errno == EINPROGRESS) {
    pollfd pfd{fd, POLLOUT, 0};
    rc = poll(&pfd, 1, 1000);
    if (rc == 1) {
      int error = 0;
      socklen_t len = sizeof(error);
      getsockopt(fd, SOL_SOCKET, SO_ERROR, &error, &len);
      rc = error == 0 ? 0 : -1;
    } else {
      rc = -1;
    }
  }
  if (rc < 0) {
    close(fd);
    return -1;
  }
  const int on = 1;
  setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &on, sizeof(on));
  return fd;
}

void ReadCamera(Camera& camera) {
  std::vector<uint8_t> buffer(64 * 1024);
  const auto on_unit = [&](AccessUnit&& unit) {
    if (unit.frame_id) {
      const auto now = std::chrono::duration_cast<std::chrono::microseconds>(
                           std::chrono::system_clock::now().time_since_epoch())
                           .count();
      const std::lock_guard<std::mutex> lock(g_inputs_mutex);
      g_inputs << camera.name << ',' << *unit.frame_id << ',' << now << '\n';
    }
    camera.Send(std::move(unit));
  };
  const std::string address = camera.host + ':' + camera.port;
  while (g_running) {
    const int fd = Connect(camera);
    if (fd < 0) {
      std::this_thread::sleep_for(std::chrono::milliseconds(250));
      continue;
    }
    Log(camera.name + ": connected to " + address);
    Framer framer;
    while (g_running) {
      pollfd pfd{fd, POLLIN, 0};
      const int ready = poll(&pfd, 1, 200);
      if (ready < 0 && errno != EINTR) { break; }
      if (ready <= 0) { continue; }
      bool stream_ok = true;
      while (g_running) {
        const ssize_t n = recv(fd, buffer.data(), buffer.size(), 0);
        if (n == 0) {
          stream_ok = false;
          break;
        }
        if (n < 0) {
          if (errno == EAGAIN || errno == EWOULDBLOCK) { break; }
          if (errno == EINTR) { continue; }
          stream_ok = false;
          break;
        }
        framer.Push(buffer.data(), static_cast<size_t>(n), on_unit);
      }
      if (!stream_ok) { break; }
    }
    close(fd);
    Log(camera.name + ": connection to " + address + " closed");
    if (g_running) { std::this_thread::sleep_for(std::chrono::milliseconds(250)); }
  }
}

void Publish(livekit::Room& room, Camera& camera) {
  const auto codec = livekit::VideoCodec::H265;
  camera.source =
      std::make_shared<livekit::EncodedVideoSource>(codec, camera.width, camera.height);
  camera.track = livekit::LocalVideoTrack::createLocalVideoTrack(camera.name, camera.source);

  livekit::TrackPublishOptions options;
  options.video_codec = codec;
  options.video_encoder = livekit::VideoEncoderBackend::PreEncoded;
  options.simulcast = false;
  options.source = livekit::TrackSource::SOURCE_CAMERA;
  options.video_encoding = livekit::VideoEncodingOptions{kMaxBitrateBps, kMaxFramerate};
  options.degradation_preference =
      livekit::DegradationPreference::MaintainFramerateAndResolution;
  livekit::FrameMetadataFeatures features;
  features.user_timestamp = true;
  features.frame_id = true;
  options.frame_metadata_features = features;
  room.localParticipant().lock()->publishTrack(camera.track, options);
}

// Polls stats and feedback every 2 s. Output only: nothing here feeds back into the send path.
void PollStats(livekit::Room& room, std::vector<Camera>& cameras, const std::string& path) {
  std::ofstream out(path);
  out << "time_us,camera,available_bps,rtt_s,frames_sent,packet_send_delay_s,"
         "keyframe_requested,target_bps\n";
  while (g_running) {
    for (int i = 0; i < 20 && g_running; ++i) {
      std::this_thread::sleep_for(std::chrono::milliseconds(100));
    }
    const auto now = std::chrono::duration_cast<std::chrono::microseconds>(
                         std::chrono::system_clock::now().time_since_epoch())
                         .count();
    try {
      const auto session = room.getStats().get();
      for (const auto& item : session.publisher_stats) {
        if (const auto* pair = std::get_if<livekit::RtcCandidatePairStats>(&item.stats)) {
          // Skips the idle publisher-less pairs, which report 0.
          if (pair->candidate_pair.available_outgoing_bitrate <= 0) { continue; }
          out << now << ",," << pair->candidate_pair.available_outgoing_bitrate << ','
              << pair->candidate_pair.current_round_trip_time << ",,,,\n";
        } else if (const auto* rtp = std::get_if<livekit::RtcOutboundRtpStats>(&item.stats)) {
          out << now << ",mid" << rtp->outbound.mid << ",,," << rtp->outbound.frames_sent << ','
              << rtp->outbound.total_packet_send_delay << ",,\n";
        }
      }
      for (auto& camera : cameras) {
        const auto feedback = camera.source->takeFeedback();
        out << now << ',' << camera.name << ",,,,," << feedback.keyframe_requested << ',';
        if (feedback.rate_control) { out << feedback.rate_control->target_bitrate_bps; }
        out << '\n';
      }
      out.flush();
    } catch (const std::exception& e) {
      Log(std::string("stats: ") + e.what());
    }
  }
}

}  // namespace

// Usage: cpp_publisher <url> <token> <stats csv> <inputs csv> <name=host:port:WxH> ...
int main(int argc, char** argv) {
  if (argc < 6) {
    std::cerr << "usage: cpp_publisher <url> <token> <stats csv> <inputs csv> "
                 "<name=host:port:WxH> ...\n";
    return 2;
  }
  g_inputs.open(argv[4]);
  g_inputs << "camera,frame_id,read_us\n";
  std::signal(SIGINT, [](int) { g_running = false; });
  std::signal(SIGTERM, [](int) { g_running = false; });

  std::vector<Camera> cameras(static_cast<size_t>(argc - 5));
  for (int i = 5; i < argc; ++i) {
    std::istringstream spec(argv[i]);
    Camera& camera = cameras[static_cast<size_t>(i - 5)];
    std::string size;
    std::getline(spec, camera.name, '=');
    std::getline(spec, camera.host, ':');
    std::getline(spec, camera.port, ':');
    spec >> camera.width;
    spec.ignore();
    spec >> camera.height;
  }

  livekit::initialize(livekit::LogLevel::Warn);
  {
    livekit::Room room;
    livekit::RoomOptions options;
    options.auto_subscribe = false;
    options.single_peer_connection = false;
    if (!room.connect(argv[1], argv[2], options)) {
      Log("connect failed");
      return 1;
    }

    // Publish every track concurrently first, then open the camera sockets.
    std::vector<std::future<void>> published;
    for (auto& camera : cameras) {
      published.push_back(std::async(std::launch::async, [&] { Publish(room, camera); }));
    }
    for (auto& item : published) { item.get(); }
    Log("published " + std::to_string(cameras.size()) + " cameras");

    std::vector<std::thread> threads;
    for (auto& camera : cameras) { threads.emplace_back([&camera] { ReadCamera(camera); }); }
    threads.emplace_back([&] { PollStats(room, cameras, argv[3]); });
    for (auto& thread : threads) { thread.join(); }
    cameras.clear();
  }
  livekit::shutdown();
  {
    const std::lock_guard<std::mutex> lock(g_inputs_mutex);
    g_inputs.close();
  }
  return 0;
}
