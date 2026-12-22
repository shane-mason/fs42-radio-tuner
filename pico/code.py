"""Radio chassis controller for the FS42 analog tuner (CircuitPython, Raspberry Pi Pico or Pico 2).

Reads the tuning pot and the volume/power encoder, and drives the dial lamp (APA102 / DotStar stick).
Talks to the Pi over UART with plain text lines:

    Pico -> Pi:  K <tune>                   raw tuning knob value, 0-65535 (smoothed)
    Pico -> Pi:  V <+n|-n>                  volume encoder clicks since the last V line
    Pico -> Pi:  P                          power button pressed
    Pi -> Pico:  L <brightness> <flicker>   lamp target, each 0-1

Debug output goes to the USB serial console (print).
"""
import math
import random
import time

import analogio
import board
import busio
import keypad
import rotaryio
import adafruit_dotstar

# --- pins: change these to suit your wiring ---
TUNE_PIN = board.GP26           # ADC0
ENCODER_A_PIN = board.GP4       # volume encoder A ...
ENCODER_B_PIN = board.GP5       # ... and B: must be neighbouring GPIOs (rotaryio on Pico / Pico 2)
POWER_BUTTON_PIN = board.GP6    # encoder push switch (other leg to GND)
LAMP_CLOCK_PIN = board.GP2      # DotStar CI (SPI0 SCK)
LAMP_DATA_PIN = board.GP3       # DotStar DI (SPI0 MOSI)
UART_TX_PIN = board.GP0         # -> Pi GPIO 15 (RXD)
UART_RX_PIN = board.GP1         # <- Pi GPIO 14 (TXD)
UART_BAUD = 115200

# --- lamp ---
LAMP_COUNT = 8                  # LEDs on the stick
LAMP_COLOR = (255, 100, 15)     # warm orange at full level
LAMP_EASE_PER_SECOND = 0.5      # how fast the lamp follows a new brightness (fraction of range)
FLICKER_SPEED = 0.25            # 0-1: how quickly each LED's flicker wanders
LINK_TIMEOUT = 3.0              # seconds without a lamp message before fading out

# --- knobs ---
KNOB_SAMPLES = 32               # ADC reads averaged per measurement
KNOB_SMOOTHING = 0.3            # 0-1: weight of the newest measurement (lower = smoother, slower)
KNOB_DEADBAND = 24              # raw units a knob must move before we send it
HEARTBEAT_SECONDS = 0.5         # send the tuning knob at least this often, even if unchanged
ENCODER_DIVISOR = 4             # encoder counts per click (try 2 if one click moves 2 steps or every other click is lost)
ENCODER_REVERSED = False        # True if clockwise turns the volume down

FRAME_SECONDS = 0.02            # main loop period
DEBUG_SECONDS = 1.0             # debug print period


tune_in = analogio.AnalogIn(TUNE_PIN)
volume_encoder = rotaryio.IncrementalEncoder(ENCODER_A_PIN, ENCODER_B_PIN, divisor=ENCODER_DIVISOR)
power_button = keypad.Keys((POWER_BUTTON_PIN,), value_when_pressed=False, pull=True)  # debounced
uart = busio.UART(UART_TX_PIN, UART_RX_PIN, baudrate=UART_BAUD, timeout=0)
lamp = adafruit_dotstar.DotStar(LAMP_CLOCK_PIN, LAMP_DATA_PIN, LAMP_COUNT, brightness=1.0, auto_write=False)


def read_knob(knob):
    return sum(knob.value for _ in range(KNOB_SAMPLES)) / KNOB_SAMPLES


def pixel_for(level):
    """A pixel at 0-1 level, using the APA102's 5-bit brightness together with the colour
    so dim levels stay smooth instead of stepping."""
    if level <= 0.0:
        return (0, 0, 0, 0.0)
    level = min(level, 1.0)
    global_level = max(1, math.ceil(level * 31))          # 1..31
    scale = level * 31 / global_level                     # remaining fine control, 0..1
    r, g, b = (int(c * scale) for c in LAMP_COLOR)
    return (r, g, b, (global_level + 0.5) / 31)           # +0.5 so the library's int() lands on global_level


def parse_lamp(line):
    """'L 0.85 0.10' -> (0.85, 0.10), or None."""
    parts = line.split()
    if len(parts) == 3 and parts[0] == "L":
        try:
            return float(parts[1]), float(parts[2])
        except ValueError:
            pass
    return None


def main():
    tune = read_knob(tune_in)
    sent_tune = None
    last_sent = 0.0
    sent_clicks = volume_encoder.position   # encoder count already reported
    presses = 0

    target_brightness = 0.0
    flicker = 0.0
    brightness = 0.0
    wobble = [0.0] * LAMP_COUNT
    last_lamp_message = None

    rx_buffer = b""
    last_debug = 0.0
    last_frame = time.monotonic()
    print("chassis: started")

    while True:
        now = time.monotonic()
        elapsed = now - last_frame
        last_frame = now

        # tuning knob: average, smooth, and send when it moves (or as a heartbeat)
        tune += (read_knob(tune_in) - tune) * KNOB_SMOOTHING
        if sent_tune is None or abs(tune - sent_tune) >= KNOB_DEADBAND or now - last_sent >= HEARTBEAT_SECONDS:
            uart.write(f"K {int(tune)}\n".encode())
            sent_tune, last_sent = tune, now

        # volume encoder: send the clicks turned since last time
        clicks = volume_encoder.position
        if clicks != sent_clicks:
            steps = clicks - sent_clicks
            if ENCODER_REVERSED:
                steps = -steps
            uart.write(f"V {steps:+d}\n".encode())
            sent_clicks = clicks

        # power button: report each press; the Pi decides what it means
        event = power_button.events.get()
        while event:
            if event.pressed:
                uart.write(b"P\n")
                presses += 1
                print("chassis: power button pressed")
            event = power_button.events.get()

        # lamp messages from the Pi
        waiting = uart.in_waiting
        if waiting:
            rx_buffer += uart.read(waiting) or b""
            while b"\n" in rx_buffer:
                line, rx_buffer = rx_buffer.split(b"\n", 1)
                lamp_state = parse_lamp(line.decode("ascii", "ignore"))
                if lamp_state:
                    if last_lamp_message is None:
                        print("chassis: link up")
                    target_brightness, flicker = lamp_state
                    last_lamp_message = now
            rx_buffer = rx_buffer[-64:]  # never let junk pile up

        if last_lamp_message is not None and now - last_lamp_message > LINK_TIMEOUT:
            print("chassis: link lost, fading lamp")
            target_brightness = 0.0
            last_lamp_message = None

        # lamp: ease toward the target, then let each LED wobble a little
        step = LAMP_EASE_PER_SECOND * elapsed
        brightness += max(-step, min(step, target_brightness - brightness))
        for i in range(LAMP_COUNT):
            wobble[i] += (random.random() - wobble[i]) * FLICKER_SPEED
            lamp[i] = pixel_for(brightness * (1.0 - flicker * wobble[i]))
        lamp.show()

        if now - last_debug >= DEBUG_SECONDS:
            link = "up" if last_lamp_message is not None else "down"
            print(f"tune {int(tune):5d}  volume clicks {volume_encoder.position:+d}  presses {presses}"
                  f"  lamp {brightness:.2f}->{target_brightness:.2f}  flicker {flicker:.2f}  link {link}")
            last_debug = now

        time.sleep(FRAME_SECONDS)


main()
