
import threading
import time

import serial

LINK_TIMEOUT = 2.0          # seconds without a knob message before we call the Pico gone
LAMP_MIN_CHANGE = 0.005     # only resend the lamp when it changes at least this much...
LAMP_RESEND_SECONDS = 1.0   # ...or this often, so the Pico knows we're alive


class PicoChassis:
    """Reads knob values from the Pico on a background thread; sends it lamp state."""

    def __init__(self, port, baud):
        self.tune_raw = None        # latest knob readings (None until the first message)
        self.volume_raw = None
        self.bad_lines = 0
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
        if len(parts) == 3 and parts[0] == "K":
            try:
                self.tune_raw, self.volume_raw = int(parts[1]), int(parts[2])
                self._last_seen = time.monotonic()
                return
            except ValueError:
                pass
        if line:
            self.bad_lines += 1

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
