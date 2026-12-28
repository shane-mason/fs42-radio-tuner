import argparse
import json
import math
import os
import select
import signal
import threading
import sys
import termios
import time
import tty
import urllib.request
import wave

import numpy as np
import sounddevice as sd
from python_mpv_jsonipc import MPV, MPVError

def load_config(config_path="config.json"):
    """Load configuration from a JSON file. Return an empty dict if file not found."""
    if not os.path.exists(config_path):
        return {}
    try:
        with open(config_path, "r") as f:
            return json.load(f)
    except (json.JSONDecodeError, IOError):
        return {}

config = load_config()

# --- Configuration ---
# Values are loaded from config.json, falling back to defaults if keys are missing.

FS42_API_KEY = config.get("FS42_API_KEY", "mykey")
FS42_URL = config.get("FS42_URL", "http://localhost:4242")
MPV_SOCKET = config.get("MPV_SOCKET", "/home/wrongdog/scratch/FieldStation42/runtime/mpv.socket")

DIAL_MIN = config.get("DIAL_MIN", 55)
DIAL_MAX = config.get("DIAL_MAX", 160)
DIAL_STEP = config.get("DIAL_STEP", 0.25)
TICK_SECONDS = config.get("TICK_SECONDS", 0.1)

DEFAULT_CHANNEL_POSITIONS = config.get("DEFAULT_CHANNEL_POSITIONS", [59, 72, 88, 104, 124, 143])

STATION_WIDTH = config.get("STATION_WIDTH", 4.0)

# Warm-up drift: a cold set is tuned a little high, so stations sit below their
# numbers and creep up into place as it warms.
WARMUP_OFFSET = config.get("WARMUP_OFFSET", -1.2)
WARMUP_SECONDS = config.get("WARMUP_SECONDS", 180)
DRIFT_SETTLE = config.get("DRIFT_SETTLE", 0.05)
MPV_MIN_CHANGE = config.get("MPV_MIN_CHANGE", 0.01)

# --- chassis: the Pico that reads the knobs and drives the dial lamp (default mode) ---
CHASSIS_SERIAL_PORT = config.get("CHASSIS_SERIAL_PORT", "/dev/serial0")
CHASSIS_SERIAL_BAUD = config.get("CHASSIS_SERIAL_BAUD", 115200)
TUNE_RAW_MIN = config.get("TUNE_RAW_MIN", 300)
TUNE_RAW_MAX = config.get("TUNE_RAW_MAX", 65200)
TUNE_REVERSED = config.get("TUNE_REVERSED", False)
LAMP_BRIGHTNESS = config.get("LAMP_BRIGHTNESS", 0.6)
LAMP_WARMUP_SECONDS = config.get("LAMP_WARMUP_SECONDS", 15)
LAMP_FLICKER = config.get("LAMP_FLICKER", 0.08)
STATUS_LOG_SECONDS = config.get("STATUS_LOG_SECONDS", 1.0)


# Distant stations that never come in clearly. Each needs "position" and "source"
# (a recording in samples/); "width" and "cap" are optional.
# Run build_layers.py after changing this list.
PHANTOMS = [
    {"position": 66, "source": "samples/sample0.mp3"},
    {"position": 92, "source": "samples/sample1.mp3"},
    {"position": 110, "source": "samples/sample2.mp3"}
]
PHANTOM_WIDTH = 1.5     # dial units over which a phantom fades in (narrow: easy to miss)
PHANTOM_CAP = 0.5       # strongest a phantom ever gets


def phantom_layer_name(phantom):
    """Layer name for a phantom, from its source file name: samples/jingle.mp3 -> phantom_jingle."""
    return "phantom_" + os.path.splitext(os.path.basename(phantom["source"]))[0]


def closeness(distance, width):
    """1 at distance 0, falling off quickly near the peak (like a tuned circuit's resonance)
    and tapering to 0 at distance >= width."""
    if distance >= width:
        return 0.0
    x = 1.0 - distance / width
    return x * x

class TuningDrift:

    def __init__(self, offset=WARMUP_OFFSET, seconds=WARMUP_SECONDS):
        if seconds <= 0:
            offset = 0.0
        self.offset = offset
        self.rate = abs(offset) / seconds if offset else 0.0   # dial units per second

    def update(self, elapsed_seconds):
        """Drift toward the declared positions. Returns True if the offset changed."""
        if self.offset == 0.0:
            return False
        step = self.rate * elapsed_seconds
        if abs(self.offset) <= step + DRIFT_SETTLE:
            self.offset = 0.0
        else:
            self.offset -= math.copysign(step, self.offset)
        return True


KEY_RIGHT = b"\x1b[C"
KEY_LEFT = b"\x1b[D"
KEY_UP = b"\x1b[A"
KEY_DOWN = b"\x1b[B"
KEY_POWER = b" "


def read_keys():
    """Return whatever bytes are waiting on stdin, without blocking."""
    buf = b""
    fd = sys.stdin.fileno()
    while select.select([fd], [], [], 0)[0]:
        chunk = os.read(fd, 1024)
        if not chunk:
            break
        buf += chunk
    return buf


def parse_keys(buf):
    """Turn buffered key bytes into (direction, volume_steps, power_presses, quit).
    Direction is -1, 0 or +1 (left/right); volume_steps is the net up/down count."""
    quit_requested = b"q" in buf or b"Q" in buf
    net = buf.count(KEY_RIGHT) - buf.count(KEY_LEFT)
    direction = (net > 0) - (net < 0)
    volume_steps = buf.count(KEY_UP) - buf.count(KEY_DOWN)
    return direction, volume_steps, buf.count(KEY_POWER), quit_requested


class Dial:
    """The tuning dial: its position, range, and the stations on it."""

    def __init__(self, stations=DEFAULT_CHANNEL_POSITIONS, minimum=DIAL_MIN, maximum=DIAL_MAX,
                 step=DIAL_STEP, station_width=STATION_WIDTH, phantoms=PHANTOMS, drift=None):
        self.stations = list(stations)
        self.drift = drift or TuningDrift(offset=0.0)
        self.phantoms = list(phantoms)
        self.minimum = minimum
        self.maximum = maximum
        self.step = step
        self.station_width = station_width  # dial units over which a station fades in
        self.position = minimum

    def tune(self, direction):
        """Move one step in the given direction (-1, 0, +1), clamped to the dial range.
        Returns True if the position changed."""
        new_position = max(self.minimum, min(self.maximum, self.position + direction * self.step))
        changed = new_position != self.position
        self.position = new_position
        return changed

    def set_position(self, position):
        """Jump to an absolute position (e.g. from the slide pot), clamped to the dial range.
        Returns True if the position changed."""
        new_position = max(self.minimum, min(self.maximum, position))
        changed = new_position != self.position
        self.position = new_position
        return changed

    def working(self, declared):
        """Where a station or phantom actually sits on the dial right now, given the drift."""
        return declared + self.drift.offset

    def nearest_station(self):
        """The declared channel number of the station whose working tuning is closest."""
        return min(self.stations, key=lambda s: abs(self.position - self.working(s)))

    def signal_strength(self):
        """0..1 signal strength from the distance to the nearest station's working tuning (smoothstep)."""
        return closeness(abs(self.position - self.working(self.nearest_station())), self.station_width)

    def phantom_strengths(self):
        """Each phantom's strength by layer name: 0 outside its narrow range, up to its cap on it."""
        return {
            phantom_layer_name(p): p.get("cap", PHANTOM_CAP)
            * closeness(abs(self.position - self.working(p["position"])), p.get("width", PHANTOM_WIDTH))
            for p in self.phantoms
        }

    def phantom_overlaps(self):
        """Phantoms whose range runs into a real station's fade-in range."""
        return [p for p in self.phantoms
                if any(abs(p["position"] - s) < self.station_width + p.get("width", PHANTOM_WIDTH)
                       for s in self.stations)]


class StaticMixer:

    SAMPLE_RATE = 48000
    BLOCK_SIZE = 1024
    LAYER_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "layers")
    LAYER_NAMES = ("hiss", "crackle", "hum")

    STATIC_FLOOR = 0.05     # AVC never fully silences the static
    HISS_MAX = 0.35
    CRACKLE_MAX = 0.5
    HUM_GAIN = 0.04
    PHANTOM_GAIN = 1.0      # phantom level = this x its (already capped) strength

    def __init__(self, phantom_layers=(), master_volume=0.8):
        self.master_volume = master_volume  # overall level of our static, applied after everything else
        self._power = 1.0
        self._station_strength = 0.0
        self._phantom_strengths = {name: 0.0 for name in phantom_layers}
        self._layers = {}
        rng = np.random.default_rng()
        for name in (*self.LAYER_NAMES, *phantom_layers):
            data = self._load_layer(os.path.join(self.LAYER_DIR, f"{name}.wav"))
            self._layers[name] = {"data": data, "pos": int(rng.integers(len(data))), "gain": 0.0, "target": 0.0}
        self._stream = sd.OutputStream(samplerate=self.SAMPLE_RATE, blocksize=self.BLOCK_SIZE, channels=1,
                                       dtype="float32", callback=self._audio_callback)

    @staticmethod
    def _load_layer(path):
        """Load a mono int16 WAV as float32 in -1..1."""
        with wave.open(path, "rb") as w:
            data = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
        return data.astype(np.float32) / 32768.0

    def start(self):
        self._stream.start()

    def stop(self):
        self._stream.stop()
        self._stream.close()

    def set_signal(self, strength):
        """Set the static mix for the real station's 0..1 signal strength."""
        self._station_strength = strength
        self._update_targets()

    def set_phantoms(self, strengths):
        """Set each phantom's strength, by layer name."""
        self._phantom_strengths.update(strengths)
        self._update_targets()

    def set_power(self, on):
        """Fake power switch: off fades every layer to silence (over one block, so no click)."""
        self._power = 1.0 if on else 0.0
        self._update_targets()

    def _update_targets(self):
        for name, gain in self._layer_gains().items():
            self._layers[name]["target"] = gain

    def _layer_gains(self):
        """AVC reacts to the strongest signal present, real or phantom: the stronger it is,
        the more the static is pushed down. Hum is constant."""
        strongest = max(self._station_strength, *self._phantom_strengths.values(), 0.0)
        avc = self.STATIC_FLOOR + (1.0 - self.STATIC_FLOOR) * (1.0 - strongest)
        gains = {"hiss": self.HISS_MAX * avc, "crackle": self.CRACKLE_MAX * avc, "hum": self.HUM_GAIN}
        for name, strength in self._phantom_strengths.items():
            gains[name] = self.PHANTOM_GAIN * strength
        return {name: gain * self._power for name, gain in gains.items()}

    def _audio_callback(self, outdata, frames, time_info, status):
        out = np.zeros(frames, dtype=np.float32)
        for layer in self._layers.values():
            data = layer["data"]
            idx = (layer["pos"] + np.arange(frames)) % len(data)
            target = layer["target"]
            ramp = np.linspace(layer["gain"], target, frames, dtype=np.float32)
            out += data[idx] * ramp
            layer["pos"] = (layer["pos"] + frames) % len(data)
            layer["gain"] = target
        outdata[:, 0] = np.clip(out * self.master_volume, -1.0, 1.0)


def lerp(a, b, t):
    return a + (b - a) * t


class StationAudio:

    LABEL = "tuner"

    # (far value, on-station value)
    LOWPASS_HZ = (1200.0, 4000.0)
    HIGHPASS_HZ = (500.0, 150.0)
    CLIP_THRESHOLD = (0.15, 1.0)    # lower = harsher soft clipping

    def __init__(self, socket_path=MPV_SOCKET):
        self._strength = 0.0
        self._lock = threading.Lock()   # one full set of updates at a time, always for the latest strength
        self.mpv = MPV(start_mpv=False, ipc_socket=socket_path)
        self.connected = True
        self._remove_filter()
        self.mpv.command("af", "add", self._filter_chain())
        self.mpv.bind_event("playback-restart", self._on_playback_restart)

    def _filter_chain(self):
        """Starting point: Transitone band, clean, and silent."""
        return (f"@{self.LABEL}:lavfi=["
                f"highpass@hp=f={self.HIGHPASS_HZ[1]},"
                f"lowpass@lp=f={self.LOWPASS_HZ[1]},"
                f"asoftclip@clip=threshold=1,"
                f"volume@vol=volume=0]")

    def _remove_filter(self):
        try:
            self.mpv.command("af", "remove", f"@{self.LABEL}")
        except Exception:
            pass  # wasn't there

    def _send(self, target, command, value):
        """Send one live update. Returns False if mpv rejected it (e.g. mid file load)
        or if the connection is broken."""
        try:
            self.mpv.command("af-command", self.LABEL, command, f"{value:.4f}", target)
            return True
        except (MPVError, BrokenPipeError, OSError) as e:
            # If it's a pipe/OS error, the connection is lost
            if isinstance(e, (BrokenPipeError, OSError)):
                self.connected = False
            return False

    def _apply(self):
        """Send the current strength's settings. Caller holds the lock."""
        strength = self._strength
        threshold = lerp(*self.CLIP_THRESHOLD, strength)
        self._send("highpass@hp", "f", lerp(*self.HIGHPASS_HZ, strength))
        self._send("lowpass@lp", "f", lerp(*self.LOWPASS_HZ, strength))
        self._send("asoftclip@clip", "threshold", threshold)
        self._send("asoftclip@clip", "output", 1.0 / threshold ** 0.5)  # partly make up level lost to clipping
        self._send("volume@vol", "volume", strength ** 2)

    def set_signal(self, strength):
        """Set volume and clarity for a 0..1 signal strength.
        If mpv is mid-reload the updates are dropped; the reload's playback-restart re-applies them."""
        with self._lock:
            self._strength = strength
            self._apply()

    def _on_playback_restart(self, _event_data):
        """mpv rebuilt the filter with its defaults: put our current settings back."""
        with self._lock:
            self._apply()

    def close(self):
        """Remove our filter so mpv plays normally again, and disconnect."""
        self._remove_filter()
        self.mpv.terminate()


class FS42Client:
    """Talks to the FieldStation42 server API."""

    def __init__(self, base_url=FS42_URL, api_key=FS42_API_KEY, timeout=2.0):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def _get(self, path):
        request = urllib.request.Request(self.base_url + path, headers={"X-API-Key": self.api_key})
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            return json.load(response)

    def channel_positions(self, minimum=DIAL_MIN, maximum=DIAL_MAX):
        """Channel numbers that fall on the dial, sorted."""
        channels = self._get("/summary/channels")["channels"]
        return sorted(c["channel_number"] for c in channels if minimum <= c["channel_number"] <= maximum)

    def tune(self, channel_number):
        return self._get(f"/player/channels/{int(channel_number)}")

    def volume(self, up):
        """One relative volume step (FS42 moves the system volume 2%, and stops at 0 and 100)."""
        return self._get("/player/volume/up" if up else "/player/volume/down")


class VolumeWorker:
    """Sends volume clicks to FS42 one at a time on a background thread,
    so the tuning loop never waits on FS42 (or the amixer it runs)."""

    def __init__(self, fs42):
        self.fs42 = fs42
        self.error = None           # last failure, for display; cleared by the next success
        self._pending = 0           # net clicks not yet sent (+ up, - down)
        self._running = True
        self._wake = threading.Condition()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def add(self, steps):
        if steps:
            with self._wake:
                self._pending += steps
                self._wake.notify()

    def _run(self):
        while True:
            with self._wake:
                while self._running and self._pending == 0:
                    self._wake.wait()
                if not self._running:
                    return
                up = self._pending > 0
                self._pending += -1 if up else 1
            try:
                self.fs42.volume(up)
                self.error = None
            except Exception as e:
                self.error = f"FS42 volume {'up' if up else 'down'} failed: {e}"
                with self._wake:
                    self._pending = 0   # FS42 is unhappy: don't pile up a backlog of clicks

    def stop(self):
        with self._wake:
            self._running = False
            self._wake.notify()
        self._thread.join(timeout=3.0)


def knob_to_dial(raw):
    """Map a raw tuning knob reading onto the dial, using the calibration constants."""
    fraction = (raw - TUNE_RAW_MIN) / (TUNE_RAW_MAX - TUNE_RAW_MIN)
    fraction = max(0.0, min(1.0, fraction))
    if TUNE_REVERSED:
        fraction = 1.0 - fraction
    return DIAL_MIN + fraction * (DIAL_MAX - DIAL_MIN)


def lamp_state(seconds_on):
    """(brightness, flicker) for the dial lamp: glows up from dark over LAMP_WARMUP_SECONDS."""
    warmth = min(1.0, seconds_on / LAMP_WARMUP_SECONDS) if LAMP_WARMUP_SECONDS > 0 else 1.0
    return LAMP_BRIGHTNESS * warmth, LAMP_FLICKER


_last_status_log = 0.0


def show_status(position, strength, channel, drift, powered, chassis=None):
    """One status line: rewritten in place on a terminal, rate-limited lines otherwise (e.g. a service log)."""
    global _last_status_log
    tuned = f"ch {channel}" if channel is not None else "-"
    line = (f"Dial: {position:6.2f}  signal: {strength:.2f}  drift: {drift:+.2f}  FS42: {tuned:<6}"
            f"  power: {'on ' if powered else 'off'}")
    if chassis is not None:
        link = "up" if chassis.connected else "--"
        line += f"  tune: {chassis.tune_raw}  pico: {link}"
    if sys.stdout.isatty():
        print(f"\r{line}\033[K", end="", flush=True)
    elif time.monotonic() - _last_status_log >= STATUS_LOG_SECONDS:
        print(line, flush=True)
        _last_status_log = time.monotonic()


def _raise_keyboard_interrupt(_signum, _frame):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description="Analog radio tuner for FieldStation42")
    parser.add_argument("--ui", action="store_true",
                        help="tune with the arrow keys and show the dial face (no Pico needed)")
    parser.add_argument("--warmup", type=float, default=WARMUP_SECONDS, metavar="SECONDS",
                        help=f"warm-up drift time (default {WARMUP_SECONDS}; 0 = no drift)")
    args = parser.parse_args()

    if args.ui and not sys.stdin.isatty():
        sys.exit("--ui needs a real terminal (TTY) to read arrow keys. "
                 "Run it from a terminal, or enable 'Emulate terminal in output console' in the IDE run config.")
    signal.signal(signal.SIGTERM, _raise_keyboard_interrupt)  # stop cleanly as a service too

    try:
        mixer = StaticMixer(phantom_layers=[phantom_layer_name(p) for p in PHANTOMS])
    except FileNotFoundError as e:
        sys.exit(f"Missing layer file ({e.filename}). Run build_layers.py first.")

    chassis = None
    if not args.ui:
        from chassis import PicoChassis
        try:
            chassis = PicoChassis(CHASSIS_SERIAL_PORT, CHASSIS_SERIAL_BAUD)
        except Exception as e:
            sys.exit(f"Could not open the chassis serial port {CHASSIS_SERIAL_PORT}: {e}")

    station = None
    waited = False
    try:
        while station is None:
            try:
                station = StationAudio()
            except (FileNotFoundError, ConnectionRefusedError):
                # socket not there yet, or left over from an mpv that's gone
                print(f"\rWaiting for mpv at {MPV_SOCKET} (Ctrl-C to quit)...", end="", flush=True)
                waited = True
                time.sleep(0.5)
    except KeyboardInterrupt:
        if chassis:
            chassis.close()
        sys.exit("\nGave up waiting for mpv.")
    if waited:
        print(" connected.")

    fs42 = FS42Client()
    try:
        positions = fs42.channel_positions()
    except Exception as e:
        sys.exit(f"Could not get channels from FS42 at {FS42_URL}: {e}")
    if not positions:
        print(f"No FS42 channels between {DIAL_MIN} and {DIAL_MAX}; using DEFAULT_CHANNEL_POSITIONS")
        positions = DEFAULT_CHANNEL_POSITIONS
    if not args.ui:
        print(f"Stations on the dial: {positions}")

    dial = Dial(stations=positions, drift=TuningDrift(seconds=args.warmup))
    for p in dial.phantom_overlaps():
        print(f"Warning: phantom at {p['position']} ({p['source']}) overlaps a real station's range")
    tuned_channel = None  # what we last asked FS42 to play
    strength = dial.signal_strength()
    mixer.set_signal(strength)
    mixer.set_phantoms(dial.phantom_strengths())
    station.set_signal(strength)
    sent_strength = strength  # what mpv last got

    volume = VolumeWorker(fs42)
    powered = True            # the fake power switch (push the volume knob); starts on
    last_volume_error = None

    fd = old_settings = None
    live = None
    display = None
    message = None

    def show():
        if live:
            debug = {
                "dial": dial.position,
                "signal": strength,
                "drift": dial.drift.offset,
                "fs42": tuned_channel,
                "phantom": max(dial.phantom_strengths().values(), default=0.0) if powered else 0.0,
                "power": powered,
            }
            live.update(display.render(dial.position, message, debug), refresh=True)
        else:
            show_status(dial.position, strength, tuned_channel, dial.drift.offset, powered, chassis)

    def report(text):
        """An error: on the dial face's message line, or printed on its own line."""
        nonlocal message
        if live:
            message = text
        else:
            print(f"\n{text}")

    try:
        mixer.start()
        if args.ui:
            fd = sys.stdin.fileno()
            old_settings = termios.tcgetattr(fd)
            tty.setcbreak(fd)
            from rich.live import Live
            from tuner_ui import TunerDisplay
            display = TunerDisplay(DIAL_MIN, DIAL_MAX)
            live = Live(display.render(dial.position), console=display.console, auto_refresh=False)
            live.start()
        else:
            print("Tuning from the slide pot; push the volume knob for power. Ctrl-C to quit")
        show()
        powered_on = last_tick = time.monotonic()
        last_knobs = None

        while True:
            now = time.monotonic()
            elapsed = now - last_tick
            last_tick = now

            # --- Connection Check ---
            if not station.connected:
                report("Connection lost to mpv. Retrying...")
                time.sleep(1)
                try:
                    station.close()
                    station = StationAudio()
                    station.connected = True
                    report("Reconnected to mpv.")
                except Exception:
                    pass # Just loop again and try next second
                continue
            # -------------------------

            # read the controls
            if args.ui:
                direction, volume_steps, presses, quit_requested = parse_keys(read_keys())
                if quit_requested:
                    break
                moved = dial.tune(direction)
                knobs_changed = False
            else:
                volume_steps = chassis.take_volume_steps()
                presses = chassis.take_presses()
                knobs = (chassis.tune_raw, chassis.connected)
                knobs_changed = knobs != last_knobs
                last_knobs = knobs
                moved = chassis.tune_raw is not None and dial.set_position(knob_to_dial(chassis.tune_raw))

            # fake power: two presses within one tick cancel out
            power_changed = presses % 2 == 1
            if power_changed:
                powered = not powered
                mixer.set_power(powered)
                if powered:
                    dial.drift = TuningDrift(seconds=args.warmup)   # a cold set again
                    powered_on = now
                else:
                    strength = 0.0
                    station.set_signal(0.0)   # our filter only: mpv and system volume untouched
                    sent_strength = 0.0

            drifted = False
            if powered:
                drifted = dial.drift.update(elapsed)
                volume.add(volume_steps)
            # (while off, the dial still moves but nothing listens, and volume clicks are dropped)

            if chassis:
                chassis.send_lamp(*lamp_state(now - powered_on)) if powered else chassis.send_lamp(0.0, LAMP_FLICKER)

            if powered and (moved or drifted or power_changed):
                strength = dial.signal_strength()
                mixer.set_signal(strength)
                mixer.set_phantoms(dial.phantom_strengths())

                # mpv: every dial move, but drift only when it adds up (or has just settled)
                settled = dial.drift.offset == 0.0
                if (moved or power_changed or abs(strength - sent_strength) >= MPV_MIN_CHANGE
                        or (settled and strength != sent_strength)):
                    station.set_signal(strength)
                    sent_strength = strength

                # entering a station's range: have FS42 switch to it while it's still quiet
                nearest = dial.nearest_station()
                if strength > 0 and nearest != tuned_channel:
                    try:
                        fs42.tune(nearest)
                        tuned_channel = nearest
                        message = None
                    except Exception as e:
                        report(f"FS42 tune to {nearest} failed: {e}")

            volume_error = volume.error
            new_error = volume_error is not None and volume_error != last_volume_error
            if new_error:
                report(volume_error)
            last_volume_error = volume_error

            if moved or drifted or knobs_changed or power_changed or new_error:
                show()

            time.sleep(TICK_SECONDS)
    except KeyboardInterrupt:
        pass
    finally:
        if live:
            live.stop()
        mixer.stop()
        volume.stop()
        station.close()
        if chassis:
            chassis.close()
        if old_settings is not None:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
        print()


if __name__ == "__main__":
    main()
