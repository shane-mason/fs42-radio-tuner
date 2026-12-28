import board
import rotaryio
import time

# Pins from pico/code.py
ENCODER_A_PIN = board.GP4
ENCODER_B_PIN = board.GP5
ENCODER_DIVISOR = 4

# Initialize the encoder
volume_encoder = rotaryio.IncrementalEncoder(ENCODER_A_PIN, ENCODER_B_PIN, divisor=ENCODER_DIVISOR)

print("--- Encoder Debug Script ---")
print(f"A Pin: {ENCODER_A_PIN}")
print(f"B Pin: {ENCODER_B_PIN}")
print(f"Divisor: {ENCODER_DIVISOR}")
print("Rotate the encoder to see position changes...")
print("Press Ctrl+C to stop.")

try:
    while True:
        print(f"Position: {volume_encoder.position}")
        time.sleep(0.1)
except KeyboardInterrupt:
    print("\nDebug script stopped.")
