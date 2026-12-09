import numpy as np
import matplotlib.pyplot as plt
from scipy.signal import savgol_filter

def load_channel(filename, key="data"):
    with np.load(filename) as f:
        data = f[key]

        if "encoding" in f and f["encoding"].item() == "delta_int16":
            data = np.cumsum(data, axis=1, dtype=np.int16)

        if key == "data":
            step_key = "quant_step_codes"
        else:
            step_key = f"quant_step_{key.lower()}_codes"

        q = int(f[step_key].item()) if step_key in f else 1
        return data.astype(np.int32) * q
    
# data
codes = load_channel(r"Power Stabilization\CH1_q0_LV_1_hour.npz")
data = codes #/ 8191.0*1
data = data[:13680] # cut при необходимости
print(f"data shape = {data.shape}")  # например, (100, 16384)

# one frame
plt.figure()
plt.title("One frame")
plt.plot(data[300])
plt.xlabel("Redpitaya count")
plt.ylabel("Voltage, [V]")


# uncertinty
background_ranges = [
    (0, 2000),
    (2080, 7850),
    (7950, 13700),
    (13800, data.shape[1]),
]

variance_sum = 0.0
dof = 0

for start, stop in background_ranges:
    background = data[:, start:stop]
    weight = background.shape[1] - 1
    variance_sum += weight * np.var(background, axis=1, ddof=1).mean()
    dof += weight

d_s = np.sqrt(variance_sum / dof)
print(f"СКО шума одного отсчёта = {d_s:.3f} кодов АЦП")

def impulse_power(signal):
    delta_max = 400

    max_index = np.argmax(signal)

    right = max_index
    delta = abs(signal[right] - signal[right+1])
    while 1:
        if delta > delta_max:
            break
        right += 1
        delta = abs(signal[right] - signal[right+1])
    right += 7

    left = max_index
    delta = abs(signal[left] - signal[left-1])
    while 1:
        if delta > delta_max:
            break
        left -= 1
        delta = abs(signal[left] - signal[left+1])
    left -=7

    base = (signal[left] + signal[left+1] + signal[left+2] + signal[left+3] + signal[left+4] + signal[right-4] + signal[right-3] + signal[right-2] + signal[right-1] + signal[right])
    m = 10
    base = base/m
    q = 5
    useful_signal = signal[left+q:right+1-q] - base
    full_energy = np.sum(useful_signal)
    n = len(useful_signal)
    k = max(0, m - 2 * q)  # сколько фоновых точек осталось в сумме
    d_energy = d_s * np.sqrt(n + n**2 / m - 2 * n * k / m)


    return full_energy, d_energy

def impulse_power_v2(signal, threshold=60, n_bg=5, gap=2):
    x = np.asarray(signal, dtype=float)
    if x.size < 3:
        return np.nan, np.nan

    peak = int(np.argmax(x))
    dx = np.diff(x)

    # dx[i] = x[i + 1] - x[i]
    rises = np.flatnonzero(dx[:peak] > threshold)
    falls = np.flatnonzero(dx[peak:] < -threshold)
    if not rises.size or not falls.size:
        return np.nan, np.nan

    start = int(rises[-1]) + 1       # первый отсчёт после подъёма
    stop = peak + int(falls[0]) + 1  # первый отсчёт после спада

    # Подложка: по пять точек с каждой стороны, с зазором в две точки.
    before, after = start - gap, stop + gap
    if before < n_bg or after + n_bg > x.size:
        return np.nan, np.nan

    bg = np.r_[x[before - n_bg:before], x[after:after + n_bg]]
    pulse = x[start:stop]

    mean_power = pulse.mean() - bg.mean()
    d_power = d_s * np.sqrt(1 / pulse.size + 1 / bg.size)
    return mean_power, d_power



# Complex analyzer
impulse_1 = np.zeros(len(data))
d_impulse_1 = np.zeros(len(data))
impulse_2 = np.zeros(len(data))
d_impulse_2 = np.zeros(len(data))
impulse_3 = np.zeros(len(data))
d_impulse_3 = np.zeros(len(data))

for i in range(len(data)):
    impulse_1[i], d_impulse_1[i] = impulse_power(data[i, 0:5000])
    impulse_2[i], d_impulse_2[i] = impulse_power(data[i, 5000:10000])
    impulse_3[i], d_impulse_3[i] = impulse_power(data[i, 10000:15000])

impulse_2 = impulse_2/2
d_impulse_2 = d_impulse_2/2


### --- savgol filtration --- ###
# impulse_1 = savgol_filter(impulse_1, window_length=51, polyorder=5)
# impulse_2 = savgol_filter(impulse_2, window_length=51, polyorder=5)
# impulse_3 = savgol_filter(impulse_3, window_length=51, polyorder=5)

### --- Relative stability --- ###


plt.figure()
plt.title("Relative pulse power stability")
i12 = impulse_1 - impulse_2
i12_err = np.sqrt(d_impulse_1**2 + d_impulse_2**2)
i23 = impulse_2 - impulse_3
i23_err = np.sqrt(d_impulse_2**2 + d_impulse_3**2)
plt.errorbar(np.arange(0, len(i12), 1), abs(i12), i12_err, label="diff 1-2")
plt.errorbar(np.arange(0, len(i23), 1),abs(i23), i23_err, label="diff 2-3")
plt.xlabel("frame")
plt.ylabel("Power difference")
plt.legend()

# fig, ax = plt.subplots(figsize=(12, 5))
# ax.set_title("Relative pulse power stability")

# i12 = impulse_1 - impulse_2
# i12_err = np.sqrt(d_impulse_1**2 + d_impulse_2**2)
# i23 = impulse_2 - impulse_3
# i23_err = np.sqrt(d_impulse_2**2 + d_impulse_3**2)

# frames = np.arange(len(i12))
# step = 400 #max(2, int(np.ceil(len(frames) / 25)))

# series = [
#     (np.abs(i12), i12_err, "diff 1-2", "tab:blue", "-", 0),
#     (np.abs(i23), i23_err, "diff 2-3", "tab:orange", "--", step // 2),
# ]

# for values, errors, label, color, style, start in series:
#     ax.plot(frames, values, color=color, linestyle=style,
#             linewidth=0.9, alpha=0.75, label=label)

#     idx = np.arange(start, len(frames), step)
#     ax.errorbar(frames[idx], values[idx], yerr=errors[idx],
#                 fmt="none", ecolor=color, elinewidth=1, capsize=3)

# ax.set_xlabel("frame")
# ax.set_ylabel("Power difference")
# ax.grid(alpha=0.2)
# ax.legend()
# fig.tight_layout()

### --- Pulse power stability --- ###

plt.figure()
plt.title("Pulse power stability")
plt.errorbar(np.arange(0, len(impulse_1), 1), impulse_1, d_impulse_1, label="impulse 1")
plt.errorbar(np.arange(0, len(impulse_2), 1), impulse_2, d_impulse_2, label="impulse 2")
plt.errorbar(np.arange(0, len(impulse_3), 1), impulse_3, d_impulse_3, label="impulse 3")
plt.xlabel("frame")
plt.ylabel("Impulse power")
plt.legend()


# fig, ax = plt.subplots(figsize=(12, 5))
# frames = np.arange(len(impulse_1))


# series = [
#     (impulse_1, d_impulse_1, "pulse 1", "tab:blue", "-"),
#     (impulse_2, d_impulse_2, "pulse 2", "tab:orange", "--"),
#     (impulse_3, d_impulse_3, "pulse 3", "tab:green", ":"),
# ]

# for j, (values, errors, label, color, style) in enumerate(series):
#     ax.plot(frames, values, color=color, linestyle=style,
#             linewidth=0.9, alpha=0.75, label=label)

#     # Для каждой кривой показываем погрешности на разных кадрах.
#     idx = np.arange(j * step // 3, len(frames), step)
#     ax.errorbar(frames[idx], values[idx], yerr=errors[idx],
#                 fmt="none", ecolor=color, elinewidth=1, capsize=3)

# ax.set_title("Pulse power stability")
# ax.set_xlabel("frame")
# ax.set_ylabel("pulse power, [ADC counts]")
# ax.grid(alpha=0.2)
# ax.legend()
# fig.tight_layout()

print(f"(1-3)/2 = {np.mean(i23/impulse_3)*100} %")

plt.show()