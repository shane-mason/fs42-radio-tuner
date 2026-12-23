# fs42-radio-tuner

An analog radio dial for [FieldStation42](https://fieldstation42.com), modeled on a 1950 Philco Transitone.

Sliding the tuning knob moves across an AM dial (55–160, i.e. 550–1600 kHz). Between stations you hear static: hiss, crackle and a little mains hum. As you get close to a station, FieldStation42 switches to it while it's still quiet. It then fades in, muffled and distorted at first, and comes in clear as you land on it. While the set warms up, stations sit slightly off their marks and drift into place. Faint "phantom" stations that never come in clearly sit between the real ones.

## How it works

- **Signal strength** (0–1) comes from the distance between the dial and the nearest station. It eases in over `STATION_WIDTH` dial units.
- **Station audio** is FS42's own mpv. The tuner installs one labeled audio filter (`@tuner`) and adjusts it live over mpv's IPC socket. Signal strength drives the filter's volume, its bandwidth (lowpass/highpass) and its harshness (soft clipping). mpv's own volume and the system volume are never touched.
- **Static** is mixed by the tuner itself from pre-built layer files (hiss, crackle, hum, phantoms) and played through `sounddevice`. Like a real set's AVC (automatic volume control), the static is loud between stations and pushed down under a strong one.
- **Phantoms** are distant-sounding recordings fixed at dial positions you choose. They're narrow, capped in strength, and fade in and out on their own.
- **Warm-up drift:** at power-on every station sits `WARMUP_OFFSET` units off its mark, and drifts back linearly over `WARMUP_SECONDS`.
- **The chassis** is a Raspberry Pi Pico running CircuitPython. It reads the knobs and drives the dial lamp, an APA102 LED stick that glows up as the set warms and flickers slightly. It talks to the Pi over UART.

## Hardware

- Raspberry Pi Zero 2 W running Raspberry Pi OS Lite, with FieldStation42 in headless mode
- MAX98357A I2S class-D amp plus a speaker
- Raspberry Pi Pico or Pico 2 running CircuitPython (same pinout; everything here works on both)
- 10k linear slide pot for tuning (B10K, 100 mm travel)
- Rotary encoder with a push switch (5 pins, with clicks) for volume and power
- SparkFun Lumenati 8-stick (APA102C / DotStar)
- Schottky diode (e.g. 1N5817) on the Pico's power feed (see below)
- Optional: 74AHCT125 level shifter for the LED data/clock lines

## Build it step by step

Build and test one piece at a time. Each step ends with a check; don't move on until it passes, so when something breaks you know which piece it is. The Pi's header pins won't go in a breadboard: use female-to-male jumpers from the Pi to the breadboard.

Every pin is set by a constant: Pico pins at the top of `pico/code.py`, and Pi-side serial settings at the top of `analog_radio_tuner.py`. Move things wherever makes the wiring neat.

### Part 1: audio (Pi → amp → speaker)

**Step 1. Prepare the Pi.** Install Raspberry Pi OS Lite, then:
```
sudo apt install python3-venv libportaudio2 ffmpeg alsa-utils
```
Use a solid 5V supply rated 2.5 A or more. The amp draws current in bursts, and a weak supply makes the Zero crackle or reboot.

**Step 2. Wire the amp** with the Pi powered off.

| MAX98357A | Pi |
|---|---|
| Vin | 5V (pin 4) |
| GND | GND (pin 6) |
| BCLK | GPIO 18 (pin 12) |
| LRC | GPIO 19 (pin 35) |
| DIN | GPIO 21 (pin 40) |
| GAIN | leave unconnected for now |
| SD | leave unconnected |

- **Speaker** (4–8 Ω) goes on the amp's + and − terminals. Never connect either speaker wire to ground: the outputs are bridged.
- **GAIN** sets the amp's gain: unconnected 9 dB, to GND 12 dB, to Vin 6 dB, through 100k to GND 15 dB, through 100k to Vin 3 dB. Start unconnected and change it if the set is too quiet or distorts at full volume.
- **SD** unconnected lets the board's pull-up mix left and right into mono, which is what we want. Pulled to GND, the amp shuts down.

**Step 3. Turn on I2S.** Add this to `/boot/firmware/config.txt` and reboot (the UART lines come later, in Part 3):
```
dtoverlay=max98357a
```
*Check:* `aplay -l` lists the amp, usually as `card 1: MAX98357A`. HDMI audio usually takes card 0. Note the name in the first brackets; the steps below assume `MAX98357A`.

**Step 4. Test the amp directly.**
```
speaker-test -D hw:CARD=MAX98357A,DEV=0 -c 2 -r 48000 -t sine -f 440
```
*Check:* a steady tone. Ctrl-C to stop.
- **Silence:** check BCLK, LRC and DIN aren't swapped, and that Vin has 5V.
- **Distorted or cutting out:** suspect the power supply, or lower GAIN.

**Step 5. Let everything share the amp, with a volume control.** The MAX98357A has no mixer or volume control of its own. This `/etc/asound.conf` adds both: `dmix` lets mpv and the tuner play at once, and `softvol` gives FieldStation42 a `Master` volume to adjust. It names the card instead of using its number, because card numbers can change (HDMI audio keeps working for testing).
```
pcm.!default {
    type plug
    slave.pcm "softvol"
}
pcm.softvol {
    type softvol
    slave.pcm "dmixer"
    control { name "Master"; card MAX98357A }
}
pcm.dmixer {
    type dmix
    ipc_key 1024
    ipc_perm 0666
    slave { pcm "hw:CARD=MAX98357A,DEV=0"; rate 48000; channels 2 }
}
ctl.!default { type hw card MAX98357A }
```
*Check:*
- `speaker-test -c 2 -t wav` says "front left", "front right" through the speaker (both come out of the one speaker).
- `amixer -M sset Master 50%` makes it quieter. The `Master` control only appears after something has played through the default device, so run `speaker-test` first.
- Two `speaker-test -c 2 -t sine` at once both play, with no "device busy" error.

Pi OS Lite has no PulseAudio or PipeWire, so mpv and the tuner both play through this ALSA default. If you install either, they'll take over and this setup won't apply.

### Part 2: the tuner

**Step 6. Install the tuner.**
```
./install.sh                     # creates ./env and installs requirements.txt
env/bin/python build_layers.py   # builds the static (and phantom) layers into layers/
```
`layers/` and `samples/` are git-ignored. Rebuild the layers after changing `PHANTOMS` or replacing a sample (see [Phantom stations](#phantom-stations)).

- **`OSError: PortAudio library not found`:** sounddevice needs the system PortAudio library, which pip can't install. Run `sudo apt install libportaudio2` (it's in step 1). No need to reinstall the env afterwards.

**Step 7. Hear the static.**
```
aplay layers/hiss.wav
aplay layers/crackle.wav
```
*Check:* hiss, then crackle, from the speaker. The tuner itself needs FieldStation42 running before it makes any sound (next step).

**Step 8. Add FieldStation42.** Set it up headless with channels numbered on the dial (55–160). Set `FS42_URL`, `FS42_API_KEY` and `MPV_SOCKET` at the top of `analog_radio_tuner.py`. Start FS42, then `./run.sh --ui`.

*Check:*
- The dial face appears. If it says it's waiting for mpv, FS42 isn't up yet.
- Arrow keys tune: static between stations, a station fading in as you land on it.
- ↑ ↓ change the volume (through FS42's volume API), for both the station and the static.
- Space switches the set off (everything fades to silence, `PWR OFF`) and back on (the warm-up drift starts again).

FieldStation42's mute won't work with this setup: `softvol` has no mute switch.

### Part 3: the chassis (Pico, knobs, lamp)

**Step 9. Set up the Pico,** on its own, plugged into your computer by USB.
1. Install CircuitPython: download the `.uf2` for your board from circuitpython.org (Pico and Pico 2 have different files), hold BOOTSEL while plugging it in, and copy the file onto it.
2. Install the DotStar library: either `circup install adafruit_dotstar`, or copy `adafruit_dotstar.mpy` and `adafruit_pixelbuf.mpy` from the Adafruit CircuitPython bundle into `CIRCUITPY/lib/`.
3. Copy `pico/code.py` to `CIRCUITPY/code.py`.
4. Open the USB serial console: `tio /dev/ttyACM0`, `screen /dev/ttyACM0 115200`, or Mu.

*Check:* `chassis: started`, then a line every second: `tune … volume clicks … presses … lamp … link down`. The `tune` number wanders while nothing is connected.

**Step 10. Wire the knobs.**

| Tuning pot | Pico |
|---|---|
| End 1 | 3V3 OUT (pin 36) |
| End 2 | AGND (pin 33) |
| Wiper (middle) | GP26 / ADC0 (pin 31) |

| Volume/power encoder | Pico |
|---|---|
| A (one side of the 3-pin row) | GP4 (pin 6) |
| C (middle of the 3-pin row) | GND (pin 8) |
| B (other side of the 3-pin row) | GP5 (pin 7) |
| Switch, either leg (2-pin side) | GP6 (pin 9) |
| Switch, other leg | GND (pin 8 or any GND) |

The Pico's internal pull-ups are used, so no resistors are needed. A and B must be on neighbouring GPIOs.

*Check:* in the console:
- `tune` sweeps from near 0 to near 65535 across the slider's travel, and sits still when you leave it.
- `volume clicks` goes up by one per click turning clockwise, and down turning back. If it runs backwards, set `ENCODER_REVERSED = True` (or swap A and B). If one click moves it by 2, or only every other click counts, change `ENCODER_DIVISOR` (2 instead of 4).
- Pushing the knob prints `chassis: power button pressed`, once per push.

**Step 11. Connect the Pico to the Pi.**
1. Add to `/boot/firmware/config.txt`:
   ```
   enable_uart=1
   dtoverlay=disable-bt     # give GPIO 14/15 the full UART (Bluetooth off)
   ```
2. In `sudo raspi-config` → Interface Options → Serial Port, answer **No** to a login shell over serial and **Yes** to keeping the serial hardware enabled. Reboot. `/dev/serial0` should now exist.
3. Wire it, with the Pi powered off:

   | Pi | Pico |
   |---|---|
   | 5V (pin 2) → **Schottky diode** → | VSYS (pin 39) |
   | GND (pin 14) | GND (pin 38) |
   | GPIO 14 / TXD (pin 8) | GP1 / UART0 RX (pin 2) |
   | GPIO 15 / RXD (pin 10) | GP0 / UART0 TX (pin 1) |

   The diode (e.g. 1N5817, stripe towards the Pico) stops USB's 5V from flowing back into the Pi when the Pico is also plugged into a computer. With the diode you can keep the USB console open. Without one, disconnect the VSYS wire before plugging in USB.

*Check:* start FS42, then `./run.sh` (no `--ui`). The status line shows `pico: up`, and `tune:` changes as you slide the knob. Turning the volume knob changes the volume, and pushing it switches `power:` off and on. The Pico console says `chassis: link up`. If the tuner says it can't open `/dev/serial0`, recheck step 11.2.

**Step 12. Calibrate the tuning knob.** Watch `tune:` in the status line with the slider at each end of its travel. Put those numbers in `TUNE_RAW_MIN` and `TUNE_RAW_MAX`, so the full travel covers 55–160. If the dial runs backwards, set `TUNE_REVERSED = True` rather than swapping wires.

**Step 13. Wire the dial lamp.**

| Lumenati | Connect to |
|---|---|
| VCC | Pi 5V (from the same 5V feed, before or after the diode) |
| GND | GND |
| CI (clock in) | Pico GP2 (pin 4) |
| DI (data in) | Pico GP3 (pin 5) |

APA102s run at 5V, and their datasheet asks for logic above 0.7 × 5V. The Pico's 3.3V signals usually work on short wires. If the LEDs act up, put a 74AHCT125 level shifter on CI and DI.

*Check:* start `./run.sh`. The lamp glows up warm orange over about 15 seconds and flickers slightly. When you quit, it fades out.

### Phantom stations

Put recordings (anything ffmpeg can read) in `samples/`, then list them in `PHANTOMS`:

```python
PHANTOMS = [
    {"position": 66, "source": "samples/sample0.mp3"},
    {"position": 92, "source": "samples/sample1.mp3", "width": 1.0, "cap": 0.2},
]
```

`build_layers.py` narrows each one to sound far away, adds slow fading, and makes it loop without a seam. At startup the tuner warns if a phantom's range overlaps a real station's range.

## Running

```
./run.sh                 # default: tune with the slide pot through the Pico
./run.sh --ui            # tune with the arrow keys and show the dial face (no Pico needed)
./run.sh --warmup 20     # shorter warm-up drift for testing (0 = none)
```

- **Default mode** prints a status line: dial, signal, drift, FS42 channel, power, raw tuning knob value, and Pico link state. Run in a terminal, it updates in place. Run as a service, it logs at most one line a second. It stops cleanly on Ctrl-C or SIGTERM.
- **`--ui`** shows the dial face with a debug line underneath. ← → tune in 0.25 steps, ↑ ↓ change the volume, space is power, `q` quits.
- **Volume:** each click of the encoder (or ↑ ↓) is one step of FieldStation42's volume API, which moves the system volume 2% and stops at 0 and 100. Clicks are sent on a background thread, so spinning fast never stalls the tuning.
- **Power** is a fake on/off. Off fades the static and the station to silence (through the tuner's own filter, not mpv's or the system volume) and puts the lamp out. FS42 keeps playing unheard. The dial still moves while off, but nothing is tuned and volume clicks are ignored. On is a cold start: the lamp glows up again and the warm-up drift starts over. The set starts on.
- If mpv isn't up yet, the tuner waits for its socket.

Calibrate the tuning knob as in step 12.

## Pico ↔ Pi messages

Plain text lines over UART, 115200 baud:

| Direction | Line | Meaning |
|---|---|---|
| Pico → Pi | `K 41230` | tuning knob, raw 0–65535, smoothed. Sent when it moves, and at least every 0.5 s. |
| Pico → Pi | `V +2` | volume encoder clicks since the last `V` line (+ up, − down). Sent when it turns. |
| Pico → Pi | `P` | power button pressed. The Pi keeps the on/off state. |
| Pi → Pico | `L 0.600 0.080` | lamp brightness and flicker, 0–1. Sent when they change, and at least every 1 s. |

If the Pico hears nothing for 3 seconds, it fades the lamp out. When the tuner quits, it sends `L 0 0`.

## Files

| File | What it is |
|---|---|
| `analog_radio_tuner.py` | the tuner: dial, drift, static mixer, mpv control, FS42 client, main loop. All settings are at the top. |
| `chassis.py` | Pi side of the Pico link (`PicoChassis`) |
| `tuner_ui.py` | the `--ui` dial face (rich) |
| `build_layers.py` | builds the static and phantom layer files |
| `pico/code.py` | CircuitPython chassis controller: knobs and lamp |
| `install.sh` / `run.sh` | create the env / start the tuner |
