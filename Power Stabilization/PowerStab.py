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
import struct
from collections import deque
from concurrent.futures import Future

log_messages = deque(maxlen=256)

def impulse_power(signal):
 
    delta_max = 400
    peak = int(np.argmax(signal))
    steps = np.abs(np.diff(signal))
    left_edges = np.flatnonzero(steps[:peak] > delta_max)
    right_edges = np.flatnonzero(steps[peak:] > delta_max)
    if not left_edges.size or not right_edges.size:
        return np.nan

    left_edge = int(left_edges[-1])
    if left_edge == peak - 1:
        left_edge = peak  # Как в прежнем поиске скачка перед максимумом.
    left = left_edge - 7
    right = peak + int(right_edges[0]) + 7

    # Требуем обе границы и отдельные точки фона, даже у края буфера.
    if left < 0 or right >= signal.size or left + 5 >= right - 4:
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
    # У границы кадра используем доступные точки. Границы импульса
    # и наличие точек для подложки проверяются в impulse_power().
    start = max(0, front - 200)
    stop = min(x.size, front + 200)
    return x[start:stop]


def log_message(message):
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"{timestamp} {message}"
    sequence = log_messages[-1][0] + 1 if log_messages else 1
    log_messages.append((sequence, line))
    print(line, flush=True)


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
requests = queue.Queue()
# Заголовок сообщает режим именно этого кадра, даже если на TCP ещё есть старые кадры.
FRAME_HEADER = struct.Struct("!4sQIBBB")
STREAM_ID = time.time_ns()
CHANNEL_MODES = ("CH1", "CH2", "CH1+CH2")
GAIN_MODES = ("LV", "HV")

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

capture_settings = None
last_pi = None
pending_settings = None
capture_revision = 0
profile_revision = 0
capture_phase = "starting"
pulse_state = "waiting"
stab_settings = None  # None означает, что ПИ выключен
stab_run = 0          # номер запуска, чтобы сбрасывать интегратор
last_out2_v = None  # None означает, что OUT2 выключен

TRIGGER_MAP = {
    "CHA_PE": rp.RP_TRIG_SRC_CHA_PE,
    "CHA_NE": rp.RP_TRIG_SRC_CHA_NE,
    "CHB_PE": rp.RP_TRIG_SRC_CHB_PE,
    "CHB_NE": rp.RP_TRIG_SRC_CHB_NE,
}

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

def read_capture_settings(settings):
    channels = settings["channels"]
    mode_ch1, mode_ch2 = settings["mode_ch1"], settings["mode_ch2"]
    dec = settings["dec"]
    trig_src = settings["trig_src"]
    trig_lvl = float(settings["trig_lvl"])
    trig_dly = settings["trig_dly"]

    if channels not in CHANNEL_MODES or mode_ch1 not in MODE_MAP or mode_ch2 not in MODE_MAP:
        raise ValueError("Invalid input channels or gain.")
    if type(dec) is not int or dec not in DEC_MAP or trig_src not in TRIGGER_MAP:
        raise ValueError("Invalid decimation or trigger source.")
    if not np.isfinite(trig_lvl) or not -20 <= trig_lvl <= 20:
        raise ValueError("Invalid trigger level.")
    if type(trig_dly) is not int or not -8192 <= trig_dly <= 100000:
        raise ValueError("Invalid trigger delay.")

    return {
        "channels": channels, "mode_ch1": mode_ch1, "mode_ch2": mode_ch2,
        "dec": dec, "trig_src": trig_src, "trig_lvl": trig_lvl, "trig_dly": trig_dly,
    }


def read_pi_settings(settings):
    target = float(settings["setpoint_area"])
    kp, ki = float(settings["kp"]), float(settings["ki"])
    if target <= 0 or not np.isfinite([target, kp, ki]).all():
        raise ValueError("Use a positive setpoint and finite Kp and Ki.")
    return {"setpoint_area": target, "kp": kp, "ki": ki}


def configure_acquisition(settings):
    check_rp(rp.rp_AcqSetGain(rp.RP_CH_1, MODE_MAP[settings["mode_ch1"]]), "Усиление CH1")
    check_rp(rp.rp_AcqSetGain(rp.RP_CH_2, MODE_MAP[settings["mode_ch2"]]), "Усиление CH2")
    check_rp(rp.rp_AcqSetDecimation(DEC_MAP[settings["dec"]]), "Децимация")
    check_rp(rp.rp_AcqSetAveraging(True), "Усреднение")
    level_channel = TRIGGER_LEVEL_CHANNEL[settings["trig_src"]]
    check_rp(rp.rp_AcqSetTriggerLevel(level_channel, settings["trig_lvl"]), "Уровень триггера")
    check_rp(rp.rp_AcqSetTriggerDelay(settings["trig_dly"]), "Задержка триггера")


class AcquisitionError(RuntimeError):
    pass


def apply_capture_settings(capture):
    global capture_settings, capture_revision, profile_revision, pulse_state

    if capture != capture_settings:
        capture_revision += 1
        check_rp(rp.rp_AcqStop(), "Остановка захвата для настройки")
        try:
            configure_acquisition(capture)
        except RuntimeError as exc:
            try:
                configure_acquisition(capture_settings)
            except RuntimeError as rollback_error:
                raise AcquisitionError("Unable to restore previous capture settings") from rollback_error
            log_message(f"[RP] Capture settings rejected: {exc}")
            raise RuntimeError("Capture settings rejected. Previous settings restored.") from exc
        capture_settings = capture
        pulse_state = "waiting"

    profile_revision += 1


def control_command(request):
    global stab_settings, stab_run, last_out2_v, pending_settings, pulse_state, last_pi

    if not isinstance(request, dict):
        raise ValueError("Expected a JSON object.")

    cmd = request.get("cmd")
    if cmd == "load_settings":
        capture = read_capture_settings(request["capture"])

        if stab_settings is None:
            apply_capture_settings(capture)
            pending_settings = None
            log_message("[RP] Capture settings loaded.")
        else:
            pending_settings = {"capture": capture}
            log_message("[RP] Capture settings queued for the next Lock.")
    elif cmd == "start_stab":
        if stab_settings is not None:
            raise ValueError("Unlock before starting PI again.")

        pi = read_pi_settings(request["pi"])
        capture = pending_settings["capture"] if pending_settings is not None else capture_settings

        if capture["channels"] == "CH2":
            raise ValueError("PI requires CH1. Apply CH2-only settings with Load while unlocked.")
        if pending_settings is not None:
            apply_capture_settings(capture)
            pending_settings = None

        stab_settings = pi["setpoint_area"], pi["kp"], pi["ki"]
        last_pi = pi
        stab_run += 1
        pulse_state = "waiting"
        log_message(
            f"[PI] Lock armed. Power={pi['setpoint_area']:g}, "
            f"Ki={pi['ki']:g}, Kp={pi['kp']:g}."
        )
    elif cmd == "stop_stab":
        check_rp(rp.rp_GenOutDisable(out_ch), "Выключение OUT2")
        stab_settings = None
        last_out2_v = None
        log_message("[PI] Unlock. OUT2 disabled.")
    elif cmd not in ("status", "shutdown_if_unlocked"):
        raise ValueError("Unknown command.")

    shutdown = cmd == "shutdown_if_unlocked" and stab_settings is None
    if shutdown:
        log_message("[RP] Disconnected while unlocked. Stopping.")

    response = {
        "ok": True,
        "stab_enabled": stab_settings is not None,
        "shutdown": shutdown,
        "pid": os.getpid(),
        "out2_v": last_out2_v,
        "capture_phase": capture_phase,
        "pulse_state": pulse_state,
        "capture": capture_settings,
        "pi": last_pi,
        "pi_on_lock": True,
        "log_in_memory": True,
        "pending": pending_settings,
        "profile_revision": profile_revision,
        "capture_revision": capture_revision,
        "stream_id": STREAM_ID,
        "pc_ip": args.pc_ip,
    }
    if "log_after" in request:
        after = request["log_after"]
        if request.get("log_stream_id") != STREAM_ID or type(after) is not int:
            after = 0
        response["log_lines"] = [line for sequence, line in log_messages if sequence > after]
        response["log_cursor"] = log_messages[-1][0] if log_messages else 0
    return response


class ShutdownRequested(Exception):
    pass


def process_requests():
    # Только поток захвата обращается к АЦП и генератору.
    while True:
        try:
            request, result = requests.get_nowait()
        except queue.Empty:
            return

        if not result.set_running_or_notify_cancel():
            continue
        try:
            reply = control_command(request)
        except (ValueError, KeyError, TypeError, OverflowError, OSError, RuntimeError) as exc:
            result.set_result({"ok": False, "error": str(exc)})
            if isinstance(exc, AcquisitionError):
                raise
        else:
            result.set_result(reply)
            if reply["shutdown"]:
                raise ShutdownRequested


class ControlServer(socketserver.TCPServer):
    allow_reuse_address = True


class ControlHandler(socketserver.StreamRequestHandler):
    timeout = 1.0

    def handle(self):
        try:
            line = self.rfile.readline(4097)
            if len(line) > 4096 or not line.endswith(b"\n"):
                raise ValueError("Ожидается одна строка JSON")

            result = Future()
            requests.put((json.loads(line), result))
            try:
                response = result.result(timeout=2)
            except TimeoutError:
                if result.cancel():
                    raise RuntimeError("RP timed out before processing the command.")
                raise RuntimeError("RP is still processing the command. Check status.")
        except (ValueError, KeyError, TypeError, OverflowError, OSError, RuntimeError) as exc:
            response = {"ok": False, "error": str(exc)}

        try:
            self.wfile.write((json.dumps(response) + "\n").encode("utf-8"))
        except OSError:
            pass


### Acquisition

def wait_for_capture(revision, ready):
    while True:
        process_requests()
        if revision != capture_revision:
            return False
        if ready():
            return True
        time.sleep(0.0001)


def acquisition():
    global last_out2_v, capture_phase, pulse_state

    channel_map = {
        "CH1": (rp.RP_CH_1,),
        "CH2": (rp.RP_CH_2,),
        "CH1+CH2": (rp.RP_CH_1, rp.RP_CH_2),
    }
    adc_buffers = {channel: rp.i16Buffer(N) for channel in channel_map["CH1+CH2"]}
    integral = 0.0
    last_output_log = 0.0
    out_min, out_max = 0.0, 1.0
    active_run = -1

    while True:
        capture_phase = "waiting_trigger"
        process_requests()
        settings = capture_settings
        revision = capture_revision
        channels = channel_map[settings["channels"]]

        check_rp(
            rp.rp_AcqSetTriggerSrc(rp.RP_TRIG_SRC_DISABLED),
            "Отключение триггера",
        )
        check_rp(rp.rp_AcqStart(), "Запуск захвата")

        # Заполняем буфер свежими отсчётами до включения триггера.
        time.sleep(N * settings["dec"] / 125_000_000 + 0.001)
        process_requests()
        if revision != capture_revision:
            continue
        trig_cmd = TRIGGER_MAP[settings["trig_src"]]
        check_rp(rp.rp_AcqSetTriggerSrc(trig_cmd), "Включение триггера")

        if not wait_for_capture(
            revision,
            lambda: check_rp(rp.rp_AcqGetTriggerState(), "Состояние триггера")[1]
            == rp.RP_TRIG_STATE_TRIGGERED,
        ):
            continue
        capture_phase = "waiting_buffer"
        if not wait_for_capture(
            revision,
            lambda: check_rp(rp.rp_AcqGetBufferFillState(), "Заполнение буфера")[1],
        ):
            continue

        capture_phase = "reading"
        check_rp(rp.rp_AcqStop(), "Остановка захвата")
        write_pos = check_rp(rp.rp_AcqGetWritePointer(), "Позиция записи")[1]
        start_pos = (write_pos + 1) % N

        samples = []
        for channel in channels:
            adc_buffer = adc_buffers[channel]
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
        pulse_state = "no_ch1"
        if rp.RP_CH_1 in channels:
            ch1 = samples[channels.index(rp.RP_CH_1)]
            pulse2 = find_second_front_window(ch1, threshold=82, min_distance=100)
            if pulse2 is None:
                pulse_state = "second_front_missing"
            else:
                pulse2_area = impulse_power(pulse2)
                pulse_state = "valid" if np.isfinite(pulse2_area) and pulse2_area > 0 else "incomplete"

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
                now = time.monotonic()
                if start_dac or now - last_output_log >= 1.0:
                    log_message(f"[PI] OUT2 command = {out_cmd:+.5f} V")
                    last_output_log = now

                if not (
                    (requested > out_max and delta_i > 0)
                    or (requested < out_min and delta_i < 0)
                ):
                    integral = candidate

        if args.pc_ip:
            header = FRAME_HEADER.pack(
                b"PSF1", STREAM_ID, revision, CHANNEL_MODES.index(settings["channels"]),
                GAIN_MODES.index(settings["mode_ch1"]), GAIN_MODES.index(settings["mode_ch2"]),
            )
            frame = header + b"".join(channel.astype("<i2", copy=False).tobytes() for channel in samples)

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
                    sock.sendall(buffer.get())
        except OSError:
            time.sleep(1.0)



capture_settings = read_capture_settings(vars(args))
check_rp(rp.rp_Init(), "Инициализация RP")
check_rp(rp.rp_AcqReset(), "Сброс захвата")
configure_acquisition(capture_settings)

out_ch = rp.RP_CH_2
check_rp(rp.rp_GenOutDisable(out_ch), "Выключение OUT2 при запуске")


with ControlServer(("127.0.0.1", 5001), ControlHandler) as server:
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log_message("[RP] Acquisition ready. Control port 5001 is listening.")

    if args.pc_ip:
        threading.Thread(target=sender, daemon=True).start()

    try:
        acquisition()
    except ShutdownRequested:
        check_rp(rp.rp_AcqStop(), "Остановка захвата при отключении ПК")
    finally:
        server.shutdown()
