"""Generate a small teaching dataset with a two-dimensional Ising model.

Run with Python 3 and NumPy. All files are written in the current directory.
Replicas start ordered and use draws from one seeded generator. The simulation
is finite and intentionally small. It does not estimate a critical temperature.
"""
import csv

import numpy as np

L = 32
TEMPERATURES = (1.60, 1.80, 2.00, 2.10, 2.20, 2.25, 2.30, 2.35, 2.40, 2.50, 2.60, 2.80, 3.00, 3.20, 3.40)
REPLICAS = 4
WARMUP = 1000
SAMPLES = 2000
SEED = 731


def simulate():
    # Ferromagnetic nearest neighbors, periodic boundaries, J = k_B = 1.
    temps = np.array(TEMPERATURES)[:, None, None, None]
    rng = np.random.default_rng(SEED)
    spins = np.ones((len(temps), REPLICAS, L, L), dtype=np.int8)
    red = np.indices((L, L)).sum(axis=0) % 2 == 0
    means = np.zeros((len(temps), REPLICAS))
    for sweep in range(WARMUP + SAMPLES):
        for mask in (red, ~red):
            neighbors = sum(np.roll(spins, shift, axis)
                            for axis in (-2, -1) for shift in (-1, 1))
            delta = 2 * spins * neighbors
            flip = mask & (rng.random(spins.shape) < np.exp(-delta / temps))
            spins[flip] *= -1
        if sweep >= WARMUP:
            means += np.abs(spins.mean(axis=(-2, -1)))
    return means / SAMPLES, spins


if __name__ == "__main__":
    values, states = simulate()
    with open("magnetization.csv", "w", newline="") as out:
        writer = csv.writer(out, lineterminator="\n")
        writer.writerow(["temperature", "replica", "mean_abs_m"])
        for temperature, replicas in zip(TEMPERATURES, values):
            for index, value in enumerate(replicas, start=1):
                writer.writerow([f"{temperature:.2f}", index, f"{value:.8f}"])
    np.save("snapshots.npy", states)
