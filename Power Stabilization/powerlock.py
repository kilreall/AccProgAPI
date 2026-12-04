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
DEFAULT_PULSE_WINDOW = 17
DEFAULT_OUT2_BASE_V = 0.5
TELEMETRY_FORMAT = "pulse_level_tcp_v1"
TELEMETRY_PACKET = struct.Struct("!4sQd")
TELEMETRY_MAGIC = b"PSL1"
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
pulse_window = DEFAULT_PULSE_WINDOW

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
    if peaks.size < 2:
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


def measure_second_pulse(ch1, width=DEFAULT_PULSE_WINDOW, threshold=0.01, min_distance=100):
    x = np.asarray(ch1, dtype=np.float32)
    if width < 1 or x.size < max(3, 2 * width):
        return None, "incomplete"

    fronts = find_gradient_peaks(np.gradient(x), threshold, min_distance)
    if fronts.size < 2:
        return None, "second_front_missing"

    marker = int(fronts[1]) - 2
    if marker - width < 0 or marker + width > x.size:
        return None, "incomplete"

    before = x[marker - width:marker].sum(dtype=np.float64)
    after = x[marker:marker + width].sum(dtype=np.float64)
    level = float(after - before) / width
    if not np.isfinite(level):
        return None, "invalid"
    return level, "valid"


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


def read_pulse_window(value):
    if type(value) is not int or not 1 <= value <= N // 2:
        raise ValueError(f"Pulse window must be an integer from 1 to {N // 2} samples.")
    return value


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


def apply_settings(capture, width):
    global capture_settings, capture_revision, pulse_window, pulse_state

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
    pulse_window = width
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

    if not isinstance(request, dict):
        raise ValueError("Expected a JSON object.")

    cmd = request.get("cmd")
    if cmd == "load_settings":
        capture = read_capture_settings(request["capture"])
        width = read_pulse_window(request["pulse_window"])
        if stab_settings is None:
            apply_settings(capture, width)
            pending_settings = None
        else:
            pending_settings = {"capture": capture, "pulse_window": width}
    elif cmd == "set_out2_base":
        set_out2_base(request["out2_base_v"])
    elif cmd == "set_stream":
        # Команда приходит по SSH на локальный порт RP.
        pc_ip = str(IPv4Address(request["pc_ip"]))
    elif cmd == "start_stab":
        if stab_settings is not None:
            raise ValueError("Unlock before starting PI again.")
        pi = read_pi_settings(request["pi"])

        if pending_settings is not None:
            apply_settings(pending_settings["capture"], pending_settings["pulse_window"])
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
        "pulse_window": pulse_window,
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

        pulse_level, pulse_state = measure_second_pulse(ch1, width=pulse_window)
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
    global capture_settings, pulse_window, out2_base_v, last_out2_v, pc_ip, integral

    parser = argparse.ArgumentParser(description="Red Pitaya power stabilizer")
    parser.add_argument("--pc-ip", type=IPv4Address)
    parser.add_argument("--dec", type=int, default=256)
    parser.add_argument("--trig-src", default="CHB_PE")
    parser.add_argument("--trig-lvl", type=float, default=1.0)
    parser.add_argument("--trig-dly", type=int, default=-6800)
    parser.add_argument("--mode-ch1", default="LV")
    parser.add_argument("--mode-ch2", default="HV")
    parser.add_argument("--pulse-window", type=int, default=DEFAULT_PULSE_WINDOW)
    parser.add_argument("--out2-base-v", type=float, default=DEFAULT_OUT2_BASE_V)
    args = parser.parse_args()

    pc_ip = str(args.pc_ip) if args.pc_ip is not None else None
    capture_settings = read_capture_settings(vars(args))
    pulse_window = read_pulse_window(args.pulse_window)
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
