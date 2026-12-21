"""Pi side of the Pico link: knob and button messages in, lamp state out."""
import threading
import time

import serial

LINK_TIMEOUT = 2.0          # seconds without a message before we call the Pico gone
LAMP_MIN_CHANGE = 0.005     # only resend the lamp when it changes at least this much...
LAMP_RESEND_SECONDS = 1.0   # ...or this often, so the Pico knows we're alive


class PicoChassis:
    """Reads the tuning knob, volume clicks and power presses from the Pico on a background
    thread; sends it lamp state."""

    def __init__(self, port, baud):
        self.tune_raw = None        # latest tuning knob reading (None until the first message)
        self.bad_lines = 0
        self._volume_steps = 0      # clicks and presses not yet taken by the main loop
        self._presses = 0
        self._lock = threading.Lock()
        self._last_seen = None
        self._last_lamp = None
        self._last_lamp_sent = 0.0
        self._running = True
        self._serial = serial.Serial(port, baud, timeout=0.2)
        self._thread = threading.Thread(target=self._read_loop, daemon=True)
        self._thread.start()

    @property
    def connected(self):
        return self._last_seen is not None and time.monotonic() - self._last_seen < LINK_TIMEOUT

    def _read_loop(self):
        while self._running:
            try:
                line = self._serial.readline()
            except serial.SerialException:
                break
            if line:
                self._handle(line.decode("ascii", "ignore").strip())

    def _handle(self, line):
        parts = line.split()
        try:
            if len(parts) == 2 and parts[0] == "K":
                self.tune_raw = int(parts[1])
            elif len(parts) == 2 and parts[0] == "V":
                steps = int(parts[1])
                with self._lock:
                    self._volume_steps += steps
            elif parts == ["P"]:
                with self._lock:
                    self._presses += 1
            else:
                raise ValueError(line)
            self._last_seen = time.monotonic()
        except ValueError:
            if line:
                self.bad_lines += 1

    def take_volume_steps(self):
        """Volume clicks (+ up, - down) since the last call."""
        with self._lock:
            steps, self._volume_steps = self._volume_steps, 0
        return steps

    def take_presses(self):
        """Power button presses since the last call."""
        with self._lock:
            presses, self._presses = self._presses, 0
        return presses

    def send_lamp(self, brightness, flicker):
        """Send lamp state if it changed enough, or it's time for a keep-alive."""
        state = (brightness, flicker)
        now = time.monotonic()
        changed = (self._last_lamp is None
                   or any(abs(a - b) >= LAMP_MIN_CHANGE for a, b in zip(state, self._last_lamp)))
        if changed or now - self._last_lamp_sent >= LAMP_RESEND_SECONDS:
            self._serial.write(f"L {brightness:.3f} {flicker:.3f}\n".encode("ascii"))
            self._last_lamp = state
            self._last_lamp_sent = now

    def close(self):
        """Turn the lamp off and stop reading."""
        try:
            self._serial.write(b"L 0 0\n")
            self._serial.flush()
        except serial.SerialException:
            pass
        self._running = False
        self._thread.join(timeout=1.0)
        self._serial.close()
