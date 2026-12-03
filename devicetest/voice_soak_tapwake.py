#!/usr/bin/env python3
"""Conversation soak driver: the Mac speaker plays the user, the robot answers.

One serial connection is held for the whole run. Device state comes from the serial `StateMachine`
lines; the production bridge and edge logs are followed over ssh for the post-run analysis. Nothing
here touches the device, its configuration or production data: it only talks to the robot through the room.

    # 1. the user's lines in production Doubao voices (macOS `say` is a poor stand-in for a child, and on the
    #    test Mac only the Tingting voice produces audio at all: Flo/Sandy/Shelley write empty files)
    python scripts/voice_soak_bank.py items --scenario scripts/voice_soak_scenarios/child.json --out items.json
    python scripts/voice_soak_bank.py render items.json --out outputs/voice-bank
    # 2. the resident serial logger (the ONLY process that may open the robot's USB port)
    uv run --no-project --with pyserial python scripts/voice_soak_serial_logger.py outputs/serial/robot.log
    # 3. the run
    uv run --no-project --with pyserial python scripts/voice_soak.py \
        --scenario scripts/voice_soak_scenarios/child.json --bank outputs/voice-bank \
        --serial-log outputs/serial/robot.log \
        --out outputs/acceptance/run-<stamp>-soak [--duration-min 35] [--volume 55] \
        [--wake-socket PATH] [--post-scenario-wait 180]

The robot is woken over the USB cable (firmware build 20): the driver sends `wake` through the logger's
command socket and the robot starts a conversation exactly like a tap on the round screen, under the same
gate (the phone's wake mode must include the screen). The wake word is never played, because it
false-triggers; if the command cannot be sent, or the robot refuses it, the step fails.

Without --serial-log the driver opens the port itself, the same way the logger does (`open_port`: RTS low and
DTR high before the open, which does not reset the board), and writes `wake` into it. Should the board reboot
anyway, the driver notices the ROM banner and waits for the wake word engine. A clip shorter than half a second
is refused, because a silent "user" makes every later number meaningless.

The Mac speaker must be near the robot; the output volume is raised for the run and restored.
Device sessions only start outside the guardian's quiet hours (04:00-07:00 at the time of writing)
and end at the signed session limit (30 minutes), so a long run re-wakes the robot over USB.
"""

from __future__ import annotations

import argparse
import itertools
import json
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import serial  # pyserial, from the ESP-IDF python env

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from tapwake_gate import TimeoutStreak, bridge_size, wait_gate  # noqa: E402

from voice_soak_evidence import assess_interruption  # noqa: E402
from voice_soak_serial_command import SerialCommandError, send_command  # noqa: E402
from voice_soak_serial_logger import open_port  # noqa: E402

STATE_RE = re.compile(r"StateMachine: State: (\w+) -> (\w+)")
USB_WAKE_RE = re.compile(r"usb wake (accepted|ignored)(?: reason=(\w+))?")
USB_WAKE_ACTION_RE = re.compile(r"usb wake action=(\w+)")
MIC_CLOSED_RE = re.compile(r"listening_closed closed=(true|false)")
DEFAULT_PORT = "/dev/cu.usbmodem2101"
DEFAULT_REMOTE = "memoria-prod"
BRIDGE_FIRST_FRAME_RE = re.compile(r"^(?P<ts>\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d+Z).*event=first_frame_sent\b")


def now() -> float:
    return time.time()


def stamp(t: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(t)) + f".{int((t % 1) * 1000):03d}"


def bridge_first_frame_since(path: Path, offset: int, since: float, until: float) -> float | None:
    """Return a bridge first-frame timestamp when serial missed the speaking transition."""
    if not path.is_file():
        return None
    from datetime import UTC, datetime

    with path.open("rb") as fh:
        fh.seek(offset)
        raw = fh.read()
    for line in raw.decode("utf-8", "replace").splitlines():
        match = BRIDGE_FIRST_FRAME_RE.search(line)
        if match is None:
            continue
        ts = datetime.fromisoformat(match.group("ts").replace("Z", "+00:00")).replace(
            tzinfo=UTC
        ).timestamp()
        if since <= ts <= until:
            return ts
    return None


@dataclass
class SerialWatcher:
    path: Path
    port: str = DEFAULT_PORT
    state: str = "unknown"
    state_since: float = field(default_factory=now)
    state_source: str = "unknown"
    mic_closed: bool = False  # serial `listening_closed closed=...`: the hold mic is shut while state says listening
    last_stimulus_ended_at: float | None = None
    events: list[tuple[float, str, str]] = field(default_factory=list)  # (t, kind, payload)
    booted_at: float | None = None  # set when the ROM banner shows up: opening the port reset the board
    cond: threading.Condition = field(default_factory=threading.Condition)
    stop: threading.Event = field(default_factory=threading.Event)
    ser: serial.Serial | None = None  # the port this watcher opened itself (not in the log-tail mode)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        ser = open_port(serial, self.port)
        self.ser = ser
        buf = b""
        with self.path.open("ab") as fh:
            while not self.stop.is_set():
                chunk = ser.read(4096)
                if not chunk:
                    continue
                buf += chunk
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    t = now()
                    line = raw.decode("utf-8", "replace").rstrip("\r")
                    fh.write(f"{stamp(t)} {line}\n".encode())
                    fh.flush()
                    self._parse(t, line)
        ser.close()

    def _parse(self, t: float, line: str) -> None:
        match = STATE_RE.search(line)
        with self.cond:
            if "ESP-ROM" in line:
                self.booted_at = t
            if match:
                self.state = match.group(2)
                self.state_since = t
                self.state_source = "serial_transition"
                if self.state == "idle":
                    self.mic_closed = False
                self.events.append((t, "state", f"{match.group(1)}->{match.group(2)}"))
            elif (usb := USB_WAKE_RE.search(line)) is not None:
                self.events.append((t, "usb_wake", usb.group(1) + (f" {usb.group(2)}" if usb.group(2) else "")))
            elif (act := USB_WAKE_ACTION_RE.search(line)) is not None:
                if act.group(1) == "resume_listening":
                    self.mic_closed = False
                self.events.append((t, "usb_wake_action", act.group(1)))
            elif (closed := MIC_CLOSED_RE.search(line)) is not None:
                self.mic_closed = closed.group(1) == "true"
            elif "Wake word detected" in line or "screen tap" in line or "screen off" in line or "screen on" in line:
                self.events.append((t, "note", line.split(") ", 1)[-1][:120]))
            elif re.search(r"\b(E|W) \(\d+\)", line):
                self.events.append((t, "log", line[:160]))
            self.cond.notify_all()

    def wake(self) -> None:
        """Wake the idle robot over USB, like a tap on the screen. Never by playing the wake word."""
        if self.ser is None:
            raise SerialCommandError("the serial port is not open yet")
        try:
            self.ser.write(b"wake\n")
            self.ser.flush()
        except (serial.SerialException, OSError) as exc:
            raise SerialCommandError(f"serial write failed: {exc}") from exc

    def wake_refusal(self, since: float, timeout: float = 0.0) -> str | None:
        """The reason the robot logged for refusing a USB wake after `since` (`not_idle`, `wake_mode`,
        `pairing`, `starting`), or None when it did not refuse (yet)."""
        deadline = now() + timeout
        with self.cond:
            while True:
                for t, kind, payload in self.events:
                    if kind == "usb_wake" and t >= since and payload.startswith("ignored"):
                        return payload.partition("ignored")[2].strip() or "ignored"
                remaining = deadline - now()
                if remaining <= 0:
                    return None
                self.cond.wait(min(remaining, 0.25))

    def wait_state(self, states: set[str], timeout: float, since: float | None = None,
                   require_source: str | tuple[str, ...] | None = None) -> float | None:
        """Return the time we were in one of `states` (after `since`), or None on timeout.

        `require_source` pins how the state was learned, e.g. "serial_transition" for a real State line.
        """
        deadline = now() + timeout
        with self.cond:
            while True:
                sources = ((require_source,) if isinstance(require_source, str)
                           else (require_source or ()))
                if (self.state in states and (since is None or self.state_since >= since)
                        and (not sources or self.state_source in sources)):
                    return self.state_since
                remaining = deadline - now()
                if remaining <= 0:
                    return None
                self.cond.wait(min(remaining, 0.25))

    def wait_state_event(
        self, states: set[str], timeout: float, since: float
    ) -> float | None:
        """Return the first matching state transition after `since`, even if it has ended."""
        deadline = now() + timeout
        with self.cond:
            while True:
                for t, kind, payload in self.events:
                    if kind == "state" and t >= since and payload.rsplit("->", 1)[-1] in states:
                        return t
                remaining = deadline - now()
                if remaining <= 0:
                    return None
                self.cond.wait(min(remaining, 0.25))

    def first_content_answer(self, returned: float | None, start_timeout: float, end_timeout: float) -> dict:
        started = None if returned is None else self.wait_state_event({"speaking"}, start_timeout, since=returned)
        ended = None if started is None else self.wait_state_event({"listening", "idle"}, end_timeout, since=started)
        return {"content_handoff_version": 1, "next_speak_ts": started,
                "next_return_ts": ended, "next_first_syllable_s": None}

    def wait_event(
        self, kind: str, payloads: set[str], timeout: float, since: float
    ) -> float | None:
        """Return the first matching event after `since`."""
        deadline = now() + timeout
        with self.cond:
            while True:
                for t, k, payload in self.events:
                    if k == kind and t >= since and payload in payloads:
                        return t
                remaining = deadline - now()
                if remaining <= 0:
                    return None
                self.cond.wait(min(remaining, 0.25))

    def observe_post_scenario(self, timeout: float, idle_evidence_since: float | None = None) -> dict[str, object]:
        """Keep collecting serial events for a bounded tail and snapshot the final state.

        `idle_evidence_since` is the idle transition a preceding silence step already saw. That step stops
        waiting the moment the board idles, so its transition can land a few tens of milliseconds before this
        window opens: on 2026-11-06 19:48 the board idled 82 ms before the tail, and the run scored
        evidence_insufficient for an idle it had already observed.
        """
        settle_started_monotonic = time.monotonic()
        with self.cond:
            settle_deadline = settle_started_monotonic + MAX_POST_SCENARIO_SETTLE_S
            while self.state == "speaking" and (
                remaining := settle_deadline - time.monotonic()
            ) > 0:
                self.cond.wait(min(remaining, 0.25))
            settled_s = round(time.monotonic() - settle_started_monotonic, 2)
            started_at = now()
            started_monotonic = time.monotonic()
            deadline = started_monotonic + timeout
            while (remaining := deadline - time.monotonic()) > 0:
                self.cond.wait(min(remaining, 0.25))

            final_state = self.state
            final_state_since = self.state_since
            state_source = self.state_source

        accepted_since = started_at if idle_evidence_since is None else min(started_at, idle_evidence_since)
        # A final reply may idle during the driver's inter-step gap. Keep that
        # real transition, bounded by the most recent test speech, for the tail.
        if self.last_stimulus_ended_at is not None:
            accepted_since = min(started_at, self.last_stimulus_ended_at)
        idle_observed = (
            final_state == "idle"
            and state_source == "serial_transition"
            and final_state_since >= accepted_since
        )
        verdict = (
            "timeout"
            if final_state != "idle"
            else "verified_idle" if idle_observed else "evidence_insufficient"
        )

        return {
            "idle_observed": idle_observed,
            "last_stimulus_ended_at": (
                stamp(self.last_stimulus_ended_at) if self.last_stimulus_ended_at is not None else None
            ),
            "idle_evidence_since": stamp(idle_evidence_since) if idle_evidence_since is not None else None,
            "final_state": final_state,
            "final_state_source": state_source,
            "final_state_since": stamp(final_state_since),
            "settled_s": settled_s,
            "waited_s": round(time.monotonic() - started_monotonic, 2),
            "timeout_s": timeout,
            "verdict": verdict,
            "timed_out": verdict == "timeout",
        }


MIN_CLIP_SECONDS = 0.5
DEFAULT_POST_SCENARIO_WAIT_S = 210.0
MAX_POST_SCENARIO_WAIT_S = 240.0
MAX_POST_SCENARIO_SETTLE_S = 30.0
FORCE_SETTLE_S = 5.0  # a repeated wake refusal: just wait for listening|idle, never force a full idle


class LogTailWatcher(SerialWatcher):
    """Follow the log of `voice_soak_serial_logger.py` instead of opening the port (an open resets the board)."""

    source: Path = Path("/dev/null")
    wake_socket: Path | None = None  # the logger's command socket; default derived from the port

    def wake(self) -> None:
        send_command("wake", socket_path=self.wake_socket, port=self.port)

    def _run(self) -> None:
        line_re = re.compile(r"^(\d\d):(\d\d):(\d\d)\.(\d\d\d) (.*)$")
        with self.source.open("rb") as src, self.path.open("ab") as out:
            # Replay what the logger already captured before tailing. The wrapper resets the board and
            # starts the logger first, so the one `activating -> idle` line the idle-only gate needs is
            # always written before this watcher opens the file. Seeking to the end lost it and the gate
            # could never pass (2026-11-02 19:56, 20:05, 20:17 attempts).
            for raw in src.read().split(b"\n"):
                text = raw.decode("utf-8", "replace")
                if not text:
                    continue
                match = line_re.match(text)
                if match:
                    hh, mm, ss, ms = int(match[1]), int(match[2]), int(match[3]), int(match[4])
                    local = time.localtime()
                    replay_t = time.mktime(local[:3] + (hh, mm, ss) + local[6:]) + ms / 1000
                    self._parse(replay_t, match[5])
                else:
                    # A raw boot transcript carries no clock prefix, so it lands here. Only timing is
                    # unknown, not the state: the board is idle from this boot onward.
                    self._parse(now(), text)
            buf = b""
            while not self.stop.is_set():
                chunk = src.read(65536)
                if not chunk:
                    time.sleep(0.1)
                    continue
                buf += chunk
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    text = raw.decode("utf-8", "replace")
                    match = line_re.match(text)
                    t = now()
                    if match:
                        hh, mm, ss, ms, text = int(match[1]), int(match[2]), int(match[3]), int(match[4]), match[5]
                        local = time.localtime(t)
                        t = time.mktime(local[:3] + (hh, mm, ss) + local[6:]) + ms / 1000
                    out.write(f"{stamp(t)} {text}\n".encode())
                    out.flush()
                    self._parse(t, text)


def reply_end(watcher: SerialWatcher, outcome: dict, started: float, timeout: float) -> float | None:
    if outcome.get("content_handoff_version") == 1 and outcome.get("device_returned_ts") is not None:
        return outcome["device_returned_ts"]
    return watcher.wait_state({"listening", "idle"}, timeout, since=started)


def clip_seconds(path: Path) -> float:
    info = subprocess.run(["afinfo", str(path)], capture_output=True, text=True).stdout
    match = re.search(r"estimated duration: ([0-9.]+)", info)
    return float(match.group(1)) if match else 0.0


class AfplayTimeoutError(RuntimeError):
    def __init__(self, path: Path, timeout_s: float) -> None:
        self.path = path
        self.timeout_s = timeout_s
        super().__init__(f"afplay timed out after {timeout_s:.1f}s: {path}")


def play_clip(path: Path) -> tuple[float, float, float]:
    """Play a prepared clip. A clip shorter than half a second is a failed synthesis, not a short word."""
    clip = clip_seconds(path)
    if clip < MIN_CLIP_SECONDS:
        raise RuntimeError(f"{path.name} is {clip:.2f}s long: refusing to play a silent clip")
    start = now()
    timeout_s = max(10.0, clip + 10.0)
    try:
        subprocess.run(["afplay", str(path)], check=True, timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        raise AfplayTimeoutError(path, timeout_s) from exc
    return start, now(), clip


def say(text: str, voice: str, rate: int, workdir: Path, tag: str) -> tuple[float, float, float]:
    """Synthesize with macOS `say`, then play. Only some voices work: on the test Mac Tingting does, while
    Flo/Sandy/Shelley/Grandma/... write EMPTY files (0.01 s) with `-o`; play_clip refuses those."""
    path = workdir / f"{tag}.aiff"
    subprocess.run(["say", "-v", voice, "-r", str(rate), "-o", str(path), text], check=True)
    return play_clip(path)


def speak(text: str, rate: int, workdir: Path, tag: str, bank: Path | None, key: str | None) -> tuple[float, float, float]:
    """The user's line: a clip from the voice bank (production Doubao voices) when there is one for this key,
    otherwise macOS Tingting."""
    if bank is not None and key and (bank / f"{key}.wav").exists():
        return play_clip(bank / f"{key}.wav")
    return say(text, "Tingting", rate, workdir, tag)


def set_volume(level: int) -> int:
    previous = int(subprocess.run(["osascript", "-e", "output volume of (get volume settings)"],
                                  capture_output=True, text=True).stdout.strip() or 0)
    subprocess.run(["osascript", "-e", f"set volume output volume {level}"], check=True)
    return previous


def output_audible(expected_volume: int | None = None) -> bool:
    """False when macOS mutes the output, drops it to zero, or lowers it below the requested level.

    The 2026-11-06 19:48 soak had the system output muted for 2m53s mid-run (a remote-control session took
    it): four turns became no_reply while the Mac still opened a speaker session for every clip. The 00:14
    soak on 2026-11-07 then ran every line at ~19% because the system volume was lowered before the first
    clip while the receipt still said 30. Checked before each line so the run aborts with
    ABORT_OUTPUT_MUTED instead of scoring audio the device never heard at the requested level.
    """
    settings = subprocess.run(["osascript", "-e", "get volume settings"],
                              capture_output=True, text=True).stdout
    if "output muted:true" in settings or "output volume:0," in settings:
        return False
    if expected_volume is None:
        return True
    match = re.search(r"output volume:(\d+)", settings)
    return match is not None and int(match.group(1)) >= expected_volume - 2


def follow_logs(out: Path, remote: str) -> list[subprocess.Popen[bytes]]:
    procs = []
    for name, container in (("bridge", "memoria-voice-core-media-bridge-1"),
                            ("edge", "memoria-media-edge-1"),
                            ("control", "memoria-control-api-1")):
        fh = (out / f"{name}.log").open("wb")
        procs.append(subprocess.Popen(
            ["ssh", remote, f"docker logs -f -t --since 0s {container} 2>&1"],
            stdout=fh, stderr=subprocess.STDOUT))
    return procs


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenario", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--duration-min", type=float, default=35.0)
    ap.add_argument("--volume", type=int, default=55)
    ap.add_argument("--bank", default=None, help="directory of <step tag>.wav clips (voice bank) for the user's lines")
    ap.add_argument("--loops", type=int, default=0, help="repeat the scenario list this many times; 0 = repeat until --duration-min")
    ap.add_argument(
        "--post-scenario-wait",
        type=float,
        default=DEFAULT_POST_SCENARIO_WAIT_S,
        help="seconds to keep collecting logs after the scenario (0-240; default 210)",
    )
    ap.add_argument("--port", default=DEFAULT_PORT, help="the robot's USB serial port")
    ap.add_argument("--serial-log", default=None, help="follow this log (voice_soak_serial_logger.py) instead of opening the port")
    ap.add_argument("--wake-socket", default=None, help="the serial logger's command socket (default: derived from --port)")
    ap.add_argument("--gate-timeout", type=float, default=180.0)
    ap.add_argument("--turn-gate-timeout", type=float, default=30.0,
                    help="turn gate wait before a line: idle, listening, or listening_closed")
    ap.add_argument("--remote", default=DEFAULT_REMOTE, help="ssh host that runs the production containers")
    args = ap.parse_args()
    if not 0 <= args.post_scenario_wait <= MAX_POST_SCENARIO_WAIT_S:
        ap.error("--post-scenario-wait must be between 0 and 240 seconds")

    out = Path(args.out)
    bank = Path(args.bank) if args.bank else None
    out.mkdir(parents=True, exist_ok=False)
    steps = json.loads(Path(args.scenario).read_text(encoding="utf-8"))
    deadline = now() + args.duration_min * 60
    timeline = (out / "timeline.jsonl").open("w", encoding="utf-8")

    def record(**row: object) -> None:
        row["t"] = stamp(now())
        row["ts"] = round(now(), 3)  # epoch seconds: scripts/voice_soak_pause_split.py report joins on it
        timeline.write(json.dumps(row, ensure_ascii=False) + "\n")
        timeline.flush()
        print(row, flush=True)

    if args.serial_log:
        watcher: SerialWatcher = LogTailWatcher(out / "serial.log", port=args.port)
        watcher.source = Path(args.serial_log)
        if args.wake_socket:
            watcher.wake_socket = Path(args.wake_socket)
    else:
        watcher = SerialWatcher(out / "serial.log", port=args.port)
    watcher.start()
    log_procs = follow_logs(out, args.remote)
    previous_volume = set_volume(args.volume)
    record(kind="start", volume=args.volume, previous_volume=previous_volume, duration_min=args.duration_min)
    try:
        if not output_audible(args.volume):
            record(kind="abort", verdict="ABORT_OUTPUT_MUTED",
                   reason="macOS output muted, at volume 0, or below the requested level before the run")
            return 7
        # The gate needs a real State line: a port that opened but printed no State line proves nothing
        # about the firmware state, so wait for the transition instead of assuming idle.
        if watcher.wait_state({"idle"}, args.gate_timeout, require_source="serial_transition") is None:
            record(kind="abort", verdict="ABORT_PRE_WAIT",
                   reason="no State line reached idle before the run (idle-only gate)")
            return 5
        if watcher.booted_at is not None:
            # A board reset by the port open prints idle ~11 s after the ROM banner, but the wake word engine and
            # the first display-profile poll finish ~5 s later; speaking before that is lost.
            settle = watcher.booted_at + 20.0 - now()
            if settle > 0:
                record(kind="boot_settle", seconds=round(settle, 1))
                time.sleep(settle)
        time.sleep(2.0)
        bridge = out / "bridge.log"
        gate = {"offset": 0}

        def gate_wait(tag: str, mode: str = "turn", timeout: float | None = None) -> str | None:
            t0 = now()
            got = wait_gate(lambda: watcher.state, bridge, gate["offset"], timeout, mode=mode,
                            is_closed=lambda: watcher.mic_closed)
            record(kind="wait_gate", tag=tag, mode=mode, result=got or "timeout",
                   waited_s=round(now() - t0, 1))
            return got

        # Cold start: idle only, learned from a real State line (#461). Between turns a listening window is
        # the product state (#453), so the turn gate accepts it instead of forcing idle.
        if gate_wait("pre", "session", args.gate_timeout) is None:
            record(kind="abort", verdict="ABORT_PRE_WAIT", reason="no idle before the run (idle-only gate)")
            return 5
        # bridge.log follows the container log from its start: count listening_closed only from here on.
        gate["offset"] = bridge_size(bridge)
        streak = TimeoutStreak(3)

        def wake_from_standby(tag: str) -> bool:
            # Standby face (#453): USB wake → resume_listening; greeting does not go through speaking.
            t0 = now()
            try:
                watcher.wake()
            except SerialCommandError as exc:
                record(kind="wake_failed", tag=tag, error=str(exc))
                return False
            record(kind="wake_try", attempt=0, tag=tag, via="usb", from_state="standby")
            resumed = watcher.wait_event("usb_wake_action", {"resume_listening"}, 9.0, since=t0)
            if resumed is None:
                record(kind="wake_refused", tag=tag,
                       reason=watcher.wake_refusal(t0, 1.0) or "no_resume_listening")
                return False
            time.sleep(0.8)
            record(kind="woke", attempt=0, state=watcher.state, via="standby_resume")
            return True

        def ensure_listening(tag: str) -> bool:
            for attempt in range(5):
                if watcher.state == "listening":
                    if watcher.mic_closed:
                        t0 = now()
                        try:
                            watcher.wake()
                        except SerialCommandError as exc:
                            record(kind="wake_failed", attempt=attempt, tag=tag, error=str(exc))
                            return False
                        record(kind="wake_try", attempt=attempt, tag=tag, via="usb", reason="closed_resume")
                        resumed = watcher.wait_event("usb_wake_action", {"resume_listening"}, 9.0, since=t0)
                        if resumed is None:
                            record(kind="wake_refused", attempt=attempt, tag=tag,
                                   reason=watcher.wake_refusal(t0, 1.0) or "no_resume_listening")
                            return False
                        gate["offset"] = bridge_size(bridge)
                        time.sleep(0.8)
                        record(kind="woke", attempt=attempt, state=watcher.state, via="closed_resume")
                        return watcher.state == "listening"
                    return True
                if watcher.state == "idle":
                    # Over the USB cable, like a tap on the screen. The wake word is never played: it
                    # false-triggers, so a failed or refused wake fails the step instead of falling back.
                    t0 = now()
                    try:
                        watcher.wake()
                    except SerialCommandError as exc:
                        record(kind="wake_failed", attempt=attempt, tag=tag, error=str(exc))
                        return False
                    record(kind="wake_try", attempt=attempt, tag=tag, via="usb")
                    got = watcher.wait_state({"connecting", "listening"}, 9, since=t0)
                    if got is None:
                        refused = watcher.wake_refusal(t0)
                        if refused is not None:
                            record(kind="wake_refused", attempt=attempt, tag=tag, reason=refused)
                            if refused in {"wake_mode", "pairing", "starting"}:
                                return False  # retrying cannot help: the phone's mode, pairing or start-up
                    if got is not None:
                        listening_at = watcher.wait_state_event(
                            {"listening"}, 12.0, since=t0
                        )
                        if listening_at is None:
                            continue
                        # The robot greets on wake ("我在。", or the goodnight phrase in quiet
                        # hours). State events are retained because the greeting may start after
                        # listening, and can even finish before this waiter is scheduled.
                        greeted = watcher.wait_state_event(
                            {"speaking"}, 8.0, since=listening_at
                        )
                        if greeted is not None:
                            record(kind="greeting_started", started=stamp(greeted))
                            finished = watcher.wait_state({"listening", "idle"}, 25, since=greeted)
                            record(
                                kind="greeting_done",
                                finished=stamp(finished) if finished is not None else None,
                                state=watcher.state,
                            )
                        else:
                            record(kind="greeting_absent", state=watcher.state)
                        time.sleep(0.8)
                        record(kind="woke", attempt=attempt, state=watcher.state)
                        return watcher.state == "listening"
                else:
                    watcher.wait_state({"listening", "idle"}, 30)
            return watcher.state == "listening"

        turn = 0
        deadline_reached = False
        idle_evidence_since: float | None = None
        for _loop in (range(args.loops) if args.loops else itertools.count()):
            for step in steps:
                if now() >= deadline:
                    record(kind="deadline")
                    deadline_reached = True
                    break
                turn += 1
                tag = f"t{turn:03d}-{step.get('tag', 'x')}"
                if step.get("pause"):
                    time.sleep(float(step["pause"]))
                    continue
                if step.get("expect_idle_wait"):
                    # e.g. stay silent and watch the owner-silence timeout / standby
                    t0 = now()
                    got = watcher.wait_state({"idle"}, float(step["expect_idle_wait"]))
                    if got is not None and got >= t0 and watcher.state_source == "serial_transition":
                        # Hand the transition to the post-scenario gate: this wait returns the moment the
                        # board idles, so its idle can land tens of milliseconds before that gate opens.
                        idle_evidence_since = got
                    record(kind="silence", tag=tag, went_idle=got is not None, after_s=round(now() - t0, 1))
                    continue
                got = gate_wait(tag, "turn", args.turn_gate_timeout)
                if streak.update(got is None):
                    record(kind="abort", verdict="ABORT_WAIT_3", tag=tag,
                           reason="3 consecutive turn gate timeouts")
                    return 6
                if got is None:
                    record(kind="tool_wait_timeout", tag=tag, state=watcher.state)
                    gate["offset"] = bridge_size(bridge)
                    continue
                # Turn gate accepts listening. Optional standby probe: step["standby_resume"]=true → one resume;
                # success = serial resume_listening.
                refuse_streak = gate.setdefault("refuse_streak", 0)
                if refuse_streak >= 2:
                    # Wait for a state we can speak into, never a forced full idle: the device may stay
                    # listening between turns (#453), and a long idle wait would only stall the loop.
                    t_force = now()
                    settled = watcher.wait_state({"listening", "idle"}, FORCE_SETTLE_S)
                    record(kind="force_idle", tag=tag,
                           result=watcher.state if settled is not None else "timeout",
                           waited_s=round(now() - t_force, 1), refuse_streak=refuse_streak)
                    gate["refuse_streak"] = 0
                    if settled is None:
                        record(kind="tool_wait_timeout", tag=tag, state=watcher.state, reason="force_idle")
                        gate["offset"] = bridge_size(bridge)
                        continue
                if step.get("standby_resume"):
                    woke = wake_from_standby(tag)
                else:
                    woke = ensure_listening(tag)
                if not woke:
                    gate["refuse_streak"] = refuse_streak + 1
                    record(kind="step_failed", tag=tag, reason="could not wake the device", state=watcher.state,
                           refuse_streak=gate["refuse_streak"])
                    gate["offset"] = bridge_size(bridge)
                    continue
                gate["refuse_streak"] = 0
                wait_states = step.get("wait_state")
                if wait_states:
                    states = {wait_states} if isinstance(wait_states, str) else set(wait_states)
                    t_wait = now()
                    got = watcher.wait_state(states, float(step.get("wait_state_timeout", 30)))
                    if got is None:
                        record(kind="wait_state_timeout", tag=tag, want=sorted(states),
                               state=watcher.state, waited_s=round(now() - t_wait, 1))
                        gate["offset"] = bridge_size(bridge)
                        continue
                    record(kind="wait_state", tag=tag, got=watcher.state,
                           waited_s=round(now() - t_wait, 1))
                # keep a gap after the last playback so the room echo is gone
                quiet_for = now() - watcher.state_since
                if quiet_for < 1.5:
                    time.sleep(1.5 - quiet_for)
                if not output_audible(args.volume):
                    record(kind="abort", verdict="ABORT_OUTPUT_MUTED", tag=tag,
                           reason="macOS output muted, at volume 0, or below the requested level before the line")
                    return 7
                try:
                    t0, t1, clip = speak(
                        step["say"],
                        int(step.get("rate", 175)),
                        out,
                        tag,
                        bank,
                        step.get("tag"),
                    )
                except AfplayTimeoutError as exc:
                    record(
                        kind="abort",
                        verdict="ABORT_AFPLAY_TIMEOUT",
                        tag=tag,
                        path=str(exc.path),
                        timeout_s=exc.timeout_s,
                        reason=str(exc),
                    )
                    return 8
                watcher.last_stimulus_ended_at = t1
                record(kind="said", tag=tag, text=step["say"], voice="bank" if bank is not None and (bank / f"{step.get('tag')}.wav").exists() else "Tingting",
                       rate=step.get("rate", 175), clip_s=round(clip, 2), start=stamp(t0), end=stamp(t1))
                started = watcher.wait_state({"speaking"}, float(step.get("reply_timeout", 30)), since=t1 - 0.5)
                reply_started_source = "serial_state"
                if started is None:
                    bridge_started = bridge_first_frame_since(
                        bridge, int(gate.get("offset", 0)), t1 - 0.5, now()
                    )
                    if bridge_started is None:
                        record(kind="no_reply", tag=tag, state=watcher.state)
                    else:
                        started = bridge_started
                        reply_started_source = "bridge_first_frame"
                    if started is None:
                        gate["offset"] = bridge_size(bridge)
                        continue
                latency = started - t1
                interrupt = step.get("interrupt")
                outcome = {"kind": "reply", "tag": tag, "latency_s": round(latency, 2),
                           "reply_started_ts": started,
                           "reply_started_source": reply_started_source,
                           "serial_utc_offset_s": -time.altzone if time.localtime().tm_isdst > 0 else -time.timezone}
                if interrupt:
                    time.sleep(float(interrupt.get("after", 5)))
                    if watcher.state == "speaking":
                        if not output_audible(args.volume):
                            record(kind="abort", verdict="ABORT_OUTPUT_MUTED", tag=tag,
                                   reason="macOS output muted, at volume 0, or below the requested level before the stop line")
                            return 7
                        try:
                            i0, i1, _ = speak(
                                interrupt["say"],
                                int(interrupt.get("rate", 175)),
                                out,
                                tag + "-stop",
                                bank,
                                step.get("tag", "") + "-stop",
                            )
                        except AfplayTimeoutError as exc:
                            record(
                                kind="abort",
                                verdict="ABORT_AFPLAY_TIMEOUT",
                                tag=tag,
                                path=str(exc.path),
                                timeout_s=exc.timeout_s,
                                reason=str(exc),
                            )
                            return 8
                        watcher.last_stimulus_ended_at = i1
                        expect_playing = bool(interrupt.get("expect_playing"))
                        settle = float(interrupt.get("settle", 8))
                        # A backchannel must leave the reply playing, so sample the state right after the
                        # word instead of waiting a full settle for a transition that should not happen.
                        wait_return = watcher.wait_state_event if interrupt.get("expect_answer") else watcher.wait_state
                        returned = wait_return({"listening", "idle"}, 2.0 if expect_playing else settle, since=i0)
                        outcome.update(interrupted=True, interrupt_text=interrupt["say"],
                                       interrupt_kind=interrupt.get("kind", "stop"),
                                       interrupt_start_ts=i0, interrupt_end_ts=i1,
                                       interrupt_deadline_ts=i1 + settle, device_returned_ts=returned,
                                       expect_playing=expect_playing,
                                       still_speaking_after_interrupt=watcher.state == "speaking")
                        if interrupt.get("expect_answer"):
                            outcome.update(watcher.first_content_answer(
                                returned, float(interrupt.get("answer_timeout", 25)),
                                float(step.get("end_timeout", 150)),
                            ))
                    else:
                        outcome.update(interrupted=False, note="reply ended before the interrupt")
                ended = reply_end(watcher, outcome, started, float(step.get("end_timeout", 150)))
                outcome.update(reply_s=round(ended - started, 2) if ended else None, end_state=watcher.state)
                if step.get("quiet_after_s") and ended is not None:
                    next_voice = watcher.wait_state({"speaking"}, float(step["quiet_after_s"]), since=ended)
                    outcome.update(quiet_after_reply=next_voice is None)
                if outcome.get("interrupted"):
                    outcome.update(assess_interruption(
                        (out / "bridge.log").read_text(encoding="utf-8", errors="replace"),
                        (out / "serial.log").read_text(encoding="utf-8", errors="replace"),
                        outcome,
                    ))
                record(**outcome)
                gate["offset"] = bridge_size(bridge)
                time.sleep(float(step.get("gap", 2.0)))
            if deadline_reached:
                break
        record(kind="scenario_done", turns=turn, deadline_reached=deadline_reached)
        post_scenario = watcher.observe_post_scenario(args.post_scenario_wait, idle_evidence_since=idle_evidence_since)
        record(kind="post_scenario_observation", **post_scenario)
        if post_scenario["verdict"] == "timeout":
            return 3
        if post_scenario["verdict"] == "evidence_insufficient":
            return 4
        return 0
    finally:
        set_volume(previous_volume)
        watcher.stop.set()
        for proc in log_procs:
            proc.terminate()
        timeline.close()


if __name__ == "__main__":
    sys.exit(main())
