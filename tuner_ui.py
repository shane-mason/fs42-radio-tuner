"""Terminal dial face for the analog tuner: a plain scale and a needle, plus an optional debug line."""
from rich.console import Console, Group
from rich.text import Text

NEEDLE_STYLE = "bold"
DEBUG_BAR_WIDTH = 10


class TunerDisplay:
    """Draws the dial face. Knows only the dial range and where the needle is."""

    def __init__(self, minimum, maximum, console=None):
        self.minimum = minimum
        self.maximum = maximum
        self.console = console or Console()
        # printed like the real dial: the ends, plus every multiple of 10 in between
        self.labels = [minimum] + [v for v in range(minimum + 1, maximum) if v % 10 == 0] + [maximum]

    def _column(self, value, width):
        return round((value - self.minimum) / (self.maximum - self.minimum) * (width - 1))

    def _scale_row(self, width):
        row = [" "] * width
        for value in self.labels:
            text = str(value)
            start = min(max(0, self._column(value, width) - len(text) // 2), width - len(text))
            if all(c == " " for c in row[max(0, start - 1):start + len(text) + 1]):  # skip if crowded
                row[start:start + len(text)] = text
        return Text("".join(row))

    def _tick_row(self, width):
        row = ["."] * width
        for value in self.labels:
            row[self._column(value, width)] = "|"
        return Text("".join(row))

    def _needle_row(self, position, width):
        col = self._column(position, width)
        return Text(" " * col + "^", style=NEEDLE_STYLE)

    @staticmethod
    def _debug_row(debug):
        """PWR ON   DIAL 101.25  SIG 0.52 [#####.....]  DRIFT -0.84  CH 104  PH 0.00"""
        signal = debug["signal"]
        filled = round(signal * DEBUG_BAR_WIDTH)
        bar = "#" * filled + "." * (DEBUG_BAR_WIDTH - filled)
        channel = str(debug["fs42"]) if debug["fs42"] is not None else "-"
        power = "ON " if debug.get("power", True) else "OFF"
        return Text(
            f"PWR {power}  DIAL {debug['dial']:6.2f}  SIG {signal:.2f} [{bar}]  "
            f"DRIFT {debug['drift']:+.2f}  CH {channel:<4}  PH {debug['phantom']:.2f}"
        )

    def render(self, position, message=None, debug=None):
        """debug, if given: dict with dial, signal, drift, fs42 (channel or None), phantom and power."""
        width = max(20, self.console.width - 2)
        rows = [self._scale_row(width), self._tick_row(width), self._needle_row(position, width)]
        if debug:
            rows.append(self._debug_row(debug))
        if message:
            rows.append(Text(message))
        rows.append(Text("</> tune  ^/v volume  space power  q quit"))
        return Group(*rows)
