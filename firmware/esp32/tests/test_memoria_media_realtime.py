"""Compile actual patched admission/priority functions with host boundary stubs."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).parents[1]
PROTOCOL = ROOT / 'overlay/files/main/memoria/memoria_protocol.cc'


def function(source: str, signature: str) -> str:
    start = source.index(signature)
    brace = source.index('{', start)
    depth = 1
    end = brace + 1
    while depth:
        depth += (source[end] == '{') - (source[end] == '}')
        end += 1
    return source[start:end]


def run_cpp(tmp_path: Path, source: str) -> str:
    compiler = shutil.which('clang++') or shutil.which('g++')
    assert compiler, 'host compiler required'
    cpp, binary = tmp_path / 'probe.cc', tmp_path / 'probe'
    cpp.write_text(source)
    subprocess.run([compiler, '-std=c++17', '-pthread', '-Wall', '-Wextra',
                    '-Werror', str(cpp), '-o', str(binary)], check=True)
    result = subprocess.run([str(binary)], text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def load_audio_source(tmp_path: Path) -> tuple[str, str]:
    upstream = Path(os.environ.get('MEMORIA_ESP32_UPSTREAM_DIR', ROOT / '.cache/upstream'))
    # Start from locked Git objects, never the generated cache's working files.
    target = tmp_path / 'main/audio'
    target.mkdir(parents=True)
    for name in ('audio_service.cc', 'audio_service.h'):
        content = subprocess.check_output(
            ['git', '-C', str(upstream), 'show', f'HEAD:main/audio/{name}'])
        (target / name).write_bytes(content)
    for patch in sorted((ROOT / 'overlay/patches').glob('*.patch')):
        subprocess.run(['git', 'apply', '--unsafe-paths',
                        '--include=main/audio/audio_service.cc',
                        '--include=main/audio/audio_service.h', str(patch)],
                       cwd=tmp_path, check=True, capture_output=True)
    return (target / 'audio_service.cc').read_text(), (target / 'audio_service.h').read_text()


AUDIO_STUB = r'''
#include <atomic>
#include <condition_variable>
#include <cstdint>
#include <cstdio>
#include <memory>
#include <mutex>
#include <deque>
#include <future>
#include <chrono>
static_assert(MAX_DECODE_PACKETS_IN_QUEUE == 120);
struct AudioStreamPacket { uint32_t generation_id = 1; };
std::promise<void> log_entered, release_log;
std::atomic<bool> logged{false};
#define ESP_LOGW(...) do { logged = true; log_entered.set_value(); release_log.get_future().wait(); } while (0)
struct AudioService {
 enum ServerPacketAdmit { kServerPacketAdmitted, kServerPacketInvalid,
 kServerPacketStopped, kServerPacketGenerationMismatch, kServerPacketQueueFull };
 std::mutex audio_queue_mutex_;
 std::condition_variable audio_queue_cv_;
 std::atomic<bool> service_stopped_{false};
 std::atomic<uint32_t> server_decode_queue_drops_{0};
 uint32_t accepted_server_generation_ = 1;
 bool playback_drained_notified_ = true;
 std::deque<std::unique_ptr<AudioStreamPacket>> audio_decode_queue_;
 ServerPacketAdmit PushServerPacketToDecodeQueue(std::unique_ptr<AudioStreamPacket>);
};
'''


def test_replacement_flush_matches_only_the_immediate_successor_in_the_same_scope(tmp_path: Path) -> None:
    fence = function(PROTOCOL.with_suffix('.h').read_text(), 'struct GenerationFence {')
    run_cpp(tmp_path, '#include <cstdint>\n#include <initializer_list>\n' + fence + r''';
int main() {
 const GenerationFence previous{1, 4, 3, 2}, next{1, 5, 3, 2};
 if (!next.Replaces(previous, 5) || next.Replaces(previous, 4) || previous.Replaces(next, 4)) return 1;
 for (const auto wrong : {GenerationFence{2, 5, 3, 2}, GenerationFence{1, 5, 4, 2},
                          GenerationFence{1, 5, 3, 3}, GenerationFence{1, 6, 3, 2}})
   if (wrong.Replaces(previous, wrong.generation_id)) return 2;
 return GenerationFence{1, 0, 3, 2}.Replaces(GenerationFence{1, UINT32_MAX, 3, 2}, 0);
}
''')


def test_cancel_watermark_waits_for_inflight_dma_only_for_the_revoked_revision(tmp_path: Path) -> None:
    audio, _ = load_audio_source(tmp_path)
    source = AUDIO_STUB.replace(' ServerPacketAdmit PushServerPacket', r'''
 struct Codec {
   bool precise = true;
   uint32_t counter = 0;
   bool HasExactOutputCompletion() const { return precise; }
   uint32_t OutputCompletionCounter() const { return counter; }
 } codec;
 Codec* codec_ = &codec;
 uint32_t playback_generation_ = 4, exact_output_revision_ = 3;
 uint32_t exact_output_generation_ = 1, exact_output_sequence_ = 7, exact_output_target_ = 10;
 uint64_t exact_output_sample_end_ = 3840;
 bool output_in_flight_ = false;
 bool ReadStoppedOutput(uint32_t, uint64_t&, uint32_t&);
 ServerPacketAdmit PushServerPacket''')
    source += function(audio, 'bool AudioService::ReadStoppedOutput(')
    run_cpp(tmp_path, '#define MAX_DECODE_PACKETS_IN_QUEUE 120\n' + source + r'''
int main() {
 AudioService audio;
 uint64_t sample = 11;
 uint32_t sequence = 12;
 const auto began = std::chrono::steady_clock::now();
 if (audio.ReadStoppedOutput(1, sample, sequence) || sample != 11 || sequence != 12) return 3;
 if (std::chrono::steady_clock::now() - began < std::chrono::milliseconds(250)) return 6;
 audio.output_in_flight_ = true;
 auto waiting = std::async(std::launch::async, [&] { return audio.ReadStoppedOutput(1, sample, sequence); });
 if (waiting.wait_for(std::chrono::milliseconds(20)) != std::future_status::timeout) return 7;
 {
   std::lock_guard<std::mutex> lock(audio.audio_queue_mutex_);
   audio.codec.counter = 10;
   audio.output_in_flight_ = false;
 }
 audio.audio_queue_cv_.notify_all();
 if (!waiting.get() || sample != 3840 || sequence != 7) return 4;
 ++audio.playback_generation_;
 if (audio.ReadStoppedOutput(1, sample, sequence)) return 5;
 return 0;
}
''')


def test_v2_drain_rechecks_current_idle_and_terminal_receipts_preserve_exactness(tmp_path: Path) -> None:
    protocol = PROTOCOL.read_text()
    drained = function(protocol, 'void MemoriaProtocol::NotifyPlaybackDrained(')
    v2 = function(drained, 'if (protocol_version_ == kProtocolVersionV2)')
    source = r'''
#include <cstdint>
#include <functional>
struct Protocol {
 int protocol_version_=2, kProtocolVersionV2=2, ended=0;
 bool playback_completion_pending_=true;
 std::function<bool()> is_playback_idle_;
 void MaybeApplyPendingProfile() {}
 void FinalizePlaybackEnded() { ++ended; playback_completion_pending_=false; }
 void Drain() {
''' + v2 + '\n}\n};\n'
    for method, prefix, fence in (('HandleGenerationTerminal', 'stopped', 'stopped_fence'),
                                  ('HandlePlaybackFlushV2', 'flush', 'flushed_fence')):
        body = function(protocol, f'bool MemoriaProtocol::{method}(')
        initial = re.search(rf'bool {prefix}_approximate\s*=[^;]+;', body)[0]
        probe = function(body, 'if (read_stopped_output_ &&')
        source += f'''
bool {method}(unsigned playback_output_frames_, bool playback_output_approximate_, bool confirmed) {{
 struct {{ unsigned generation_id=1; }} {fence};
 uint64_t {prefix}_end=0;
 uint32_t {prefix}_sequence=0;
 std::function<bool(unsigned,uint64_t&,uint32_t&)> read_stopped_output_ =
     [confirmed](unsigned,uint64_t&,uint32_t&) {{ return confirmed; }};
 {initial}
 {probe}
 return {prefix}_approximate;
}}
'''
    run_cpp(tmp_path, source + r'''
int main() {
 Protocol protocol;
 protocol.Drain();
 protocol.is_playback_idle_=[] {return false;};
 protocol.Drain();
 if(protocol.ended || !protocol.playback_completion_pending_) return 1;
 protocol.is_playback_idle_=[] {return true;};
 protocol.Drain(); protocol.Drain();
 if(protocol.ended!=1) return 2;
 for(auto receipt : {HandleGenerationTerminal,HandlePlaybackFlushV2}) {
   if(receipt(0,true,false) || receipt(1,false,false) || !receipt(1,true,false) ||
      receipt(1,true,true)) return 3;
 }
}
''')


def test_queue_admission_never_waits_for_serial(tmp_path: Path) -> None:
    source, header = load_audio_source(tmp_path)
    # Use the target board's actual frame duration and queue limit macros.
    macros = '\n'.join(re.search(rf'^#define {name} .+$', header, re.M)[0]
                       for name in ('OPUS_FRAME_DURATION_MS', 'MAX_DECODE_PACKETS_IN_QUEUE'))
    body = function(source, 'AudioService::ServerPacketAdmit AudioService::PushServerPacketToDecodeQueue(')
    output = run_cpp(tmp_path, macros + '\n' + AUDIO_STUB + body + r'''
int main() {
 AudioService a;
 auto push = [&](uint32_t generation) {
   auto p = std::make_unique<AudioStreamPacket>(); p->generation_id = generation;
   return a.PushServerPacketToDecodeQueue(std::move(p));
 };
 if (a.PushServerPacketToDecodeQueue(nullptr) != AudioService::kServerPacketInvalid ||
     push(0) != AudioService::kServerPacketInvalid ||
     push(2) != AudioService::kServerPacketGenerationMismatch) return 1;
 a.service_stopped_ = true;
 if (push(1) != AudioService::kServerPacketStopped) return 2;
 a.service_stopped_ = false;
 for (int i = 0; i < 120; ++i)
   if (push(1) != AudioService::kServerPacketAdmitted) return 3;
 auto pending = std::async(std::launch::async, [&] { return push(1); });
 bool ready = pending.wait_for(std::chrono::milliseconds(200)) == std::future_status::ready;
 // The logger blocks like a full UART. A second consumer must still get the lock.
 if (!ready && log_entered.get_future().wait_for(std::chrono::seconds(1)) !=
     std::future_status::ready) { release_log.set_value(); return 8; }
 bool lock_available = a.audio_queue_mutex_.try_lock();
 if (lock_available) a.audio_queue_mutex_.unlock();
 release_log.set_value();
 if (pending.get() != AudioService::kServerPacketQueueFull) return 4;
 std::printf("serial_called=%d consumer_lock_available=%d admission_completed=%d depth=%zu drops=%u\n",
    int(logged.load()), int(lock_available), int(ready), a.audio_decode_queue_.size(),
    a.server_decode_queue_drops_.load());
 if (!ready || !lock_available || logged) return 5;
 if (a.audio_decode_queue_.size() != 120 || a.server_decode_queue_drops_ != 1) return 6;
 if (push(2) != AudioService::kServerPacketGenerationMismatch || a.server_decode_queue_drops_ != 1) return 7;
 for (int i = 0; i < 39; ++i)
   if (push(1) != AudioService::kServerPacketQueueFull) return 9;
 if (a.server_decode_queue_drops_ != 40) return 10;
 std::puts("capacity=120 cumulative_drops=40 mismatch/stop/invalid controls passed");
}
''')
    print(output.strip())


def test_full_queue_burst_allows_cancel_and_flush_on_the_same_receive_thread(tmp_path: Path) -> None:
    audio, _ = load_audio_source(tmp_path)
    admit = function(audio, 'AudioService::ServerPacketAdmit AudioService::PushServerPacketToDecodeQueue(')
    callback = function(PROTOCOL.read_text(), 'websocket->OnData(')
    source = '#define MAX_DECODE_PACKETS_IN_QUEUE 120\n' + AUDIO_STUB + admit + r'''
#include <string>
#include <vector>
#define ESP_LOGE(...) ((void)0)
struct Socket { std::function<void(const char*, size_t, bool)> OnData; };
struct Protocol {
 AudioService audio;
 std::atomic<bool> shutting_down_{false};
 std::recursive_mutex playback_state_mutex_;
 std::atomic<int> websocket_attempt_id_{1};
 std::chrono::steady_clock::time_point last_incoming_time_;
 bool error_occurred_ = false;
 int retired = 0, alive = 0;
 std::vector<std::string> controls;
 void ObserveMediaReceiveTask(int, bool) {}
 void RetireTransportAttempt(int) { ++retired; }
 void MarkTransportAlive(int) { ++alive; }
 bool HandleDownlink(const uint8_t*, size_t) {
   return audio.PushServerPacketToDecodeQueue(std::make_unique<AudioStreamPacket>()) ==
          AudioService::kServerPacketQueueFull;
 }
 bool HandleServerText(const char* data, size_t size) {
   controls.emplace_back(data, size);
   return controls.back() != "invalid";
 }
 void Attach(Socket* websocket, int websocket_attempt, bool dedicated_wifi_wss) {
'''
    source += callback.replace("websocket->OnData(", "websocket->OnData = ").replace(
        "[this, websocket,", "[this,"
    ) + r''';
 }
};
int main() {
 Protocol protocol;
 Socket socket;
 protocol.Attach(&socket, 1, true);
 protocol.audio.audio_decode_queue_.resize(120);
 const auto start = std::chrono::steady_clock::now();
 for (int index = 0; index < 150; ++index) socket.OnData("", 0, true);
 socket.OnData("generation.cancelled", 20, false);
 socket.OnData("playback.flush", 14, false);
 if (std::chrono::steady_clock::now() - start >= std::chrono::milliseconds(200)) return 1;
 if (protocol.controls != std::vector<std::string>{"generation.cancelled","playback.flush"} ||
     protocol.error_occurred_ || protocol.retired || protocol.alive != 152 ||
     protocol.audio.server_decode_queue_drops_ != 150) return 2;
 socket.OnData("invalid", 7, false);
 return !(protocol.retired == 1 && protocol.error_occurred_);
}
'''
    run_cpp(tmp_path, source)


def check_receive_priority_fence_and_no_demotion(tmp_path: Path, board: int) -> None:
    body = function(PROTOCOL.read_text(), 'void MemoriaProtocol::ObserveMediaReceiveTask(')
    output = run_cpp(tmp_path, f'#define CONFIG_BOARD_TYPE_MEMORIA_ESP_VOCAT {board}\n' + r'''
#include <atomic>
#include <cstdint>
#include <cstdio>
#include <mutex>
using UBaseType_t = unsigned;
unsigned priority = 1, sets = 0;
unsigned uxTaskPriorityGet(void*) { return priority; }
void vTaskPrioritySet(void*, unsigned next) { priority = next; ++sets; }
struct MemoriaProtocol {
 std::recursive_mutex playback_state_mutex_;
 std::atomic<uint32_t> websocket_attempt_id_{2};
 uint32_t receive_priority_attempt_ = 0;
 unsigned receive_priority_before_ = 0, receive_priority_actual_ = 0;
 bool receive_priority_pending_ = false;
 void ObserveMediaReceiveTask(uint32_t, bool);
};
''' + body + r'''
int main() {
 MemoriaProtocol p;
 p.ObserveMediaReceiveTask(1, true); // retired attempt
 p.ObserveMediaReceiveTask(2, false); // shared/other transport
 if (priority != 1 || sets || p.receive_priority_pending_) return 1;
 p.ObserveMediaReceiveTask(2, true);
#if CONFIG_BOARD_TYPE_MEMORIA_ESP_VOCAT
 if (priority != 4 || sets != 1 || p.receive_priority_actual_ != 4 ||
     p.receive_priority_before_ != 1 || !p.receive_priority_pending_) return 2;
 p.receive_priority_pending_ = false;
 p.ObserveMediaReceiveTask(2, true);
 if (sets != 1 || p.receive_priority_pending_) return 3;
 p.websocket_attempt_id_ = 3;
 priority = 7;
 p.ObserveMediaReceiveTask(2, true);
 if (sets != 1 || p.receive_priority_attempt_ != 2) return 4;
 p.ObserveMediaReceiveTask(3, true);
 if (priority != 7 || sets != 1 || p.receive_priority_actual_ != 7 ||
     p.receive_priority_attempt_ != 3 || !p.receive_priority_pending_) return 5;
#else
 if (priority != 1 || sets || p.receive_priority_pending_) return 6;
#endif
 std::printf("priority fence/high-priority/board controls passed board=%d\n",
             CONFIG_BOARD_TYPE_MEMORIA_ESP_VOCAT);
}
''')
    print(output.strip())


def test_callback_and_owner_wiring() -> None:
    source = PROTOCOL.read_text()
    callback = source[source.index('websocket->OnData('):source.index('websocket->OnPong(')]
    assert callback.index('ObserveMediaReceiveTask(') < callback.index('state_lock(')
    assert callback.index('websocket_attempt !=') < callback.index('HandleDownlink(')
    assert 'dedicated_wifi_wss' in callback
    assert 'Board::GetInstance().GetBoardType() == "wifi"' in source
    assert 'session.websocket_url.rfind("wss://", 0) == 0' in source
    poll = function(source, 'void MemoriaProtocol::PollTransportLiveness()')
    assert poll.index('media receive task attempt=') < poll.index('protocol_version_ ==')


def test_receive_priority_survives_mutex_inheritance(tmp_path: Path) -> None:
    body = function(PROTOCOL.read_text(), 'void MemoriaProtocol::ObserveMediaReceiveTask(').replace(
        'std::recursive_mutex', 'InheritingMutex'
    )
    output = run_cpp(tmp_path, '#define CONFIG_BOARD_TYPE_MEMORIA_ESP_VOCAT 1\n' + r'''
#include <atomic>
#include <cstdint>
#include <cstdio>
#include <mutex>
using UBaseType_t = unsigned;
unsigned base_priority = 1;
bool inherited = false;
unsigned uxTaskPriorityGet(void*) { return inherited ? 7 : base_priority; }
void vTaskPrioritySet(void*, unsigned next) { base_priority = next; }
struct InheritingMutex {
 void lock() { inherited = true; }
 void unlock() { inherited = false; }
};
struct MemoriaProtocol {
 InheritingMutex playback_state_mutex_;
 std::atomic<uint32_t> websocket_attempt_id_{2};
 uint32_t receive_priority_attempt_ = 0;
 unsigned receive_priority_before_ = 0, receive_priority_actual_ = 0;
 bool receive_priority_pending_ = false;
 void ObserveMediaReceiveTask(uint32_t, bool);
};
''' + body + r'''
int main() {
 MemoriaProtocol p;
 p.ObserveMediaReceiveTask(2, true);
 std::printf("priority after state mutex released=%u\n", base_priority);
 return base_priority == 4 ? 0 : 1;
}
''')
    print(output.strip())


def test_receive_priority_target_board(tmp_path: Path) -> None:
    check_receive_priority_fence_and_no_demotion(tmp_path, 1)


def test_receive_priority_other_board(tmp_path: Path) -> None:
    check_receive_priority_fence_and_no_demotion(tmp_path, 0)


if __name__ == '__main__':
    # The IDF build environment intentionally has no pytest dependency.
    with TemporaryDirectory(prefix='memoria-media-realtime-') as directory:
        temporary = Path(directory)
        for check in (test_queue_admission_never_waits_for_serial,
                      test_receive_priority_target_board,
                      test_receive_priority_other_board,
                      test_receive_priority_survives_mutex_inheritance):
            workspace = temporary / check.__name__
            workspace.mkdir()
            check(workspace)
        test_callback_and_owner_wiring()
    print('media realtime host checks passed')
