
import os
import subprocess
import wave

import numpy as np

SAMPLE_RATE = 48000
LAYER_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "layers")

# Philco Transitone-ish speaker band
BAND_LOW_HZ = 150
BAND_HIGH_HZ = 4000

HISS_SECONDS = 30
CRACKLE_SECONDS = 30
HUM_SECONDS = 1

# Phantoms: narrower than a tuned station, so they sound far away
PHANTOM_LOW_HZ = 300
PHANTOM_HIGH_HZ = 2500
PHANTOM_FADE_PERIODS = (3.0, 15.0)    # seconds per swell/sink
PHANTOM_FADE_FLOOR = 0.25             # deepest fade (faint, but still there)
PHANTOM_LOOP_CROSSFADE = 0.5          # seconds

rng = np.random.default_rng()


def band_shape(freqs, low_hz=BAND_LOW_HZ, high_hz=BAND_HIGH_HZ):
    """Smooth 2nd-order-ish band-pass magnitude response."""
    f = np.maximum(freqs, 1e-6)
    highpass = 1.0 / np.sqrt(1.0 + (low_hz / f) ** 4)
    lowpass = 1.0 / np.sqrt(1.0 + (f / high_hz) ** 4)
    return highpass * lowpass


def apply_spectrum(samples, pink=False, low_hz=BAND_LOW_HZ, high_hz=BAND_HIGH_HZ):
    """Band-shape a signal (optionally with a pink tilt) via FFT. Circular, so it loops."""
    n = len(samples)
    spectrum = np.fft.rfft(samples)
    freqs = np.fft.rfftfreq(n, 1.0 / SAMPLE_RATE)
    shape = band_shape(freqs, low_hz, high_hz)
    if pink:
        shape = shape / np.sqrt(np.maximum(freqs, 20.0))
    shape[0] = 0.0  # no DC
    return np.fft.irfft(spectrum * shape, n=n)


def normalize(samples, peak=0.9):
    return samples * (peak / np.max(np.abs(samples)))


def shape_noise(n):
    """Pinkish, band-limited noise of length n."""
    return apply_spectrum(rng.standard_normal(n), pink=True)


def make_hiss():
    return normalize(shape_noise(SAMPLE_RATE * HISS_SECONDS))


def add_burst(buf, start, amplitude, tau_seconds):
    """Add a short exponentially decaying noise burst, wrapping around the buffer end."""
    length = int(tau_seconds * 5 * SAMPLE_RATE) + 1
    t = np.arange(length) / SAMPLE_RATE
    burst = rng.standard_normal(length) * np.exp(-t / tau_seconds) * amplitude
    idx = (start + np.arange(length)) % len(buf)
    np.add.at(buf, idx, burst)


def make_crackle():
    n = SAMPLE_RATE * CRACKLE_SECONDS
    buf = np.zeros(n)

    # small ticks: frequent, quiet
    for _ in range(rng.poisson(8 * CRACKLE_SECONDS)):
        add_burst(buf, rng.integers(n), rng.exponential(0.15), rng.uniform(0.0003, 0.001))

    # pops: less frequent, louder, a bit longer
    for _ in range(rng.poisson(0.6 * CRACKLE_SECONDS)):
        add_burst(buf, rng.integers(n), rng.uniform(0.5, 1.0), rng.uniform(0.001, 0.004))

    # clusters: a lightning burst of several crackles in quick succession
    for _ in range(rng.poisson(0.15 * CRACKLE_SECONDS)):
        start = rng.integers(n)
        for _ in range(rng.integers(3, 9)):
            offset = int(rng.uniform(0, 0.08) * SAMPLE_RATE)
            add_burst(buf, start + offset, rng.uniform(0.3, 1.0), rng.uniform(0.0005, 0.006))

    return normalize(apply_spectrum(buf))


def make_hum():
    t = np.arange(SAMPLE_RATE * HUM_SECONDS) / SAMPLE_RATE
    hum = (0.5 * np.sin(2 * np.pi * 60 * t)
           + 0.3 * np.sin(2 * np.pi * 120 * t)
           + 0.15 * np.sin(2 * np.pi * 180 * t)
           + 0.05 * np.sin(2 * np.pi * 240 * t))
    return normalize(hum)


def decode_audio(path):
    """Decode any audio file ffmpeg can read to mono float samples at SAMPLE_RATE."""
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", path, "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "-"],
        check=True, capture_output=True,
    ).stdout
    return np.frombuffer(raw, dtype="<i2").astype(np.float64) / 32768.0


def fading_envelope(n):
    """Slow random swells and sinks, built from a few sines with whole cycles over n so it loops."""
    seconds = n / SAMPLE_RATE
    t = np.arange(n) / n
    wave_sum = np.zeros(n)
    for _ in range(3):
        cycles = max(1, round(seconds / rng.uniform(*PHANTOM_FADE_PERIODS)))
        wave_sum += np.sin(2 * np.pi * cycles * t + rng.uniform(0, 2 * np.pi))
    level = (wave_sum - wave_sum.min()) / (wave_sum.max() - wave_sum.min())  # 0..1
    return PHANTOM_FADE_FLOOR + (1.0 - PHANTOM_FADE_FLOOR) * level ** 2  # squared: lingers low, then swells


def loop_crossfade(samples):
    """Blend the tail into the head (equal power) so the clip loops without a seam."""
    xf = min(int(PHANTOM_LOOP_CROSSFADE * SAMPLE_RATE), len(samples) // 4)
    fade = np.linspace(0.0, np.pi / 2, xf)
    head = samples[:xf] * np.sin(fade) + samples[-xf:] * np.cos(fade)
    return np.concatenate([head, samples[xf:-xf]])


def make_phantom(source):
    audio = loop_crossfade(decode_audio(source))
    audio = apply_spectrum(audio, low_hz=PHANTOM_LOW_HZ, high_hz=PHANTOM_HIGH_HZ)
    return normalize(audio * fading_envelope(len(audio)))


def write_wav(path, samples):
    data = (np.clip(samples, -1.0, 1.0) * 32767).astype("<i2")
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(data.tobytes())


def main():
    from analog_radio_tuner import PHANTOMS, phantom_layer_name

    os.makedirs(LAYER_DIR, exist_ok=True)
    for name, make in (("hiss", make_hiss), ("crackle", make_crackle), ("hum", make_hum)):
        path = os.path.join(LAYER_DIR, f"{name}.wav")
        write_wav(path, make())
        print(f"wrote {path}")

    here = os.path.dirname(os.path.abspath(__file__))
    for phantom in PHANTOMS:
        source = os.path.join(here, phantom["source"])
        if not os.path.exists(source):
            print(f"skipped phantom at {phantom['position']}: {phantom['source']} not found")
            continue
        path = os.path.join(LAYER_DIR, f"{phantom_layer_name(phantom)}.wav")
        write_wav(path, make_phantom(source))
        print(f"wrote {path}")


if __name__ == "__main__":
    main()
