#!/usr/bin/python3

import argparse
from concurrent.futures import Future, TimeoutError as FutureTimeout
from ipaddress import IPv4Address
import json
import os
import queue
import signal
import socket
import socketserver
import struct
import threading
import time

import numpy as np
import rp


N = 16384
NORMALIZATION_TARGET = 0.140
MAX_WIDTH_RATIO = 8
PULSE_EDGE_THRESHOLD = 0.01
MIN_PULSE_THRESHOLD = 0.000001
MAX_PULSE_THRESHOLD = 100.0
DEFAULT_EDGE_K = 12.0
MAX_EDGE_K = 1000.0
PULSE_FRONT_DISTANCE = 100
EDGE_SEARCH_SAMPLES = 50
EDGE_GRADIENT_FRACTION = 0.10
BASELINE_GAP = 5
BASELINE_SAMPLES = 20
DEFAULT_OUT2_BASE_V = 0.5
TELEMETRY_FORMAT = "pulse_level_tcp_v2"
TELEMETRY_PACKET = struct.Struct("!4sQd")
TELEMETRY_MAGIC = b"PSL2"
STREAM_ID = time.time_ns()
DATA_PORT = 5000
CONTROL_PORT = 5001

buffer = queue.Queue(maxsize=1)
requests = queue.Queue()
pc_ip = None
capture_settings = None
pending_settings = None
capture_revision = 0
capture_phase = "starting"
pulse_state = "waiting"
pulse_threshold = PULSE_EDGE_THRESHOLD
edge_k = DEFAULT_EDGE_K
normalization_pending = True
normalization_factor = None
normalization_width_ticks = None

out_ch = rp.RP_CH_2
out2_base_v = DEFAULT_OUT2_BASE_V
last_out2_v = None
integral = DEFAULT_OUT2_BASE_V
stab_settings = None
last_pi = None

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


def find_gradient_peaks(gradient, threshold, min_distance):
    slope = np.diff(gradient)
    changes = np.flatnonzero(slope)
    rising, falling = changes[:-1], changes[1:]
    is_maximum = (slope[rising] > 0) & (slope[falling] < 0)

    # Для плоской вершины берём середину с округлением вниз.
    peaks = (rising[is_maximum] + 1 + falling[is_maximum]) // 2
    peaks = peaks[gradient[peaks] >= threshold]
    if peaks.size < 2 or min_distance <= 1:
        return peaks

    # Сначала оставляем самые высокие максимумы градиента.
    order = np.argsort(gradient[peaks], kind="stable")[::-1]
    left = np.searchsorted(peaks, peaks - min_distance, side="right")
    right = np.searchsorted(peaks, peaks + min_distance, side="left")
    keep = np.ones(peaks.size, dtype=bool)
    for i in order:
        if keep[i]:
            keep[left[i]:i] = False
            keep[i + 1:right[i]] = False
    return peaks[keep]


def edge_extent(outward_gradient):
    # Две точки со слабым градиентом подряд отделяют фронт от соседних участков.
    active = outward_gradient >= EDGE_GRADIENT_FRACTION * float(outward_gradient[0])
    quiet_pairs = np.flatnonzero(~active[:-1] & ~active[1:])
    if quiet_pairs.size:
        return int(quiet_pairs[0]) - 1
    return int(np.flatnonzero(active)[-1])


def background_edge_offset(outward_signal, background, k):
    sigma = np.mean(np.abs(np.diff(background.astype(np.float64))))
    step_limit = k * sigma
    signal = outward_signal.astype(np.float64)
    # Сосед со стороны подложки задаёт одну полосу для текущего и внутреннего отсчётов.
    outer = signal[2:]
    current_in_band = np.abs(signal[1:-1] - outer) <= step_limit
    inner_outside_band = np.abs(signal[:-2] - outer) > step_limit
    matches = np.flatnonzero(current_in_band & inner_outside_band)
    if matches.size:
        return int(matches[0]) + 1
    return None


def measure_second_pulse_area(ch1, threshold=PULSE_EDGE_THRESHOLD, max_width=0, edge_k=DEFAULT_EDGE_K):
    x = np.asarray(ch1, dtype=np.float32)
    if x.size < 3 or not np.isfinite(x).all():
        return None, "invalid", None

    gradient = np.gradient(x)
    fronts = find_gradient_peaks(gradient, threshold, PULSE_FRONT_DISTANCE)
    if fronts.size < 2:
        return None, "second_front_missing", None

    front = int(fronts[1])
    limit = int(fronts[2]) if fronts.size > 2 else x.size
    falls = find_gradient_peaks(-gradient, threshold, 1)
    second_falls = falls[(front < falls) & (falls < limit)]
    if not second_falls.size:
        return None, "second_fall_missing", None

    fall = int(second_falls[0])
    edge_distance = fall - front
    if max_width and edge_distance > max_width:
        return None, "pulse_width_outlier", edge_distance

    left_limit = max(0, front - EDGE_SEARCH_SAMPLES)
    right_limit = min(limit, fall + EDGE_SEARCH_SAMPLES + 1)
    rise_gradient = gradient[left_limit:front + 1][::-1]
    fall_gradient = -gradient[fall:right_limit]
    # Градиент задаёт предварительные границы для выбора фоновых окон.
    leading = front - edge_extent(rise_gradient)
    trailing = fall + edge_extent(fall_gradient)

    previous_falls = falls[(fronts[0] < falls) & (falls < front)]
    previous_edge = int(previous_falls[0]) if previous_falls.size else int(fronts[0])
    left_bg_stop = leading - BASELINE_GAP
    left_bg_start = left_bg_stop - BASELINE_SAMPLES
    right_bg_start = trailing + 1 + BASELINE_GAP
    right_bg_stop = right_bg_start + BASELINE_SAMPLES
    if left_bg_start <= previous_edge or right_bg_stop > limit:
        return None, "baseline_window_incomplete", None

    # Захватываем внутреннего соседа, чтобы проверить отсчёт на уровне пика градиента.
    left_inside = front + 1
    right_inside = fall - 1
    left_offset = background_edge_offset(
        x[left_limit:left_inside + 1][::-1], x[left_bg_start:left_bg_stop], edge_k,
    )
    right_offset = background_edge_offset(
        x[right_inside:right_limit], x[right_bg_start:right_bg_stop], edge_k,
    )
    if left_offset is None or right_offset is None:
        return None, "baseline_crossing_missing", None

    start = left_inside - left_offset
    stop = right_inside + right_offset + 1
    width = stop - start
    if width <= 0:
        return None, "incomplete", None
    if max_width and width > max_width:
        return None, "pulse_width_outlier", width
    # Для площади берём медиану подложки перед уточнённым началом импульса.
    baseline_stop = start - BASELINE_GAP
    baseline_start = baseline_stop - BASELINE_SAMPLES
    if baseline_start <= previous_edge:
        return None, "baseline_window_incomplete", width
    baseline = float(np.median(x[baseline_start:baseline_stop].astype(np.float64)))
    area = float(x[start:stop].sum(dtype=np.float64)) - width * baseline
    if not np.isfinite(area):
        return None, "invalid", None
    return area, "valid", width


def check_rp(result, operation):
    code = result[0] if isinstance(result, (list, tuple)) else result
    if code != rp.RP_OK:
        raise RuntimeError(f"{operation}: {rp.rp_GetError(code)} (код {code})")
    return result


def disable_out2():
    global last_out2_v
    check_rp(rp.rp_GenOutDisable(out_ch), "Выключение OUT2")
    last_out2_v = None


### Commands controller

def read_capture_settings(settings):
    mode_ch1, mode_ch2 = settings["mode_ch1"], settings["mode_ch2"]
    dec = settings["dec"]
    trig_src = settings["trig_src"]
    trig_lvl = float(settings["trig_lvl"])
    trig_dly = settings["trig_dly"]

    if mode_ch1 not in MODE_MAP or mode_ch2 not in MODE_MAP:
        raise ValueError("Invalid input gain.")
    if type(dec) is not int or dec not in DEC_MAP or trig_src not in TRIGGER_MAP:
        raise ValueError("Invalid decimation or trigger source.")
    if not np.isfinite(trig_lvl) or not -20 <= trig_lvl <= 20:
        raise ValueError("Invalid trigger level.")
    if type(trig_dly) is not int or not -8192 <= trig_dly <= 100000:
        raise ValueError("Invalid trigger delay.")

    return {
        "mode_ch1": mode_ch1, "mode_ch2": mode_ch2,
        "dec": dec, "trig_src": trig_src, "trig_lvl": trig_lvl, "trig_dly": trig_dly,
    }


def read_pi_settings(settings):
    target = float(settings["setpoint_area"])
    kp, ki = float(settings["kp"]), float(settings["ki"])
    if target == 0 or not np.isfinite([target, kp, ki]).all():
        raise ValueError("Use a finite nonzero setpoint in volts and finite Kp and Ki.")
    return {"setpoint_area": target, "kp": kp, "ki": ki}


def read_out2_base(value):
    base_v = float(value)
    if not 0.0 <= base_v <= 1.0:
        raise ValueError("OUT2 base must be between 0 and 1 V.")
    return base_v


def read_pulse_threshold(value):
    threshold = float(value)
    if not MIN_PULSE_THRESHOLD <= threshold <= MAX_PULSE_THRESHOLD:
        raise ValueError(f"Threshold must be between {MIN_PULSE_THRESHOLD:g} and {MAX_PULSE_THRESHOLD:g} V/sample.")
    return threshold


def read_edge_k(value):
    k = float(value)
    if not 0.0 <= k <= MAX_EDGE_K:
        raise ValueError(f"Edge k must be between 0 and {MAX_EDGE_K:g}.")
    return k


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


def apply_settings(capture, threshold, k):
    global capture_settings, capture_revision, pulse_threshold, edge_k, pulse_state

    if capture != capture_settings:
        capture_revision += 1
        check_rp(rp.rp_AcqStop(), "Остановка захвата для настройки")
        try:
            configure_acquisition(capture)
        except RuntimeError as exc:
            try:
                configure_acquisition(capture_settings)
            except RuntimeError as rollback_error:
                raise AcquisitionError("Unable to restore previous settings.") from rollback_error
            raise RuntimeError("Settings rejected. Previous settings restored.") from exc
        capture_settings = capture
    pulse_threshold = threshold
    edge_k = k
    pulse_state = "waiting"


def set_output(voltage):
    global last_out2_v
    check_rp(rp.rp_GenOffset(out_ch, voltage), "Установка напряжения OUT2")
    last_out2_v = voltage


def set_out2_base(value):
    global out2_base_v, integral

    base_v = read_out2_base(value)
    delta = base_v - out2_base_v
    if delta == 0:
        return
    if stab_settings is None:
        set_output(base_v)
        integral = base_v
    else:
        # Переносим рабочую точку вместе с накопленной поправкой регулятора.
        set_output(float(np.clip(last_out2_v + delta, 0.0, 1.0)))
        integral += delta
    out2_base_v = base_v


def control_command(request):
    global stab_settings, integral, pending_settings, pulse_state, last_pi, pc_ip
    global normalization_pending, normalization_factor, normalization_width_ticks

    if not isinstance(request, dict):
        raise ValueError("Expected a JSON object.")

    cmd = request.get("cmd")
    if cmd == "load_settings":
        capture = read_capture_settings(request["capture"])
        threshold = read_pulse_threshold(request["pulse_threshold"])
        k = read_edge_k(request["edge_k"])
        if stab_settings is None:
            apply_settings(capture, threshold, k)
            pending_settings = None
        else:
            pending_settings = {"capture": capture, "pulse_threshold": threshold, "edge_k": k}
    elif cmd == "set_out2_base":
        set_out2_base(request["out2_base_v"])
    elif cmd == "set_stream":
        # Команда приходит по SSH на локальный порт RP.
        pc_ip = str(IPv4Address(request["pc_ip"]))
        if stab_settings is None:
            normalization_factor = None
            normalization_width_ticks = None
            normalization_pending = True
            pulse_state = "waiting"
    elif cmd == "start_stab":
        if stab_settings is not None:
            raise ValueError("Unlock before starting PI again.")
        pi = read_pi_settings(request["pi"])
        if normalization_factor is None:
            raise ValueError("Waiting for a positive second-pulse area to normalize.")

        if pending_settings is not None:
            apply_settings(pending_settings["capture"], pending_settings["pulse_threshold"], pending_settings["edge_k"])
            pending_settings = None

        integral = out2_base_v
        stab_settings = pi["setpoint_area"], pi["kp"], pi["ki"]
        last_pi = pi
        pulse_state = "waiting"
    elif cmd == "stop_stab":
        set_output(out2_base_v)
        stab_settings = None
        integral = out2_base_v
    elif cmd not in ("status", "shutdown_if_unlocked"):
        raise ValueError("Unknown command.")

    shutdown = cmd == "shutdown_if_unlocked" and stab_settings is None
    if shutdown:
        disable_out2()

    return {
        "ok": True,
        "telemetry": TELEMETRY_FORMAT,
        "stream_id": STREAM_ID,
        "pid": os.getpid(),
        "shutdown": shutdown,
        "stab_enabled": stab_settings is not None,
        "out2_v": last_out2_v,
        "out2_base_v": out2_base_v,
        "capture_phase": capture_phase,
        "pulse_state": pulse_state,
        "capture": capture_settings,
        "pulse_threshold": pulse_threshold,
        "edge_k": edge_k,
        "normalization_factor": normalization_factor,
        "pending": pending_settings,
        "pi": last_pi,
        "pc_ip": pc_ip,
    }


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
                raise ValueError("Expected one line of JSON.")

            result = Future()
            requests.put((json.loads(line), result))
            try:
                response = result.result(timeout=2)
            except FutureTimeout:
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


def update_pi(pulse_level):
    global integral

    if stab_settings is None or pulse_level is None:
        return

    target, kp, ki = stab_settings
    error = target - pulse_level
    delta_i = ki * error
    candidate = integral + delta_i
    requested = kp * error + candidate
    if not np.isfinite(requested):
        return

    set_output(float(np.clip(requested, 0.0, 1.0)))
    if not (
        (requested > 1.0 and delta_i > 0)
        or (requested < 0.0 and delta_i < 0)
    ):
        integral = candidate


def pulse_width_limit(dec):
    if normalization_width_ticks is None:
        return 0
    return min(N, (MAX_WIDTH_RATIO * normalization_width_ticks + dec - 1) // dec)


def measure_pulse_level(ch1, dec):
    global normalization_pending, normalization_factor, normalization_width_ticks

    area, state, width = measure_second_pulse_area(
        ch1, threshold=pulse_threshold, max_width=pulse_width_limit(dec), edge_k=edge_k,
    )
    if area is None:
        return None, state
    if normalization_pending and area > 0.0:
        normalization_factor = NORMALIZATION_TARGET / area
        normalization_width_ticks = width * dec
        normalization_pending = False
    if normalization_factor is None:
        return None, state
    return area * normalization_factor, state


def acquisition():
    global capture_phase, pulse_state

    ch1 = np.empty(N, dtype=np.float32)
    frame_number = 0

    while True:
        capture_phase = "waiting_trigger"
        process_requests()
        settings = capture_settings
        revision = capture_revision

        check_rp(rp.rp_AcqSetTriggerSrc(rp.RP_TRIG_SRC_DISABLED), "Отключение триггера")
        check_rp(rp.rp_AcqStart(), "Запуск захвата")

        # Заполняем буфер до включения триггера. Частота АЦП 125 МГц.
        time.sleep(N * settings["dec"] / 125_000_000 + 0.001)
        process_requests()
        if revision != capture_revision:
            continue
        check_rp(rp.rp_AcqSetTriggerSrc(TRIGGER_MAP[settings["trig_src"]]), "Включение триггера")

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
        check_rp(rp.rp_AcqGetDataVNP(rp.RP_CH_1, start_pos, ch1), "Чтение CH1")

        pulse_level, pulse_state = measure_pulse_level(ch1, settings["dec"])
        update_pi(pulse_level)
        print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [OUT2] Frame {frame_number}: {last_out2_v:.5f} V", flush=True)
        frame_number += 1

        if pc_ip:
            # В TCP уходит одно измерение. NaN означает пропущенный импульс.
            level = pulse_level if pulse_level is not None else float("nan")
            packet = TELEMETRY_PACKET.pack(TELEMETRY_MAGIC, STREAM_ID, level)
            try:
                buffer.put_nowait((pc_ip, packet))
            except queue.Full:
                try:
                    buffer.get_nowait()
                except queue.Empty:
                    pass
                buffer.put_nowait((pc_ip, packet))


def sender():
    sock = None
    destination = None
    while True:
        address, packet = buffer.get()
        try:
            if sock is None or address != destination:
                if sock is not None:
                    sock.close()
                sock = socket.create_connection((address, DATA_PORT), timeout=1.0)
                destination = address
            sock.sendall(packet)
        except OSError:
            if sock is not None:
                sock.close()
                sock = None
            time.sleep(0.5)


def stop_on_signal(signum, frame):
    raise SystemExit(0)


def main():
    global capture_settings, pulse_threshold, edge_k, out2_base_v, last_out2_v, pc_ip, integral

    parser = argparse.ArgumentParser(description="Red Pitaya power stabilizer")
    parser.add_argument("--pc-ip", type=IPv4Address)
    parser.add_argument("--dec", type=int, default=256)
    parser.add_argument("--trig-src", default="CHB_PE")
    parser.add_argument("--trig-lvl", type=float, default=1.0)
    parser.add_argument("--trig-dly", type=int, default=-6800)
    parser.add_argument("--mode-ch1", default="LV")
    parser.add_argument("--mode-ch2", default="HV")
    parser.add_argument("--pulse-threshold", type=float, default=PULSE_EDGE_THRESHOLD)
    parser.add_argument("--edge-k", type=float, default=DEFAULT_EDGE_K)
    parser.add_argument("--out2-base-v", type=float, default=DEFAULT_OUT2_BASE_V)
    args = parser.parse_args()

    pc_ip = str(args.pc_ip) if args.pc_ip is not None else None
    capture_settings = read_capture_settings(vars(args))
    pulse_threshold = read_pulse_threshold(args.pulse_threshold)
    edge_k = read_edge_k(args.edge_k)
    out2_base_v = read_out2_base(args.out2_base_v)
    integral = out2_base_v

    # Блокируем порт до обращения к АЦП или OUT2, чтобы не запустить второй экземпляр.
    with ControlServer(("127.0.0.1", CONTROL_PORT), ControlHandler) as server:
        check_rp(rp.rp_Init(), "Инициализация RP")
        try:
            signal.signal(signal.SIGTERM, stop_on_signal)
            signal.signal(signal.SIGINT, stop_on_signal)
            check_rp(rp.rp_AcqReset(), "Сброс захвата")
            configure_acquisition(capture_settings)

            disable_out2()
            check_rp(rp.rp_GenWaveform(out_ch, rp.RP_WAVEFORM_DC), "Режим DC на OUT2")
            check_rp(rp.rp_GenAmp(out_ch, 0.0), "Амплитуда OUT2")
            set_output(out2_base_v)
            check_rp(rp.rp_GenOutEnable(out_ch), "Включение OUT2")
            check_rp(rp.rp_GenTriggerOnly(out_ch), "Запуск OUT2")
            print(f"[RP] Ready on port {CONTROL_PORT}. OUT2 = {last_out2_v:.5f} V", flush=True)

            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                threading.Thread(target=sender, daemon=True).start()
                acquisition()
            except ShutdownRequested:
                pass
            finally:
                server.shutdown()
        finally:
            try:
                if last_out2_v is not None:
                    disable_out2()
            finally:
                try:
                    rp.rp_AcqStop()
                finally:
                    rp.rp_Release()


if __name__ == "__main__":
    main()
