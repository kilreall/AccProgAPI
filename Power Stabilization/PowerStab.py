#!/usr/bin/python3

import time
import numpy as np
import rp
import ctypes
import threading
import queue
import socket
import argparse
import os
import signal
import atexit
import json
import socketserver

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

    if not (0 <= left < right < signal.size):
        return np.nan

    base = (signal[left] + signal[left+1] + signal[left+2] + signal[left+3] + signal[left+4] + signal[right-4] + signal[right-3] + signal[right-2] + signal[right-1] + signal[right])
    m = 10
    base = base/m
    q = 5
    useful_signal = signal[left+q:right+1-q] - base
    full_energy = np.sum(useful_signal)

    return full_energy


def find_gradient_peaks(gradient, threshold, min_distance):
    slope = np.diff(gradient)
    changes = np.flatnonzero(slope)
    rising, falling = changes[:-1], changes[1:]
    is_maximum = (slope[rising] > 0) & (slope[falling] < 0)

    # Для плоской вершины берём середину с округлением вниз.
    peaks = (rising[is_maximum] + 1 + falling[is_maximum]) // 2
    peaks = peaks[gradient[peaks] >= threshold]
    if peaks.size < 2:
        return peaks

    # Сначала оставляем самые высокие максимумы градиента.
    order = np.argsort(gradient[peaks])[::-1]
    left = np.searchsorted(peaks, peaks - min_distance, side="right")
    right = np.searchsorted(peaks, peaks + min_distance, side="left")
    keep = np.ones(peaks.size, dtype=bool)
    for i in order:
        if keep[i]:
            keep[left[i]:i] = False
            keep[i + 1:right[i]] = False
    return peaks[keep]


def find_second_front_window(ch1, threshold=82, min_distance=100):
    x = np.asarray(ch1, dtype=np.int32)
    if x.size < 400:
        return None

    fronts = find_gradient_peaks(np.gradient(x), threshold, min_distance)
    if fronts.size < 2:
        return None

    front = int(fronts[1])
    start, stop = front - 200, front + 200

    if start < 0 or stop > x.size:
        return None

    return x[start:stop]


def _release_rp():
    try:
        rp.rp_Release()
        print("[RP] rp_Release done")
    except Exception as e:
        print(f"[RP] rp_Release error: {e}")

# на любой штатный выход интерпретатора
atexit.register(_release_rp)

# на Ctrl+C (SIGINT) и kill (SIGTERM) — «жёсткий» выход,
# т.к. потоки не daemon и сами не завершатся
def _on_signal(signum, frame):
    print(f"[RP] signal {signum} — shutting down")
    _release_rp()
    os._exit(0)

signal.signal(signal.SIGINT, _on_signal)
signal.signal(signal.SIGTERM, _on_signal)


N = 16384

buffer = queue.Queue(maxsize=1)

parser = argparse.ArgumentParser()

parser.add_argument("--pc-ip")
parser.add_argument("--trig-lvl", type=float)
parser.add_argument("--trig-dly", type=int)
parser.add_argument("--trig-src")
parser.add_argument("--dec", type=int)
parser.add_argument("--mode-ch1", default="HV")   # ⬅ раздельно
parser.add_argument("--mode-ch2", default="HV")
parser.add_argument("--channels")


args = parser.parse_args()

stab_lock = threading.Lock()
stab_settings = None  # None означает, что ПИ выключен
stab_run = 0          # номер запуска, чтобы сбрасывать интегратор
last_out2_v = None  # None означает, что OUT2 выключен

TRIGGER_MAP = {
    "CHA_PE": rp.RP_TRIG_SRC_CHA_PE,
    "CHA_NE": rp.RP_TRIG_SRC_CHA_NE,
    "CHB_PE": rp.RP_TRIG_SRC_CHB_PE,
    "CHB_NE": rp.RP_TRIG_SRC_CHB_NE,
}

trig_cmd = TRIGGER_MAP[args.trig_src]

TRIGGER_LEVEL_CHANNEL = {
    "CHA_PE": rp.RP_T_CH_1,
    "CHA_NE": rp.RP_T_CH_1,
    "CHB_PE": rp.RP_T_CH_2,
    "CHB_NE": rp.RP_T_CH_2,
}

MODE_MAP = {
    "HV": rp.RP_HIGH,
    "LV": rp.RP_LOW,
}


DEC_MAP = {
    1: rp.RP_DEC_1,
    2: rp.RP_DEC_2,
    4: rp.RP_DEC_4,
    8: rp.RP_DEC_8,
    16: rp.RP_DEC_16,
    32: rp.RP_DEC_32,
    64: rp.RP_DEC_64,
    128: rp.RP_DEC_128,
    256: rp.RP_DEC_256,
    512: rp.RP_DEC_512,
    1024: rp.RP_DEC_1024,
}



def check_rp(result, operation):
    code = result[0] if isinstance(result, (list, tuple)) else result
    if code != rp.RP_OK:
        raise RuntimeError(f"{operation}: {rp.rp_GetError(code)} (код {code})")
    return result


### Commands controller

def control_command(request):
    global stab_settings, stab_run, last_out2_v

    if not isinstance(request, dict):
        raise ValueError("Ожидается JSON-объект")

    cmd = request.get("cmd")

    if cmd == "start_stab":
        if args.channels not in ("CH1", "CH1+CH2"):
            raise ValueError("Для стабилизации нужен CH1")

        target = float(request["setpoint_area"])
        kp = float(request["kp"])
        ki = float(request["ki"])

        if target <= 0 or not np.isfinite([target, kp, ki]).all():
            raise ValueError("Уставка должна быть положительной, все числа — конечными")

    elif cmd not in ("stop_stab", "status"):
        raise ValueError("Неизвестная команда")

    with stab_lock:
        if cmd == "start_stab":
            stab_settings = target, kp, ki
            stab_run += 1
        elif cmd == "stop_stab":
            # Отключаем OUT2 под той же блокировкой, что и при записи команды ПИ.
            check_rp(rp.rp_GenOutDisable(out_ch), "Выключение OUT2")
            stab_settings = None
            last_out2_v = None

        return {
            "ok": True,
            "stab_enabled": stab_settings is not None,
            "out2_v": last_out2_v,
        }


class ControlServer(socketserver.TCPServer):
    allow_reuse_address = True


class ControlHandler(socketserver.StreamRequestHandler):
    timeout = 1.0

    def handle(self):
        try:
            line = self.rfile.readline(4097)
            if len(line) > 4096 or not line.endswith(b"\n"):
                raise ValueError("Ожидается одна строка JSON")

            response = control_command(json.loads(line))
        except (ValueError, KeyError, TypeError, OverflowError, OSError, RuntimeError) as exc:
            response = {"ok": False, "error": str(exc)}

        try:
            self.wfile.write((json.dumps(response) + "\n").encode("utf-8"))
        except OSError:
            pass


### Acquisition

def acquisition():
    global last_out2_v

    channels = {
        "CH1": (rp.RP_CH_1,),
        "CH2": (rp.RP_CH_2,),
        "CH1+CH2": (rp.RP_CH_1, rp.RP_CH_2),
    }[args.channels]
    adc_buffers = [rp.i16Buffer(N) for _ in channels]

    integral = 0.0
    out_cmd = 0.0
    out_min, out_max = -1.0, 1.0  # пределы команды из прежнего скрипта
    active_run = -1



    while True:
        check_rp(
            rp.rp_AcqSetTriggerSrc(rp.RP_TRIG_SRC_DISABLED),
            "Отключение триггера",
        )
        check_rp(rp.rp_AcqStart(), "Запуск захвата")

        # Заполняем буфер свежими отсчётами до включения триггера.
        # 125 МГц — частота АЦП STEMlab 125-14.
        time.sleep(N * args.dec / 125_000_000 + 0.001)
        check_rp(rp.rp_AcqSetTriggerSrc(trig_cmd), "Включение триггера")

        while True:
            state = check_rp(rp.rp_AcqGetTriggerState(), "Состояние триггера")[1]
            if state == rp.RP_TRIG_STATE_TRIGGERED:
                break
            time.sleep(0.0001)

        while not check_rp(rp.rp_AcqGetBufferFillState(), "Заполнение буфера")[1]:
            time.sleep(0.0001)

        check_rp(rp.rp_AcqStop(), "Остановка захвата")
        write_pos = check_rp(rp.rp_AcqGetWritePointer(), "Позиция записи")[1]
        start_pos = (write_pos + 1) % N

        samples = []
        for channel, adc_buffer in zip(channels, adc_buffers):
            result = check_rp(
                rp.rp_AcqGetDataRawWithCalib(
                    channel, start_pos, N, adc_buffer.cast()
                ),
                f"Чтение канала {channel + 1}",
            )

            if result[1] != N:
                raise RuntimeError(f"Прочитано {result[1]} отсчётов вместо {N}")

            ptr = ctypes.cast(
                int(adc_buffer.cast()),
                ctypes.POINTER(ctypes.c_int16),
            )
            samples.append(np.ctypeslib.as_array(ptr, shape=(N,)).copy())

        pulse2_area = np.nan

        if rp.RP_CH_1 in channels:
            ch1 = samples[channels.index(rp.RP_CH_1)]

            # В анализаторе второй импульс искали в этом участке.
            pulse2 = find_second_front_window(ch1, threshold=82, min_distance=100)

            if pulse2 is not None:
                try:
                    pulse2_area = impulse_power(pulse2)
                except IndexError:
                    pass

        with stab_lock:
            if (
                stab_settings is not None
                and np.isfinite(pulse2_area)
                and pulse2_area > 0
            ):
                target, kp, ki = stab_settings

                if active_run != stab_run:
                    integral = 0.0
                    active_run = stab_run

                error = target - pulse2_area
                delta_i = ki * error
                candidate = integral + delta_i
                requested = kp * error + candidate

                if np.isfinite(requested):
                    out_cmd = float(np.clip(requested, out_min, out_max))
                    start_dac = last_out2_v is None

                    if start_dac:
                        check_rp(
                            rp.rp_GenWaveform(out_ch, rp.RP_WAVEFORM_DC),
                            "Режим DC на OUT2",
                        )
                        check_rp(rp.rp_GenAmp(out_ch, 0.0), "Амплитуда на OUT2")

                    check_rp(rp.rp_GenOffset(out_ch, out_cmd), "Обновление OUT2")

                    if start_dac:
                        check_rp(rp.rp_GenOutEnable(out_ch), "Включение OUT2")
                        check_rp(rp.rp_GenTriggerOnly(out_ch), "Запуск OUT2")
                    
                    last_out2_v = out_cmd

                    if not (
                        (requested > out_max and delta_i > 0)
                        or (requested < out_min and delta_i < 0)
                    ):
                        integral = candidate

        if args.pc_ip:
            frame = samples[0] if len(samples) == 1 else tuple(samples)

            try:
                buffer.put_nowait(frame)
            except queue.Full:
                try:
                    buffer.get_nowait()  # убираем старый ожидающий кадр
                except queue.Empty:
                    pass
                buffer.put_nowait(frame)

def sender():
    while True:
        try:
            with socket.create_connection((args.pc_ip, 5000), timeout=1.0) as sock:
                while True:
                    frame = buffer.get()

                    if args.channels == "CH1+CH2":
                        ch1, ch2 = frame
                        packet = np.concatenate((ch1, ch2))
                    else:  # CH1 или CH2
                        packet = frame

                    sock.sendall(packet.astype("<i2", copy=False).tobytes())
        except OSError:
            time.sleep(1.0)



rp.rp_Init()

rp.rp_AcqReset()

gain1 = MODE_MAP[args.mode_ch1]
gain2 = MODE_MAP[args.mode_ch2]

rp.rp_AcqSetGain(rp.RP_CH_1, gain1)
rp.rp_AcqSetGain(rp.RP_CH_2, gain2)

rp.rp_AcqSetDecimation(
    DEC_MAP[args.dec]
)
rp.rp_AcqSetAveraging(True)

# Set trigger level and delay
rp.rp_AcqSetTriggerLevel(TRIGGER_LEVEL_CHANNEL[args.trig_src], args.trig_lvl)
rp.rp_AcqSetTriggerDelay(args.trig_dly)



out_ch = rp.RP_CH_2
check_rp(rp.rp_GenOutDisable(out_ch), "Выключение OUT2 при запуске")


with ControlServer(("127.0.0.1", 5001), ControlHandler) as server:
    threading.Thread(target=server.serve_forever, daemon=True).start()

    if args.pc_ip:
        threading.Thread(target=sender, daemon=True).start()

    try:
        acquisition()
    finally:
        server.shutdown()
