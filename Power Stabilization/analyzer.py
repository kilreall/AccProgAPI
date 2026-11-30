import numpy as np
import matplotlib.pyplot as plt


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
codes = load_channel(r"Power Stabilization\39_min_CH1_q0_LV_175msperframe.npz")
data = codes #/ 8191.0*1
data = data[:13680] # cut при необходимости
print(f"data shape = {data.shape}")  # например, (100, 16384)


# uncertinty
point_data = data[:,0]
offset_data = np.mean(data, axis=1)
d_s = np.std(point_data - offset_data)
print(f"dM = {d_s} ADC counts")

# one frame
plt.figure()
plt.title("One frame")
plt.plot(data[6])
plt.xlabel("Redpitaya count")
plt.ylabel("Voltage, [V]")

def impulse_power(signal):
    delta_max = 400

    max_index = np.argmax(signal)

    delta = abs(signal[max_index] - signal[max_index+1])
    right = max_index
    while 1:
        if delta > delta_max:
            break
        right += 1
        delta = abs(signal[right] - signal[right+1])
    right += 2

    delta = abs(signal[max_index] - signal[max_index-1])
    left = max_index
    while 1:
        if delta > delta_max:
            break
        left -= 1
        delta = abs(signal[left] - signal[left+1])
    left -=2

    base = (signal[left] + signal[right])/2
    d_base = d_s*np.sqrt(2)

    useful_signal = signal[left:right] - base
    mean_power = np.sum(useful_signal)
    #d_power = np.sqrt(d_s**2+d_base**2)*np.sqrt(len(useful_signal)) 
    n = len(useful_signal)
    d_power = d_s * n / np.sqrt(2)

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

plt.figure()
plt.title("Pulse power stability")
plt.errorbar(np.arange(0, len(impulse_1), 1), impulse_1, d_impulse_1, label="impulse 1")
plt.errorbar(np.arange(0, len(impulse_2), 1), impulse_2, d_impulse_2, label="impulse 2")
plt.errorbar(np.arange(0, len(impulse_3), 1), impulse_3, d_impulse_3, label="impulse 3")
plt.xlabel("frame")
plt.ylabel("Impulse power")
plt.legend()

plt.show()