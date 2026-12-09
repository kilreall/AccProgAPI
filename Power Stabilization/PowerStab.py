#!/usr/bin/python3

import time
import numpy as np
import rp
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

PULSE_MEASUREMENT = "local_edge_baseline_area_normalized_v7"
NORMALIZATION_TARGET = 0.140
MAX_WIDTH_RATIO = 8
PULSE_EDGE_THRESHOLD = 0.05
MIN_PULSE_THRESHOLD = 0.000005
MAX_PULSE_THRESHOLD = 500.0
NORMALIZATION_PEAK_SAMPLES = 5
DEFAULT_EDGE_K = 12.0
MAX_EDGE_K = 1000.0
PULSE_FRONT_DISTANCE = 100
EDGE_SEARCH_SAMPLES = 50
EDGE_GRADIENT_FRACTION = 0.10
BASELINE_GAP = 5
BASELINE_SAMPLES = 20
DEFAULT_OUT2_BASE_V = 0.5
last_out2_v = None  # None означает, что OUT2 выключен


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
    sigma = np.mean(np.abs(np.diff(background.astype(np.float64, copy=False))))
    step_limit = k * sigma
    signal = outward_signal.astype(np.float64, copy=False)
    # Сосед со стороны подложки задаёт одну полосу для текущего и внутреннего отсчётов.
    outer = signal[2:]
    current_in_band = np.abs(signal[1:-1] - outer) <= step_limit
    inner_outside_band = np.abs(signal[:-2] - outer) > step_limit
    matches = np.flatnonzero(current_in_band & inner_outside_band)
    if matches.size:
        return int(matches[0]) + 1
    return None


def measure_second_pulse_area(
    ch1, threshold=PULSE_EDGE_THRESHOLD, max_width=0, edge_scales=(DEFAULT_EDGE_K, DEFAULT_EDGE_K),
):
    x = np.asarray(ch1, dtype=np.float32)
    if x.size < NORMALIZATION_PEAK_SAMPLES or not np.isfinite(x).all():
        return None, "invalid", None, f"CH1 needs at least {NORMALIZATION_PEAK_SAMPLES} samples, all finite."
    largest = np.partition(x, -NORMALIZATION_PEAK_SAMPLES)[-NORMALIZATION_PEAK_SAMPLES:]
    signal_scale = float(np.median(largest))
    if signal_scale <= 0.0:
        detail = f"Median of the {NORMALIZATION_PEAK_SAMPLES} largest CH1 samples is {signal_scale:g} V. Need a positive scale."
        return None, "invalid_signal_scale", None, detail
    normalized = x.astype(np.float64) / signal_scale

    gradient = np.gradient(normalized)
    fronts = find_gradient_peaks(gradient, threshold, PULSE_FRONT_DISTANCE)
    if fronts.size < 2:
        detail = (
            f"Found {fronts.size} rising edges at Threshold={threshold:g} norm./sample "
            f"(CH1 scale={signal_scale:g} V). Need at least two."
        )
        return None, "second_front_missing", None, detail

    front = int(fronts[1])
    limit = int(fronts[2]) if fronts.size > 2 else x.size
    falls = find_gradient_peaks(-gradient, threshold, 1)
    second_falls = falls[(front < falls) & (falls < limit)]
    if not second_falls.size:
        detail = (
            f"No falling edge between samples {front} and {limit} at Threshold={threshold:g} norm./sample "
            f"(CH1 scale={signal_scale:g} V)."
        )
        return None, "second_fall_missing", None, detail

    fall = int(second_falls[0])
    edge_distance = fall - front
    if max_width and edge_distance > max_width:
        detail = f"Peak distance {edge_distance} samples exceeds limit {max_width}."
        return None, "pulse_width_outlier", edge_distance, detail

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
    if left_bg_start <= previous_edge:
        detail = f"Need {BASELINE_SAMPLES} samples for left noise estimate."
        return None, "baseline_window_incomplete", None, detail
    if right_bg_stop > limit:
        detail = f"Need {BASELINE_SAMPLES} samples for right noise estimate."
        return None, "baseline_window_incomplete", None, detail

    # Захватываем внутреннего соседа, чтобы проверить отсчёт на уровне пика градиента.
    left_inside = front + 1
    right_inside = fall - 1
    left_scale, right_scale = edge_scales
    left_offset = background_edge_offset(
        normalized[left_limit:left_inside + 1][::-1], normalized[left_bg_start:left_bg_stop], left_scale,
    )
    right_offset = background_edge_offset(
        normalized[right_inside:right_limit], normalized[right_bg_start:right_bg_stop], right_scale,
    )
    if left_offset is None or right_offset is None:
        sides = ", ".join(
            side for side, offset in (("left", left_offset), ("right", right_offset)) if offset is None
        )
        detail = f"Missing boundary ({sides}) at Range scale left={left_scale:g}, right={right_scale:g}."
        return None, "baseline_crossing_missing", None, detail

    start = left_inside - left_offset
    stop = right_inside + right_offset + 1
    width = stop - start
    if width <= 0:
        return None, "incomplete", None, f"Invalid pulse window start={start}, stop={stop}."
    if max_width and width > max_width:
        detail = f"Final width {width} samples exceeds limit {max_width}."
        return None, "pulse_width_outlier", width, detail
    # Для площади берём медиану подложки перед уточнённым началом импульса.
    baseline_stop = start - BASELINE_GAP
    baseline_start = baseline_stop - BASELINE_SAMPLES
    if baseline_start <= previous_edge:
        detail = f"Need {BASELINE_SAMPLES} samples before start={start} to subtract the background."
        return None, "baseline_window_incomplete", width, detail
    baseline = float(np.median(x[baseline_start:baseline_stop].astype(np.float64)))
    area = float(x[start:stop].sum(dtype=np.float64)) - width * baseline
    if not np.isfinite(area):
        return None, "invalid", None, "Background-subtracted area is not finite."
    return area, "valid", width, None


def log_message(message):
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"{timestamp} {message}"
    sequence = log_messages[-1][0] + 1 if log_messages else 1
    log_messages.append((sequence, line))
    print(line, flush=True)


def _release_rp():
    if last_out2_v is not None:
        try:
            disable_out2()
        except Exception as e:
            print(f"[RP] OUT2 disable error: {e}")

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
# Заголовок содержит настройки измерения, нормировку и предел ширины этого кадра.
FRAME_HEADER = struct.Struct("!4sQIBBBddddH")
FRAME_MAGIC = b"PSN9"
FRAME_DTYPE = np.dtype("<f4")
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
parser.add_argument(
    "--pulse-threshold", type=float, default=PULSE_EDGE_THRESHOLD, help="Minimum normalized CH1 gradient per sample.",
)
parser.add_argument("--edge-k", type=float, default=DEFAULT_EDGE_K)
parser.add_argument("--edge-k-left", type=float)
parser.add_argument("--edge-k-right", type=float)
parser.add_argument("--out2-base-v", type=float, default=DEFAULT_OUT2_BASE_V)


args = parser.parse_args()

capture_settings = None
last_pi = None
pending_settings = None
capture_revision = 0
profile_revision = 0
capture_phase = "starting"
pulse_state = "waiting"
normalization_pending = False
normalization_factor = None
normalization_width_ticks = None
stab_settings = None  # None означает, что ПИ выключен
stab_run = 0          # номер запуска, чтобы сбрасывать интегратор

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


def disable_out2():
    global last_out2_v
    check_rp(rp.rp_GenOutDisable(out_ch), "Выключение OUT2")
    last_out2_v = None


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
        raise ValueError(f"Threshold must be between {MIN_PULSE_THRESHOLD:g} and {MAX_PULSE_THRESHOLD:g} norm./sample.")
    return threshold


def read_edge_k(value):
    k = float(value)
    if not 0.0 <= k <= MAX_EDGE_K:
        raise ValueError(f"Edge k must be between 0 and {MAX_EDGE_K:g}.")
    return k


def read_edge_scales(request, defaults):
    return (
        read_edge_k(request.get("edge_k_left", request.get("edge_k", defaults[0]))),
        read_edge_k(request.get("edge_k_right", request.get("edge_k", defaults[1]))),
    )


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


def apply_settings(capture, base_v, threshold, scales):
    global capture_settings, capture_revision, profile_revision, pulse_state
    global out2_base_v, last_out2_v, pulse_threshold, edge_scales

    capture_changed = capture != capture_settings
    base_changed = base_v != out2_base_v
    if capture_changed:
        capture_revision += 1
        check_rp(rp.rp_AcqStop(), "Остановка захвата для настройки")
    try:
        if capture_changed:
            configure_acquisition(capture)
        if base_changed:
            check_rp(rp.rp_GenOffset(out_ch, base_v), "Установка рабочей точки OUT2")
    except RuntimeError as exc:
        try:
            if capture_changed:
                configure_acquisition(capture_settings)
            if base_changed:
                check_rp(rp.rp_GenOffset(out_ch, out2_base_v), "Восстановление рабочей точки OUT2")
        except RuntimeError as rollback_error:
            raise AcquisitionError("Unable to restore previous settings") from rollback_error
        log_message(f"[RP] Settings rejected: {exc}")
        raise RuntimeError("Settings rejected. Previous settings restored.") from exc

    if capture_changed:
        capture_settings = capture
        pulse_state = "waiting"
    if threshold != pulse_threshold or scales != edge_scales:
        pulse_threshold = threshold
        edge_scales = scales
        pulse_state = "waiting"
    if base_changed:
        out2_base_v = base_v
        last_out2_v = base_v

    profile_revision += 1


def pulse_width_limit(dec):
    if normalization_width_ticks is None:
        return 0
    # Длительность хранится в тактах АЦП, поэтому предел учитывает смену dec.
    return min(N, (MAX_WIDTH_RATIO * normalization_width_ticks + dec - 1) // dec)


def control_command(request):
    global stab_settings, stab_run, last_out2_v, pending_settings, pulse_state, last_pi
    global normalization_pending, normalization_factor, normalization_width_ticks

    if not isinstance(request, dict):
        raise ValueError("Expected a JSON object.")

    cmd = request.get("cmd")
    if cmd == "load_settings":
        capture = read_capture_settings(request["capture"])
        base_v = read_out2_base(request.get("out2_base_v", out2_base_v))
        threshold = read_pulse_threshold(request.get("pulse_threshold", pulse_threshold))
        scales = read_edge_scales(request, edge_scales)

        if stab_settings is None:
            apply_settings(capture, base_v, threshold, scales)
            pending_settings = None
            log_message(
                f"[RP] Settings loaded. Threshold = {pulse_threshold:g} norm./sample. "
                f"Range scale left = {edge_scales[0]:g}, right = {edge_scales[1]:g}. "
                f"OUT2 base = {out2_base_v:.5f} V."
            )
        else:
            if threshold != pulse_threshold:
                raise ValueError("Unlock before changing the pulse threshold.")
            if scales != edge_scales:
                raise ValueError("Unlock before changing Range scale.")
            pending_settings = {"capture": capture, "out2_base_v": base_v}
            log_message("[RP] Settings queued for the next Lock.")
    elif cmd == "connect_normalization":
        threshold = read_pulse_threshold(request["pulse_threshold"])
        scales = read_edge_scales(request, edge_scales)
        if stab_settings is None:
            if threshold != pulse_threshold or scales != edge_scales:
                apply_settings(capture_settings, out2_base_v, threshold, scales)
                log_message(
                    f"[RP] Threshold = {pulse_threshold:g} norm./sample. "
                    f"Range scale left = {edge_scales[0]:g}, right = {edge_scales[1]:g}."
                )
            normalization_factor = None
            normalization_width_ticks = None
            normalization_pending = True
            pulse_state = "waiting"
    elif cmd == "start_stab":
        if stab_settings is not None:
            raise ValueError("Unlock before starting PI again.")
        if request.get("pulse_measurement") != PULSE_MEASUREMENT:
            raise ValueError("Use the paired PC interface for automatic pulse boundaries.")

        pi = read_pi_settings(request["pi"])
        capture = pending_settings["capture"] if pending_settings is not None else capture_settings

        if capture["channels"] == "CH2":
            raise ValueError("PI requires CH1. Apply CH2-only settings with Load while unlocked.")
        if normalization_factor is None:
            raise ValueError("Waiting for a positive second-pulse area to normalize.")
        if pending_settings is not None:
            apply_settings(capture, pending_settings["out2_base_v"], pulse_threshold, edge_scales)
            pending_settings = None

        stab_settings = pi["setpoint_area"], pi["kp"], pi["ki"]
        last_pi = pi
        stab_run += 1
        pulse_state = "waiting"
        log_message(
            f"[PI] Lock armed. Power={pi['setpoint_area']:g} V, "
            f"Ki={pi['ki']:g}, Kp={pi['kp']:g}."
        )
    elif cmd == "stop_stab":
        check_rp(rp.rp_GenOffset(out_ch, out2_base_v), "Возврат OUT2 к рабочей точке")
        stab_settings = None
        last_out2_v = out2_base_v
        log_message(f"[PI] Unlock. OUT2 = {last_out2_v:.5f} V.")
    elif cmd not in ("status", "shutdown_if_unlocked"):
        raise ValueError("Unknown command.")

    shutdown = cmd == "shutdown_if_unlocked" and stab_settings is None
    if cmd == "shutdown_if_unlocked":
        if shutdown:
            disable_out2()
            log_message("[RP] Disconnected while unlocked. OUT2 disabled. Stopping.")
        else:
            log_message("[RP] Disconnected while locked. PI and OUT2 stay active.")

    response = {
        "ok": True,
        "stab_enabled": stab_settings is not None,
        "shutdown": shutdown,
        "pid": os.getpid(),
        "out2_v": last_out2_v,
        "out2_base_v": out2_base_v,
        "pulse_threshold": pulse_threshold,
        "edge_k_left": edge_scales[0],
        "edge_k_right": edge_scales[1],
        "normalization_factor": normalization_factor,
        "pulse_width_limit": pulse_width_limit(capture_settings["dec"]),
        "capture_phase": capture_phase,
        "pulse_state": pulse_state,
        "pulse_measurement": PULSE_MEASUREMENT,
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
    global normalization_pending, normalization_factor, normalization_width_ticks

    channel_map = {
        "CH1": (rp.RP_CH_1,),
        "CH2": (rp.RP_CH_2,),
        "CH1+CH2": (rp.RP_CH_1, rp.RP_CH_2),
    }
    adc_buffers = {
        channel: np.empty(N, dtype=np.float32) for channel in channel_map["CH1+CH2"]
    }
    integral = out2_base_v
    out_min, out_max = 0.0, 1.0
    active_run = -1
    frame_number = 0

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
            check_rp(
                rp.rp_AcqGetDataVNP(channel, start_pos, adc_buffer),
                f"Чтение канала {channel + 1}",
            )
            samples.append(adc_buffer)

        pulse_level = None
        pulse_state = "no_ch1"
        threshold = pulse_threshold
        frame_edge_scales = edge_scales
        max_width = pulse_width_limit(settings["dec"])
        if rp.RP_CH_1 in channels:
            ch1 = samples[channels.index(rp.RP_CH_1)]
            area, pulse_state, width, detail = measure_second_pulse_area(
                ch1, threshold=threshold, max_width=max_width, edge_scales=frame_edge_scales,
            )
            if area is None:
                log_message(f"[RP] Frame {frame_number} skipped [{pulse_state}]: {detail}")
            else:
                if normalization_pending and area > 0.0:
                    normalization_factor = NORMALIZATION_TARGET / area
                    normalization_width_ticks = width * settings["dec"]
                    max_width = pulse_width_limit(settings["dec"])
                    normalization_pending = False
                    log_message(
                        f"[RP] Pulse area normalized to {NORMALIZATION_TARGET:.3f}. "
                        f"Reference area = {area:.8g}, width = {width} samples."
                    )
                if normalization_factor is not None:
                    pulse_level = area * normalization_factor
                else:
                    log_message(
                        f"[RP] Frame {frame_number} skipped [not_normalized]: No reference area (area={area:.8g})."
                    )

        if stab_settings is not None and pulse_level is not None:
            target, kp, ki = stab_settings

            if active_run != stab_run:
                # Интегральный член содержит рабочую точку OUT2.
                integral = out2_base_v
                active_run = stab_run

            error = target - pulse_level
            delta_i = ki * error
            candidate = integral + delta_i
            requested = kp * error + candidate

            if np.isfinite(requested):
                out2_v = float(np.clip(requested, out_min, out_max))
                # Для постоянного уровня меняем смещение при нулевой амплитуде.
                check_rp(rp.rp_GenOffset(out_ch, out2_v), "Установка напряжения OUT2")
                last_out2_v = out2_v

                if not (
                    (requested > out_max and delta_i > 0)
                    or (requested < out_min and delta_i < 0)
                ):
                    integral = candidate

        log_message(f"[OUT2] Frame {frame_number}: {last_out2_v:.5f} V")
        frame_number += 1

        if args.pc_ip:
            factor = float("nan") if normalization_factor is None else normalization_factor
            header = FRAME_HEADER.pack(
                FRAME_MAGIC, STREAM_ID, revision, CHANNEL_MODES.index(settings["channels"]),
                GAIN_MODES.index(settings["mode_ch1"]), GAIN_MODES.index(settings["mode_ch2"]),
                threshold, *frame_edge_scales, factor, max_width,
            )
            frame = header + b"".join(
                channel.astype(FRAME_DTYPE, copy=False).tobytes() for channel in samples
            )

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
out2_base_v = read_out2_base(args.out2_base_v)
pulse_threshold = read_pulse_threshold(args.pulse_threshold)
edge_scales = (
    read_edge_k(args.edge_k if args.edge_k_left is None else args.edge_k_left),
    read_edge_k(args.edge_k if args.edge_k_right is None else args.edge_k_right),
)
check_rp(rp.rp_Init(), "Инициализация RP")
check_rp(rp.rp_AcqReset(), "Сброс захвата")
configure_acquisition(capture_settings)

out_ch = rp.RP_CH_2


with ControlServer(("127.0.0.1", 5001), ControlHandler) as server:
    disable_out2()
    check_rp(rp.rp_GenWaveform(out_ch, rp.RP_WAVEFORM_DC), "Режим DC на OUT2")
    check_rp(rp.rp_GenAmp(out_ch, 0.0), "Начальная амплитуда OUT2")
    check_rp(rp.rp_GenOffset(out_ch, out2_base_v), "Установка начального напряжения OUT2")
    # При ошибке включения или запуска _release_rp попробует выключить OUT2.
    last_out2_v = out2_base_v
    check_rp(rp.rp_GenOutEnable(out_ch), "Включение OUT2")
    check_rp(rp.rp_GenTriggerOnly(out_ch), "Запуск OUT2")
    log_message(f"[OUT2] Startup. OUT2 = {last_out2_v:.5f} V.")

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
