from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from tempfile import NamedTemporaryFile
import json
import os
import queue
import shlex
import socket
import struct
import sys
import threading
import time

import numpy as np
import paramiko
import pyqtgraph as pg
from PyQt5.QtCore import QObject, QRunnable, QThreadPool, Qt, pyqtSignal, pyqtSlot
from PyQt5.QtGui import QFontDatabase, QTextCursor
from PyQt5.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)


PULSE_MEASUREMENT = "local_edge_baseline_area_normalized_v7"
PULSE_EDGE_THRESHOLD = 0.05
MIN_PULSE_THRESHOLD = 0.000005
MAX_PULSE_THRESHOLD = 500.0
NORMALIZATION_PEAK_SAMPLES = 5
DEFAULT_EDGE_K = 12.0
MAX_EDGE_K = 1000.0
EDGE_SCALE_KEYS = ("edge_k_left", "edge_k_right")
PULSE_FRONT_DISTANCE = 100
EDGE_SEARCH_SAMPLES = 50
EDGE_GRADIENT_FRACTION = 0.10
BASELINE_GAP = 5
BASELINE_SAMPLES = 20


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
        return None, "invalid", None, None
    largest = np.partition(x, -NORMALIZATION_PEAK_SAMPLES)[-NORMALIZATION_PEAK_SAMPLES:]
    signal_scale = float(np.median(largest))
    if signal_scale <= 0.0:
        return None, "invalid_signal_scale", None, None
    normalized = x.astype(np.float64) / signal_scale

    gradient = np.gradient(normalized)
    fronts = find_gradient_peaks(gradient, threshold, PULSE_FRONT_DISTANCE)
    if fronts.size < 2:
        return None, "second_front_missing", None, None

    front = int(fronts[1])
    limit = int(fronts[2]) if fronts.size > 2 else x.size
    falls = find_gradient_peaks(-gradient, threshold, 1)
    second_falls = falls[(front < falls) & (falls < limit)]
    if not second_falls.size:
        return None, "second_fall_missing", None, None

    fall = int(second_falls[0])
    edge_distance = fall - front
    if max_width and edge_distance > max_width:
        return None, "pulse_width_outlier", edge_distance, None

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
        return None, "baseline_window_incomplete", None, None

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
        return None, "baseline_crossing_missing", None, None

    start = left_inside - left_offset
    stop = right_inside + right_offset + 1
    width = stop - start
    if width <= 0:
        return None, "incomplete", None, None
    if max_width and width > max_width:
        return None, "pulse_width_outlier", width, None
    # Для площади берём медиану подложки перед уточнённым началом импульса.
    baseline_stop = start - BASELINE_GAP
    baseline_start = baseline_stop - BASELINE_SAMPLES
    if baseline_start <= previous_edge:
        return None, "baseline_window_incomplete", width, None
    baseline = float(np.median(x[baseline_start:baseline_stop].astype(np.float64)))
    area = float(x[start:stop].sum(dtype=np.float64)) - width * baseline
    if not np.isfinite(area):
        return None, "invalid", None, None
    return area, "valid", width, (start, stop)


pg.setConfigOption("background", "w")
pg.setConfigOption("foreground", "k")

N = 16384
FRAME_HEADER = struct.Struct("!4sQIBBBddddH")
FRAME_MAGIC = b"PSN9"
FRAME_DTYPE = np.dtype("<f4")
CHANNEL_MODES = ("CH1", "CH2", "CH1+CH2")
GAIN_MODES = ("LV", "HV")
SCALE_V = {"HV": 20.0, "LV": 1.0}
RP_VERSION_ERROR = "RP version mismatch. Stop the old process and run the paired PowerStab.py."


def local_ipv4_for_rp(rp_ip):
    destination = (rp_ip, 22)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        # Выбираем интерфейс по маршруту к RP, не отправляя UDP-данные.
        probe.connect(destination)
        try:
            pc_ip = probe.getsockname()[0]
        except OSError:
            pc_ip = None
    if pc_ip and pc_ip != "0.0.0.0":
        return pc_ip

    # Winsock иногда не возвращает адрес UDP-сокета до обмена данными.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(1.0)
        probe.connect(destination)
        pc_ip = probe.getsockname()[0]
    if pc_ip == "0.0.0.0":
        raise OSError("Windows did not provide a local IPv4 address.")
    return pc_ip


def delta_encode(data):
    delta = data.copy()
    delta[:, 1:] = data[:, 1:] - data[:, :-1]
    return delta


class UploadDialog(QDialog):
    uploaded = pyqtSignal(str)

    def __init__(
        self, rp_ip, ssh_user="root", ssh_pass="root",
        remote_dir="/root", parent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle("Upload script to Red Pitaya")
        self.setModal(True)
        self.rp_ip = rp_ip
        self.ssh_user = ssh_user
        self.ssh_pass = ssh_pass
        self.remote_dir = remote_dir
        self.remote_path = None
        self.upload_worker = None
        self._build_ui()

    def _build_ui(self):
        self.local_input = QLineEdit()
        self.local_input.setPlaceholderText("C:/path/to/stream.py")
        self.browse_btn = QPushButton("Browse…")
        self.browse_btn.clicked.connect(self._browse)

        file_row = QHBoxLayout()
        file_row.addWidget(self.local_input)
        file_row.addWidget(self.browse_btn)

        self.remote_label = QLabel(f"Destination: {self.remote_dir}/<filename>")
        self.status = QLabel("")
        self.status.setWordWrap(True)

        self.upload_btn = QPushButton("Upload")
        self.upload_btn.clicked.connect(self._upload)
        self.close_btn = QPushButton("Close")
        self.close_btn.clicked.connect(self.reject)

        button_row = QHBoxLayout()
        button_row.addStretch()
        button_row.addWidget(self.upload_btn)
        button_row.addWidget(self.close_btn)

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Local script:"))
        layout.addLayout(file_row)
        layout.addWidget(self.remote_label)
        layout.addWidget(self.status)
        layout.addLayout(button_row)
        self.resize(430, 190)

    def _browse(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Choose script", "", "Python files (*.py);;All files (*)"
        )
        if path:
            self.local_input.setText(path)
            self.remote_path = f"{self.remote_dir}/{os.path.basename(path)}"
            self.remote_label.setText(f"Destination: {self.remote_path}")

    def _upload(self):
        local = self.local_input.text().strip()
        if not local or not os.path.isfile(local):
            self.status.setText("File not found")
            return
        if self.upload_worker is not None:
            return

        self.remote_path = f"{self.remote_dir}/{os.path.basename(local)}"
        self.upload_btn.setEnabled(False)
        self.browse_btn.setEnabled(False)
        self.close_btn.setEnabled(False)
        self.status.setText("Uploading…")

        self.upload_worker = UploadWorker(
            rp_ip=self.rp_ip,
            ssh_user=self.ssh_user,
            ssh_pass=self.ssh_pass,
            local_path=local,
            remote_path=self.remote_path,
        )
        self.upload_worker.signals.status.connect(self.status.setText)
        self.upload_worker.signals.error.connect(self._on_error)
        self.upload_worker.signals.success.connect(self._on_success)
        self.upload_worker.signals.finished.connect(self._on_finished)
        QThreadPool.globalInstance().start(self.upload_worker)

    def _on_error(self, message):
        self.status.setText(f"Error: {message}")

    def _on_success(self, remote_path):
        name = os.path.basename(remote_path)
        self.uploaded.emit(name)
        self.status.setText(f"Uploaded: {remote_path}")
        self.status.setStyleSheet("color: #060;")

    def _on_finished(self):
        self.upload_btn.setEnabled(True)
        self.browse_btn.setEnabled(True)
        self.close_btn.setEnabled(True)
        self.upload_worker = None


class UploadWorkerSignals(QObject):
    finished = pyqtSignal()
    error = pyqtSignal(str)
    status = pyqtSignal(str)
    success = pyqtSignal(str)


class UploadWorker(QRunnable):
    def __init__(
        self, rp_ip, ssh_user, ssh_pass, local_path,
        remote_path="/root/stream.py",
    ):
        super().__init__()
        self.rp_ip = rp_ip
        self.ssh_user = ssh_user
        self.ssh_pass = ssh_pass
        self.local_path = local_path
        self.remote_path = remote_path
        self.signals = UploadWorkerSignals()

    @pyqtSlot()
    def run(self):
        client = None
        try:
            if not os.path.isfile(self.local_path):
                self.signals.error.emit(f"Local file not found: {self.local_path}")
                return
            if os.path.getsize(self.local_path) == 0:
                self.signals.error.emit("The local file is empty")
                return

            self.signals.status.emit(f"Connecting to {self.rp_ip}…")
            client = paramiko.SSHClient()
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            client.connect(
                self.rp_ip,
                username=self.ssh_user,
                password=self.ssh_pass,
                timeout=10,
            )

            self.signals.status.emit(
                f"Uploading {os.path.basename(self.local_path)} to "
                f"{self.remote_path}…"
            )
            sftp = client.open_sftp()
            try:
                sftp.put(self.local_path, self.remote_path)
            finally:
                sftp.close()

            self.signals.status.emit("Setting execute permissions…")
            cmd = f"chmod +x {shlex.quote(self.remote_path)}"
            _, stdout, stderr = client.exec_command(cmd)
            exit_status = stdout.channel.recv_exit_status()
            if exit_status != 0:
                error = stderr.read().decode(errors="replace").strip()
                print(f"[Upload] chmod: {error}", file=sys.stderr)
                self.signals.error.emit(f"chmod exited with code {exit_status}")
                return

            self.signals.status.emit(f"Done: {self.remote_path}")
            self.signals.success.emit(self.remote_path)
        except Exception as exc:
            print(f"[Upload] {exc}", file=sys.stderr)
            self.signals.error.emit(f"Upload failed ({type(exc).__name__})")
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
            self.signals.finished.emit()


# Выполняется на RP. Дочерний процесс удерживает блокировку до завершения.
REMOTE_LAUNCHER = """\
import fcntl
import os
import socket
import subprocess
import sys
import time


def control_listening():
    try:
        with socket.create_connection(("127.0.0.1", 5001), timeout=0.25):
            return True
    except OSError:
        return False


def main():
    if control_listening():
        return

    script, *script_args = sys.argv[1:]
    folder = os.path.dirname(script)
    lock_path = os.path.join(folder, ".powerstab-control-5001.lock")
    process = None

    with open(lock_path, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            if control_listening():
                return
            if not os.path.isfile(script):
                raise SystemExit(f"Script not found: {script}")

            env = os.environ.copy()
            rp_python = "/opt/redpitaya/lib/python"
            previous_path = env.get("PYTHONPATH")
            env["PYTHONPATH"] = (
                f"{rp_python}:{previous_path}" if previous_path else rp_python
            )
            process = subprocess.Popen(
                [sys.executable, "-u", script, *script_args],
                cwd=folder,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                pass_fds=(lock.fileno(),),
            )

    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if control_listening():
            return
        if process is not None and process.poll() is not None:
            raise SystemExit(f"Script exited with code {process.returncode}.")
        time.sleep(0.2)

    raise SystemExit("Port 5001 did not open.")


main()
"""

REMOTE_WAIT_FOR_EXIT = """\
import sys
import time
from pathlib import Path

stat = Path("/proc") / str(int(sys.argv[1])) / "stat"
deadline = time.monotonic() + 5
while time.monotonic() < deadline:
    try:
        state = stat.read_text().rsplit(")", 1)[1].split()[0]
    except FileNotFoundError:
        break
    if state == "Z":
        break
    time.sleep(0.1)
else:
    raise SystemExit("RP process did not exit within five seconds.")
"""


class StabSignals(QObject):
    reply = pyqtSignal(str, object)
    finished = pyqtSignal()


class StabWorker(QRunnable):
    def __init__(self, host, user, password, launch_command, pulse_threshold, edge_scales):
        super().__init__()
        self.host = host
        self.user = user
        self.password = password
        self.launch_command = launch_command
        self.requests = queue.Queue()
        self.requests.put_nowait({
            "cmd": "connect_normalization", "pulse_threshold": pulse_threshold,
            **dict(zip(EDGE_SCALE_KEYS, edge_scales)),
        })
        self.stopped = threading.Event()
        self.signals = StabSignals()

    def ensure_remote_running(self, ssh):
        self.run_remote_command(ssh, self.launch_command, timeout=20)

    def run_remote_command(self, ssh, command, timeout):
        _, stdout, stderr = ssh.exec_command(command, timeout=timeout)
        channel = stdout.channel
        deadline = time.monotonic() + timeout
        try:
            while not channel.exit_status_ready():
                if self.stopped.wait(0.1):
                    return
                if time.monotonic() >= deadline:
                    raise TimeoutError("Timed out waiting for the RP command.")

            if channel.recv_exit_status() != 0:
                error = stderr.read(4096).decode("utf-8", errors="replace").strip()
                raise RuntimeError(error or "RP did not confirm the command.")
        finally:
            channel.close()

    @pyqtSlot()
    def run(self):
        ssh = None
        startup_checked = False
        log_cursor = 0
        log_stream_id = None
        try:
            while not self.stopped.is_set():
                try:
                    request = self.requests.get(timeout=0.5)
                except queue.Empty:
                    request = {"cmd": "status"}

                if self.stopped.is_set():
                    break

                try:
                    if ssh is None:
                        ssh = paramiko.SSHClient()
                        ssh.load_system_host_keys()
                        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
                        ssh.connect(
                            self.host,
                            username=self.user,
                            password=self.password,
                            timeout=3,
                            banner_timeout=3,
                            auth_timeout=3,
                        )

                    if (
                        not startup_checked and not self.stopped.is_set()
                        and request["cmd"] != "shutdown_if_unlocked"
                    ):
                        self.signals.reply.emit("status", {"starting": True})
                        try:
                            self.ensure_remote_running(ssh)
                        except (OSError, EOFError, RuntimeError, paramiko.SSHException) as exc:
                            if not self.stopped.is_set():
                                self.signals.reply.emit("status", {"startup_error": str(exc)})
                            return
                        startup_checked = True

                    if self.stopped.is_set():
                        break

                    with ssh.get_transport().open_channel(
                        "direct-tcpip",
                        ("127.0.0.1", 5001),
                        ("127.0.0.1", 0),
                        timeout=3,
                    ) as channel:
                        channel.settimeout(3)
                        request_with_log = {
                            **request, "log_after": log_cursor, "log_stream_id": log_stream_id,
                        }
                        line = json.dumps(request_with_log, allow_nan=False) + "\n"
                        channel.sendall(line.encode("utf-8"))
                        with channel.makefile("rb") as stream:
                            reply = json.loads(stream.readline())

                    if reply.get("ok") and "log_cursor" in reply:
                        log_cursor = reply["log_cursor"]
                        log_stream_id = reply["stream_id"]

                    if request["cmd"] == "shutdown_if_unlocked" and reply.get("shutdown"):
                        command = shlex.join([
                            "/usr/bin/python3", "-c", REMOTE_WAIT_FOR_EXIT, str(reply["pid"]),
                        ])
                        self.run_remote_command(ssh, command, timeout=7)

                except (OSError, EOFError, ValueError, KeyError, RuntimeError, paramiko.SSHException) as exc:
                    if ssh is not None:
                        ssh.close()
                        ssh = None
                    reply = {"ok": False, "error": str(exc)}

                if not self.stopped.is_set():
                    self.signals.reply.emit(request["cmd"], reply)
                if request["cmd"] == "shutdown_if_unlocked":
                    break
        finally:
            if ssh is not None:
                ssh.close()
            self.signals.finished.emit()


class TriggerWorkerSignals(QObject):
    finished = pyqtSignal()
    listening = pyqtSignal()
    data = pyqtSignal(object, object, object, object, object)
    connected = pyqtSignal(bool)
    protocol_error = pyqtSignal(str)
    save_error = pyqtSignal(str)


class TriggerWorker(QRunnable):
    def __init__(
        self, rp_ip, pc_ip, dec, trig_src, trig_lvl, trig_dly,
        mode_ch1, mode_ch2, ch, remote_script="/root/PowerStab.py",
        *, out2_base_v=0.5, pulse_threshold=PULSE_EDGE_THRESHOLD, edge_scales=(DEFAULT_EDGE_K, DEFAULT_EDGE_K),
    ):
        super().__init__()
        self.rp_ip = rp_ip
        self.pc_ip = pc_ip
        self.dec = dec
        self.trig_src = trig_src
        self.trig_lvl = trig_lvl
        self.trig_dly = trig_dly
        self.mode_ch1 = mode_ch1
        self.mode_ch2 = mode_ch2
        self.ch = ch
        self.remote_script = remote_script
        self.out2_base_v = out2_base_v
        self.pulse_threshold = pulse_threshold
        self.edge_scales = edge_scales
        self.data_port = 5000
        self.ssh_user = "root"
        self.ssh_pass = "root"
        self.signals = TriggerWorkerSignals()

        self._is_running = True
        self.server_sock = None
        self.conn = None

        self.record_settings = None
        self.record_stream = None
        self.record_lock = threading.Lock()
        self.temp_file = None
        self.save_pool = ThreadPoolExecutor(max_workers=1)

    def remote_launch_command(self):
        return shlex.join([
            "/usr/bin/python3", "-c", REMOTE_LAUNCHER, self.remote_script,
            "--pc-ip", self.pc_ip,
            "--trig-lvl", str(self.trig_lvl),
            "--trig-dly", str(self.trig_dly),
            "--trig-src", self.trig_src,
            "--dec", str(self.dec),
            "--mode-ch1", self.mode_ch1,
            "--mode-ch2", self.mode_ch2,
            "--channels", self.ch,
            "--out2-base-v", str(self.out2_base_v),
            "--pulse-threshold", str(self.pulse_threshold),
            "--edge-k-left", str(self.edge_scales[0]),
            "--edge-k-right", str(self.edge_scales[1]),
        ])

    def wait_connection(self):
        print("Waiting for Red Pitaya…")
        while self._is_running:
            try:
                self.conn, addr = self.server_sock.accept()
                if self._is_running:
                    self.conn.settimeout(1.0)
                    print(f"Connected from {addr}")
                    self.signals.connected.emit(True)
                return
            except socket.timeout:
                continue
            except OSError:
                return

    def receive_loop(self):
        buffer = bytearray()

        while self._is_running:
            try:
                data = self.conn.recv(65536)
            except socket.timeout:
                continue
            except OSError as exc:
                if self._is_running:
                    print(f"[TriggerWorker] recv error: {exc}")
                break

            if not data:
                break

            buffer.extend(data)
            while self._is_running and len(buffer) >= FRAME_HEADER.size:
                (
                    magic, stream_id, revision, channel_code, gain1, gain2,
                    threshold, left_scale, right_scale, normalization_factor, max_width,
                ) = FRAME_HEADER.unpack_from(buffer)
                if (
                    magic != FRAME_MAGIC or channel_code >= len(CHANNEL_MODES)
                    or gain1 >= len(GAIN_MODES) or gain2 >= len(GAIN_MODES)
                    or not MIN_PULSE_THRESHOLD <= threshold <= MAX_PULSE_THRESHOLD
                    or not 0.0 <= left_scale <= MAX_EDGE_K
                    or not 0.0 <= right_scale <= MAX_EDGE_K
                    or max_width > N
                ):
                    self._is_running = False
                    message = RP_VERSION_ERROR if magic != FRAME_MAGIC else "RP sent an invalid frame header."
                    self.signals.protocol_error.emit(message)
                    return

                channels = CHANNEL_MODES[channel_code]
                mode_ch1, mode_ch2 = GAIN_MODES[gain1], GAIN_MODES[gain2]
                dual_channel = channels == "CH1+CH2"
                frame_end = FRAME_HEADER.size + FRAME_DTYPE.itemsize * N * (2 if dual_channel else 1)
                if len(buffer) < frame_end:
                    break

                frame = buffer[FRAME_HEADER.size:frame_end]
                del buffer[:frame_end]
                packet = np.frombuffer(frame, dtype=FRAME_DTYPE)
                stream = (stream_id, revision, channels, mode_ch1, mode_ch2)
                self.record_packet(packet, stream)
                level = None
                width = None
                pulse_bounds = None
                if channels != "CH2":
                    area, pulse_state, candidate_width, pulse_bounds = measure_second_pulse_area(
                        packet[:N], threshold=threshold, max_width=max_width,
                        edge_scales=(left_scale, right_scale),
                    )
                    if pulse_state != "pulse_width_outlier":
                        width = candidate_width
                    if area is not None and np.isfinite(normalization_factor) and normalization_factor > 0.0:
                        level = area * normalization_factor

                waveform = (packet[:N], packet[N:]) if dual_channel else packet
                self.signals.data.emit(waveform, level, width, pulse_bounds, stream)

    def cleanup(self):
        if self.conn is not None:
            self.conn.close()
        if self.server_sock is not None:
            self.server_sock.close()

    @pyqtSlot()
    def run(self):
        try:
            try:
                self.server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                self.server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                self.server_sock.bind(("0.0.0.0", self.data_port))
                self.server_sock.listen(1)
                self.server_sock.settimeout(1.0)
            except OSError as exc:
                if self._is_running:
                    print(f"[TriggerWorker] listen failed: {exc}")
                return

            if self._is_running:
                self.signals.listening.emit()

            while self._is_running:
                self.wait_connection()
                if self.conn is None or not self._is_running:
                    break

                try:
                    self.receive_loop()
                finally:
                    self.conn.close()
                    self.conn = None
                    self.signals.connected.emit(False)
        finally:
            try:
                self._is_running = False
                self.set_recording(None)
                self.save_pool.shutdown(wait=True)
            finally:
                try:
                    self.cleanup()
                finally:
                    self.signals.finished.emit()

    def set_recording(self, settings):
        with self.record_lock:
            if settings is None:
                self._finish_recording()
            elif self._is_running and self.record_settings is None:
                self.record_settings = settings

    def _finish_recording(self):
        # Вызывается под record_lock.
        raw_file = self.temp_file
        settings = self.record_settings
        stream = self.record_stream
        self.temp_file = None
        self.record_settings = None
        self.record_stream = None
        if raw_file is not None:
            self.save_pool.submit(self.save_data, raw_file, settings, stream)

    def record_packet(self, packet, stream):
        with self.record_lock:
            if self.record_settings is None:
                return

            if self.record_stream is not None and self.record_stream != stream:
                settings = self.record_settings
                self._finish_recording()
                self.record_settings = settings
            self.record_stream = stream

            # Сохраняем прежний формат NPZ и шаги Q в эквивалентных кодах АЦП.
            _, _, channels, mode_ch1, mode_ch2 = stream
            if channels == "CH1+CH2":
                modes = (mode_ch1, mode_ch2)
            else:
                modes = (mode_ch1 if channels == "CH1" else mode_ch2,)
            scale = np.array([8191.0 / SCALE_V[mode] for mode in modes])[:, None]
            codes = np.rint(packet.reshape(len(modes), N) * scale)
            limits = np.iinfo(np.int16)
            np.clip(codes, limits.min, limits.max, out=codes)
            frame = codes.astype("<i2").tobytes()

            try:
                if self.temp_file is None:
                    self.temp_file = NamedTemporaryFile(
                        mode="wb",
                        prefix="trigger_",
                        suffix=".tmp",
                        delete=False,
                        buffering=0,
                    )
                if self.temp_file.write(frame) != len(frame):
                    raise OSError("Incomplete write to the temporary file")
            except OSError as exc:
                self._finish_recording()
                print(f"[Save] Could not record the frame: {exc}", file=sys.stderr)
                self.signals.save_error.emit(
                    "Could not write the frame to the temporary file."
                )

    def save_data(self, raw_file, settings, stream):
        folder, q_ch1, q_ch2 = settings
        channels = stream[2]
        raw_path = raw_file.name
        archive_path = None

        def encode(data, q):
            if q > 1:
                data = np.rint(data / q).astype(np.int16)
            return delta_encode(data)

        try:
            raw_file.close()

            channel_count = 2 if channels == "CH1+CH2" else 1
            frame_size = N * channel_count
            frame_count = os.path.getsize(raw_path) // (2 * frame_size)
            if frame_count == 0:
                os.remove(raw_path)
                return

            frames = np.fromfile(
                raw_path, dtype="<i2", count=frame_count * frame_size
            ).reshape(frame_count, channel_count, N)

            if channels == "CH1+CH2":
                fields = {
                    "CH1": encode(frames[:, 0], q_ch1),
                    "CH2": encode(frames[:, 1], q_ch2),
                    "quant_step_ch1_codes": q_ch1 or 1,
                    "quant_step_ch2_codes": q_ch2 or 1,
                }
            else:
                q = q_ch1 if channels == "CH1" else q_ch2
                fields = {
                    "data": encode(frames[:, 0], q),
                    "quant_step_codes": q or 1,
                }

            os.makedirs(folder, exist_ok=True)
            now = datetime.now()
            filename = os.path.join(folder, f"trigger_{now:%Y%m%d_%H%M%S_%f}.npz")

            with NamedTemporaryFile(
                dir=folder, suffix=".part", delete=False
            ) as archive:
                archive_path = archive.name
                np.savez_compressed(
                    archive,
                    **fields,
                    encoding="delta_int16",
                    samples=frame_count * N,
                    timestamp=now.isoformat(),
                    ip=self.rp_ip,
                )

            os.replace(archive_path, filename)
            print(f"Saved {frame_count} frames -> {filename}")
            os.remove(raw_path)
        except Exception as exc:
            print(f"[Save] {exc}", file=sys.stderr)
            self.signals.save_error.emit(
                f"Could not save the recording.\nTemporary file: {raw_path}"
            )
        finally:
            if archive_path is not None:
                try:
                    os.remove(archive_path)
                except OSError:
                    pass

    def stop(self):
        self._is_running = False

        if self.server_sock is not None:
            try:
                self.server_sock.close()
            except OSError:
                pass

        conn = self.conn
        if conn is not None:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


class MainWindow(QWidget):
    def __init__(self):
        super().__init__()
        self.ip = "192.168.54.228"
        self.remote_dir = "/root"

        self.path = os.path.abspath("Power Stabilization RP")
        self.q_ch1 = 0
        self.q_ch2 = 0

        self.threadpool = QThreadPool()
        self.threadpool.setMaxThreadCount(max(2, self.threadpool.maxThreadCount()))
        self.trigger_worker = None
        self.last_frame_time = None
        self.frame_counter = 0
        self.pulse_history = deque(maxlen=200)
        self.wave_connected = False
        self.disconnect_pending = False

        self.stab_worker = None
        self.stab_ready = False
        self.stab_enabled = False
        self.stab_pending = False
        self.current_profile = None
        self.plot_stream = None
        self.control_error = ""
        self.connection_error = ""
        self.initUI()
        self.report_pc_ip(self.ip_input.text().strip())

    def initUI(self):
        self.save_settings_button = QPushButton("Save Settings")
        self.save_settings_button.clicked.connect(self.open_save_settings)
        self.save_checkbox = QCheckBox("Save")
        self.save_checkbox.setChecked(False)
        self.save_checkbox.toggled.connect(self.toggle_saving)

        self.ip_input = QLineEdit(self.ip)
        self.ip_input.setFixedSize(110, 25)
        self.ip_input.setPlaceholderText("192.168.54.228")
        self.ip_input.textChanged.connect(self.on_ip_changed)

        self.dec_input = QComboBox()
        self.dec_input.setFixedSize(60, 25)
        self.dec_input.addItems([
            "1", "2", "4", "8", "16", "32", "64", "128",
            "256", "512", "1024",
        ])
        self.dec_input.setCurrentText("256")

        self.trig_input = QComboBox()
        self.trig_input.setFixedSize(90, 25)
        self.trig_input.addItems(["CHA_PE", "CHA_NE", "CHB_PE", "CHB_NE"])
        self.trig_input.setCurrentText("CHB_PE")

        self.mode_ch1_input = QComboBox()
        self.mode_ch1_input.setFixedSize(60, 25)
        self.mode_ch1_input.addItems(["LV", "HV"])
        self.mode_ch1_input.setCurrentText("LV")

        self.mode_ch2_input = QComboBox()
        self.mode_ch2_input.setFixedSize(60, 25)
        self.mode_ch2_input.addItems(["LV", "HV"])
        self.mode_ch2_input.setCurrentText("HV")

        self.ch_input = QComboBox()
        self.ch_input.setFixedSize(90, 25)
        self.ch_input.addItems(["CH1", "CH2", "CH1+CH2"])
        self.ch_input.setCurrentText("CH1+CH2")

        self.trig_lvl = QDoubleSpinBox()
        self.trig_lvl.setFixedSize(60, 25)
        self.trig_lvl.setRange(-20, 20)
        self.trig_lvl.setValue(1.0)

        self.trig_dly = QSpinBox()
        self.trig_dly.setFixedSize(60, 25)
        self.trig_dly.setRange(-8192, 100000)
        self.trig_dly.setValue(-6800)

        self.threshold_input = QDoubleSpinBox()
        self.threshold_input.setFixedSize(90, 25)
        self.threshold_input.setDecimals(6)
        self.threshold_input.setRange(MIN_PULSE_THRESHOLD, MAX_PULSE_THRESHOLD)
        self.threshold_input.setSingleStep(0.005)
        self.threshold_input.setValue(PULSE_EDGE_THRESHOLD)
        self.threshold_input.setToolTip(
            "Minimum CH1 gradient per sample after dividing by the median of the five largest CH1 samples. "
            "Applied on Connect or Load while unlocked."
        )

        self.edge_scale_inputs = (QDoubleSpinBox(), QDoubleSpinBox())
        threshold_row = QWidget()
        threshold_layout = QGridLayout(threshold_row)
        threshold_layout.setContentsMargins(0, 0, 0, 0)
        threshold_layout.addWidget(QLabel("Threshold (norm./sample):"), 0, 0)
        threshold_layout.addWidget(self.threshold_input, 1, 0, Qt.AlignLeft)
        for index, (field, side) in enumerate(zip(self.edge_scale_inputs, ("left", "right"))):
            field.setFixedSize(72, 25)
            field.setDecimals(3)
            field.setRange(0.0, MAX_EDGE_K)
            field.setValue(DEFAULT_EDGE_K)
            field.setToolTip(
                f"Multiplier for the background step at the {side} edge. "
                "Applied on Connect or Load while unlocked."
            )
            threshold_layout.addWidget(QLabel(f"Range scale ({side})"), 2 * index, 1)
            threshold_layout.addWidget(field, 2 * index + 1, 1, Qt.AlignLeft)
        threshold_layout.setColumnStretch(2, 1)

        self.out2_base_input = QDoubleSpinBox()
        self.out2_base_input.setFixedSize(82, 25)
        self.out2_base_input.setDecimals(5)
        self.out2_base_input.setRange(0.0, 1.0)
        self.out2_base_input.setSingleStep(0.001)
        self.out2_base_input.setValue(0.5)
        self.out2_base_input.setToolTip("OUT2 working point in volts, applied at startup or with Load.")

        self.connection_button = QPushButton("Connect")
        self.connection_button.clicked.connect(self.toggle_connection)
        self.load_button = QPushButton("Load")
        self.load_button.clicked.connect(self.load_settings)

        self.area_input = QDoubleSpinBox()
        self.area_input.setDecimals(6)
        self.area_input.setRange(-1e9, 1e9)
        self.area_input.setSingleStep(0.001)
        self.area_input.setFixedSize(116, 25)
        self.area_input.setToolTip("Second-pulse level setpoint in volts.")

        self.ki_input = QLineEdit("0")
        self.ki_input.setFixedSize(64, 25)

        self.kp_input = QLineEdit("0")
        self.kp_input.setFixedSize(64, 25)

        self.lock_button = QPushButton("Lock")
        self.lock_button.clicked.connect(self.toggle_lock)
        self.lock_button.setToolTip("Start PI using the current Power, Ki and Kp.")
        self.load_button.setToolTip("Send acquisition settings, threshold, range scales and OUT2 base to Red Pitaya.")
        self.area_input.valueChanged.connect(self.update_lock_button)
        self.ki_input.textChanged.connect(self.update_lock_button)
        self.kp_input.textChanged.connect(self.update_lock_button)
        self.stab_status = QLabel("PI control: disconnected")
        self.pulse_area_label = QLabel("Pulse level: —")
        self.pulse_area_label.setToolTip("Second-pulse area scaled to 0.140 on the first valid frame after Connect.")
        self.stab_status.setWordWrap(True)

        self.plot_widget_ch1 = pg.PlotWidget()
        self.plot_widget_ch1.setTitle("CH1")
        self.plot_widget_ch1.showGrid(x=True, y=True)
        ch1_pen = pg.mkPen(color="b", width=1)
        self.plot1 = self.plot_widget_ch1.plot(pen=ch1_pen, name="CH1")
        self.plot1_tail = self.plot_widget_ch1.plot(pen=ch1_pen)
        pulse_color = (255, 140, 0)
        self.pulse_curve = self.plot_widget_ch1.plot(
            pen=pg.mkPen(color=pulse_color, width=1),
            symbolSize=3, symbolPen=None, symbolBrush=pulse_color,
        )
        self.pulse_curve.setZValue(1)

        self.plot_widget_ch2 = pg.PlotWidget()
        self.plot_widget_ch2.setTitle("CH2")
        self.plot_widget_ch2.showGrid(x=True, y=True)
        self.plot2 = self.plot_widget_ch2.plot(
            pen=pg.mkPen(color="r", width=1), name="CH2"
        )
        self.plot_widget_ch1.setXLink(self.plot_widget_ch2)

        self.script_name_input = QLineEdit("PowerStab.py")
        self.script_name_input.setFixedSize(160, 25)
        self.script_name_input.setPlaceholderText("PowerStab.py")
        self.script_name_input.setToolTip("Script filename on Red Pitaya (/root)")
        self.script_button = QPushButton("⚙")
        self.script_button.setFixedSize(32, 25)
        self.script_button.setToolTip("Upload script to Red Pitaya")
        self.script_button.clicked.connect(self.open_upload_dialog)

        top_layout = QHBoxLayout()
        top_layout.addStretch()
        top_layout.addWidget(QLabel("Script:"))
        top_layout.addWidget(self.script_name_input)
        top_layout.addWidget(self.script_button)

        left_widget = QWidget()
        left_widget.setMinimumWidth(170)
        left_layout = QVBoxLayout(left_widget)
        fields = (
            ("RP IP:", self.ip_input),
            ("Decimation:", self.dec_input),
            ("Trigger source:", self.trig_input),
            ("Mode CH1:", self.mode_ch1_input),
            ("Mode CH2:", self.mode_ch2_input),
            ("Channels:", self.ch_input),
            ("Trigger level:", self.trig_lvl),
            ("Trigger delay:", self.trig_dly),
        )
        for label, field in fields:
            left_layout.addWidget(QLabel(label))
            left_layout.addWidget(field)
        left_layout.addWidget(threshold_row)
        left_layout.addWidget(QLabel("OUT2 base (V):"))
        left_layout.addWidget(self.out2_base_input)

        connection_row = QHBoxLayout()
        connection_row.addWidget(self.connection_button)
        connection_row.addWidget(self.load_button)
        left_layout.addLayout(connection_row)

        pi_layout = QGridLayout()
        pi_layout.setHorizontalSpacing(8)
        pi_layout.setVerticalSpacing(4)

        pi_fields = (
            ("Kp", self.kp_input),
            ("Ki", self.ki_input),
            ("Power", self.area_input),
        )
        align = Qt.AlignLeft | Qt.AlignVCenter
        for row, (label, field) in enumerate(pi_fields):
            pi_layout.addWidget(QLabel(label), row, 0, align)
            pi_layout.addWidget(field, row, 1, align)

        pi_layout.setColumnStretch(2, 1)
        left_layout.addLayout(pi_layout)

        left_layout.addWidget(self.lock_button)
        left_layout.addWidget(self.stab_status)
        left_layout.addWidget(self.pulse_area_label)

        save_row = QHBoxLayout()
        save_row.addWidget(self.save_settings_button)
        save_row.addWidget(self.save_checkbox)
        left_layout.addLayout(save_row)

        self.plot_widget_area = pg.PlotWidget()
        self.plot_widget_area.setFixedHeight(140)
        self.plot_widget_area.setLabel("bottom", "Frame")
        self.plot_widget_area.setLabel("left", "Normalized level (mV)")
        self.plot_widget_area.showGrid(x=True, y=True, alpha=0.25)
        self.area_curve = self.plot_widget_area.plot(
            pen=pg.mkPen(color="b", width=1.5),
            symbol="o",
            symbolSize=8,
            symbolBrush="#124587",
            symbolPen=pg.mkPen(color="w", width=1),
        )

        self.plot_widget_width = pg.PlotWidget()
        self.plot_widget_width.setFixedHeight(110)
        self.plot_widget_width.setLabel("bottom", "Frame")
        self.plot_widget_width.setLabel("left", "Width (samples)")
        self.plot_widget_width.showGrid(x=True, y=True, alpha=0.25)
        self.plot_widget_width.setXLink(self.plot_widget_area)
        self.width_curve = self.plot_widget_width.plot(
            pen=pg.mkPen(color="#a05a00", width=1.5),
            symbol="o",
            symbolSize=5,
            symbolBrush="#a05a00",
            symbolPen=None,
        )

        self.clear_area_button = QPushButton("Clear")
        self.clear_area_button.clicked.connect(self.clear_pulse_plots)
        area_row = QHBoxLayout()
        area_row.addWidget(QLabel("Second pulse level and width"))
        area_row.addStretch()
        area_row.addWidget(self.clear_area_button)

        self.rp_log = QPlainTextEdit()
        self.rp_log.setReadOnly(True)
        self.rp_log.setMaximumBlockCount(1000)
        self.rp_log.setMaximumHeight(150)
        self.rp_log.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        self.rp_log.setPlaceholderText("Waiting for messages from Red Pitaya…")

        right_layout = QVBoxLayout()
        right_layout.addWidget(self.plot_widget_ch1, 1)
        right_layout.addWidget(self.plot_widget_ch2, 1)
        right_layout.addLayout(area_row)
        right_layout.addWidget(self.plot_widget_area)
        right_layout.addWidget(self.plot_widget_width)
        right_layout.addWidget(QLabel("Red Pitaya log"))
        right_layout.addWidget(self.rp_log)

        main_layout = QHBoxLayout()
        main_layout.addWidget(left_widget)
        main_layout.addLayout(right_layout, 1)

        outer_layout = QVBoxLayout(self)
        outer_layout.addLayout(top_layout)
        outer_layout.addLayout(main_layout)
        self.setGeometry(150, 100, 1000, 780)
        self.setWindowTitle("Red Pitaya Power Stabilizer")
        self.update_connection_button()

    def update_connection_button(self):
        if not self.wave_connected:
            self.pulse_area_label.setText("Pulse level: —")
        active = self.trigger_worker is not None or self.stab_worker is not None
        if self.disconnect_pending:
            text = "Disconnecting…"
        elif not active:
            text = "Connect"
        else:
            text = "Disconnect" if self.wave_connected else "Cancel"

        self.connection_button.setText(text)
        self.connection_button.setEnabled(not self.disconnect_pending)
        self.save_checkbox.setEnabled(not self.disconnect_pending)
        for field in (self.ip_input, self.script_name_input):
            field.setEnabled(not active)
        self.update_lock_button()

    def update_lock_button(self):
        self.lock_button.setText("Unlock" if self.stab_enabled else "Lock")
        ready = self.stab_ready and not self.stab_pending and not self.disconnect_pending
        profile = self.current_profile or {}
        next_profile = profile.get("pending") or profile
        capture = next_profile.get("capture")
        can_start = (
            capture is not None and capture["channels"] != "CH2"
            and profile.get("normalization_factor") is not None
            and self.read_pi_inputs() is not None
        )
        self.lock_button.setEnabled(ready and (self.stab_enabled or can_start))
        self.load_button.setEnabled(ready)
        edge_settings_enabled = (
            not self.stab_enabled and not self.stab_pending and not self.disconnect_pending
            and (self.stab_ready or not (self.trigger_worker or self.stab_worker))
        )
        self.threshold_input.setEnabled(edge_settings_enabled)
        for field in self.edge_scale_inputs:
            field.setEnabled(edge_settings_enabled)

    def toggle_connection(self):
        if self.trigger_worker is not None or self.stab_worker is not None:
            self.stop_workers()
        else:
            self.start_trigger_worker()

    def toggle_lock(self):
        if self.stab_enabled:
            self.send_stab({"cmd": "stop_stab"})
        else:
            self.start_stab()

    @pyqtSlot(bool)
    def on_wave_connected(self, connected):
        if not self.disconnect_pending:
            self.wave_connected = connected
            self.update_connection_button()

    def start_stab(self):
        pi = self.read_pi_inputs()
        if pi is not None:
            self.send_stab({
                "cmd": "start_stab", "pi": pi, "pulse_measurement": PULSE_MEASUREMENT,
            })

    def read_pi_inputs(self):
        target = self.area_input.value()
        try:
            kp = float(self.kp_input.text().replace(",", "."))
            ki = float(self.ki_input.text().replace(",", "."))
        except ValueError:
            return None

        if target == 0 or not np.isfinite([target, kp, ki]).all():
            return None
        return {"setpoint_area": target, "kp": kp, "ki": ki}

    def load_settings(self):
        request = {
            "cmd": "load_settings",
            "out2_base_v": self.out2_base_input.value(),
            "capture": {
                "channels": self.ch_input.currentText(),
                "mode_ch1": self.mode_ch1_input.currentText(),
                "mode_ch2": self.mode_ch2_input.currentText(),
                "dec": int(self.dec_input.currentText()),
                "trig_src": self.trig_input.currentText(),
                "trig_lvl": self.trig_lvl.value(),
                "trig_dly": self.trig_dly.value(),
            },
        }
        if not self.stab_enabled:
            request["pulse_threshold"] = self.threshold_input.value()
            request.update((key, field.value()) for key, field in zip(EDGE_SCALE_KEYS, self.edge_scale_inputs))
        self.send_stab(request)

    def show_current_settings(self, reply):
        capture = reply["capture"]
        self.ch_input.setCurrentText(capture["channels"])
        self.mode_ch1_input.setCurrentText(capture["mode_ch1"])
        self.mode_ch2_input.setCurrentText(capture["mode_ch2"])
        self.dec_input.setCurrentText(str(capture["dec"]))
        self.trig_input.setCurrentText(capture["trig_src"])
        self.trig_lvl.setValue(capture["trig_lvl"])
        self.trig_dly.setValue(capture["trig_dly"])
        self.out2_base_input.setValue(reply["out2_base_v"])

    def send_stab(self, request):
        worker = self.stab_worker
        if (
            worker is None
            or worker.stopped.is_set()
            or not self.stab_ready
            or self.stab_pending
        ):
            return
        self.stab_pending = True
        self.control_error = ""
        self.update_lock_button()
        worker.requests.put_nowait(request)

    @pyqtSlot(str, object)
    def on_stab_reply(self, cmd, reply):
        if self.stab_worker is None or self.stab_worker.stopped.is_set():
            return

        if reply.get("log_lines"):
            self.append_rp_log("\n".join(reply["log_lines"]) + "\n")

        if cmd == "shutdown_if_unlocked":
            if not reply.get("ok") or not isinstance(reply.get("shutdown"), bool):
                print(f"[RP disconnect] {reply}", file=sys.stderr)
                self.connection_error = "RP shutdown could not be confirmed. See the console."
            return

        if reply.get("starting"):
            if self.disconnect_pending:
                return
            self.stab_status.setText("PI control: checking RP startup…")
            return
        if "startup_error" in reply:
            print(f"[RP startup] {reply['startup_error']}", file=sys.stderr)
            self.append_rp_log(f"[RP startup] {reply['startup_error']}\n")
            self.stab_status.setText("RP startup failed. See the console.")
            return
        if self.disconnect_pending:
            return

        if cmd != "status":
            self.stab_pending = False

        self.stab_ready = (
            bool(reply.get("ok"))
            and reply.get("pi_on_lock") is True
            and reply.get("log_in_memory") is True
            and reply.get("pulse_measurement") == PULSE_MEASUREMENT
            and "out2_base_v" in reply
            and "pulse_threshold" in reply
            and all(key in reply for key in EDGE_SCALE_KEYS)
            and "normalization_factor" in reply
            and "pulse_width_limit" in reply
        )
        if self.stab_ready:
            previous = self.current_profile or {}
            self.current_profile = reply
            self.stab_enabled = reply["stab_enabled"]
            new_connection = previous.get("stream_id") != reply["stream_id"]
            if new_connection or previous.get("profile_revision") != reply["profile_revision"]:
                self.show_current_settings(reply)
            edge_fields = (self.threshold_input, *self.edge_scale_inputs)
            for key, field in zip(("pulse_threshold", *EDGE_SCALE_KEYS), edge_fields):
                if (
                    new_connection
                    or (cmd == "load_settings" and not self.stab_enabled)
                    or field.value() == previous.get(key)
                ):
                    field.setValue(reply[key])

            pi = reply["pi"]
            if new_connection and self.stab_enabled and pi is not None:
                self.area_input.setValue(pi["setpoint_area"])
                self.kp_input.setText(str(pi["kp"]))
                self.ki_input.setText(str(pi["ki"]))

            out = reply.get("out2_v")
            out_text = "—" if out is None else f"{out:+.5f} V"
            state = "enabled" if self.stab_enabled else "disabled"
            if self.stab_enabled and out is None:
                state = "armed"
            lines = [f"PI: {state}", f"OUT2: {out_text}", f"OUT2 base: {reply['out2_base_v']:.5f} V"]
            if reply["normalization_factor"] is None and reply["capture"]["channels"] != "CH2":
                lines.append("Normalization: waiting for a valid second CH1 pulse.")
            pending = reply["pending"]
            if not self.stab_enabled and self.threshold_input.value() != reply["pulse_threshold"]:
                lines.append(f"Threshold on RP: {reply['pulse_threshold']:g} norm./sample. Press Load to apply.")
            rp_scales = tuple(reply[key] for key in EDGE_SCALE_KEYS)
            if not self.stab_enabled and tuple(field.value() for field in self.edge_scale_inputs) != rp_scales:
                lines.append(f"Range scale on RP (left/right): {rp_scales[0]:g} / {rp_scales[1]:g}. Press Load to apply.")
            worker = self.trigger_worker
            if worker is not None and not self.wave_connected and "pc_ip" in reply:
                rp_data_ip = reply["pc_ip"]
                if not rp_data_ip:
                    lines.append("RP was started without a data destination.")
                elif rp_data_ip != worker.pc_ip:
                    lines.append(f"RP data target: {rp_data_ip}. This PC: {worker.pc_ip}.")
            pulse_state = reply.get("pulse_state")
            pulse_errors = {
                "second_front_missing": "Second CH1 front not found in the capture.",
                "second_fall_missing": "Falling edge of the second CH1 pulse not found.",
                "baseline_window_incomplete": "Need 20 background samples on each side of the second CH1 pulse.",
                "baseline_crossing_missing": "A second-pulse edge did not meet the background step criterion.",
                "invalid_signal_scale": "CH1 normalization requires a positive median of the five largest samples.",
                "pulse_width_outlier": f"Pulse width exceeds the limit of {reply['pulse_width_limit']} samples.",
                "incomplete": "Second CH1 pulse is incomplete.",
                "invalid": "Second CH1 pulse measurement is invalid.",
            }
            if pulse_state in pulse_errors:
                lines.append(pulse_errors[pulse_state])
            elif self.stab_enabled and out is None:
                if reply.get("capture_phase") == "waiting_buffer":
                    lines.append("Waiting for the ADC buffer to fill.")
                elif pulse_state == "waiting" and reply.get("capture_phase") == "waiting_trigger":
                    lines.append("Waiting for the trigger.")
                else:
                    lines.append("Waiting for a valid second CH1 pulse.")
            if pending is not None:
                if pending["capture"]["channels"] == "CH2":
                    lines.append("CH2 settings queued. Use Load while unlocked.")
                else:
                    lines.append("Settings queued for the next Lock.")
            if self.control_error:
                lines.append(self.control_error)
            self.stab_status.setText("\n".join(lines))
        elif reply.get("ok"):
            self.on_protocol_error(RP_VERSION_ERROR)
            return
        else:
            error = str(reply.get("error") or "")
            message = f"RP error: {error}" if error.isascii() and error else "PI control: request failed"
            if cmd != "status":
                self.control_error = message
            self.stab_status.setText(message)
            if error and not error.isascii():
                print(f"[PI control] {error}", file=sys.stderr)

        self.update_lock_button()

    @pyqtSlot()
    def on_stab_finished(self):
        self.stab_worker = None
        self.stab_ready = False
        self.stab_pending = False
        self.stab_enabled = False
        if self.disconnect_pending or self.trigger_worker is None:
            self.stab_status.setText(self.connection_error or "PI control: disconnected")
        self.refresh_disconnected()

    @pyqtSlot(str)
    def on_protocol_error(self, message):
        if self.connection_error:
            return
        self.connection_error = message
        print(f"[RP] {message}", file=sys.stderr)
        self.stop_workers(stop_remote=False)
        self.stab_status.setText(message)

    def open_upload_dialog(self):
        dialog = UploadDialog(
            rp_ip=self.ip_input.text().strip(),
            ssh_user="root",
            ssh_pass="root",
            remote_dir=self.remote_dir,
            parent=self,
        )
        dialog.uploaded.connect(self.on_script_uploaded)
        dialog.exec_()

    def on_script_uploaded(self, name):
        self.script_name_input.setText(name)

    def open_save_settings(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("Save Settings")
        layout = QFormLayout(dialog)

        path_input = QLineEdit(self.path)
        browse_button = QPushButton("Browse…")

        def choose_folder():
            folder = QFileDialog.getExistingDirectory(
                dialog, "Choose save folder", path_input.text()
            )
            if folder:
                path_input.setText(folder)

        browse_button.clicked.connect(choose_folder)
        folder_row = QHBoxLayout()
        folder_row.addWidget(path_input)
        folder_row.addWidget(browse_button)
        layout.addRow("Folder", folder_row)

        q_ch1 = QSpinBox()
        q_ch2 = QSpinBox()
        for field, value in ((q_ch1, self.q_ch1), (q_ch2, self.q_ch2)):
            field.setRange(0, 100)
            field.setFixedSize(58, 25)
            field.setValue(value)
            field.setToolTip(
                "Quantization step in ADC counts. "
                "Use 0 or 1 to disable quantization."
            )

        layout.addRow("Q CH1", q_ch1)
        layout.addRow("Q CH2", q_ch2)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)

        def apply_settings():
            folder = path_input.text().strip()
            if not folder:
                QMessageBox.warning(
                    dialog, "Save Settings", "Choose a folder for recordings."
                )
                return
            self.path = os.path.abspath(os.path.expanduser(folder))
            self.q_ch1 = q_ch1.value()
            self.q_ch2 = q_ch2.value()
            dialog.accept()

        buttons.accepted.connect(apply_settings)
        buttons.rejected.connect(dialog.reject)
        layout.addRow(buttons)
        dialog.resize(460, dialog.sizeHint().height())
        dialog.exec_()

    def toggle_saving(self, enabled):
        self.save_settings_button.setEnabled(not enabled)
        if self.trigger_worker is not None:
            settings = (self.path, self.q_ch1, self.q_ch2) if enabled else None
            self.trigger_worker.set_recording(settings)

    @pyqtSlot(str)
    def on_save_error(self, message):
        worker = self.trigger_worker
        if worker is not None and worker.record_settings is None:
            self.save_checkbox.setChecked(False)
        QMessageBox.warning(self, "Save", message)

    def on_ip_changed(self, text):
        self.ip = text

    def report_pc_ip(self, rp_ip):
        try:
            pc_ip = local_ipv4_for_rp(rp_ip)
        except (OSError, UnicodeError) as exc:
            print(f"[Network] Cannot determine the PC IP for RP {rp_ip}: {exc}", file=sys.stderr, flush=True)
            self.stab_status.setText("PC IP detection failed. Check RP IP and the network.")
            return None

        print(f"[Network] PC IP for RP {rp_ip}: {pc_ip}", flush=True)
        return pc_ip

    def start_trigger_worker(self):
        if self.trigger_worker is not None or self.stab_worker is not None:
            return
        rp_ip = self.ip_input.text().strip()
        if not rp_ip:
            QMessageBox.warning(self, "RP IP", "Enter the Red Pitaya address.")
            return

        script_name = self.script_name_input.text().strip()
        if (
            not script_name or "/" in script_name or "\\" in script_name
            or script_name in (".", "..")
        ):
            QMessageBox.warning(self, "Script", "Enter the script filename on Red Pitaya.")
            return

        pc_ip = self.report_pc_ip(rp_ip)
        if pc_ip is None:
            return

        self.current_profile = None
        self.plot_stream = None
        self.control_error = ""
        self.connection_error = ""
        self.rp_log.clear()
        self.clear_pulse_plots()
        self.frame_counter = 0
        self.last_frame_time = None
        self.wave_connected = False
        self.disconnect_pending = False
        self._launch_trigger_worker(f"{self.remote_dir}/{script_name}", rp_ip, pc_ip)

    def _launch_trigger_worker(self, remote_script, rp_ip, pc_ip):
        worker = TriggerWorker(
            rp_ip=rp_ip,
            pc_ip=pc_ip,
            dec=int(self.dec_input.currentText()),
            trig_src=self.trig_input.currentText(),
            trig_lvl=self.trig_lvl.value(),
            trig_dly=self.trig_dly.value(),
            mode_ch1=self.mode_ch1_input.currentText(),
            mode_ch2=self.mode_ch2_input.currentText(),
            ch=self.ch_input.currentText(),
            remote_script=remote_script,
            out2_base_v=self.out2_base_input.value(),
            pulse_threshold=self.threshold_input.value(),
            edge_scales=tuple(field.value() for field in self.edge_scale_inputs),
        )
        worker.signals.finished.connect(self._on_worker_finished)
        worker.signals.listening.connect(self.start_stab_worker)
        worker.signals.connected.connect(self.on_wave_connected)
        worker.signals.protocol_error.connect(self.on_protocol_error)
        worker.signals.data.connect(self.update_plot_trigger)
        worker.signals.save_error.connect(self.on_save_error)

        self.trigger_worker = worker
        self.toggle_saving(self.save_checkbox.isChecked())

        self.update_connection_button()
        self.threadpool.start(worker)

    @pyqtSlot()
    def start_stab_worker(self):
        worker = self.trigger_worker
        if worker is None or self.stab_worker is not None or self.disconnect_pending:
            return

        self.stab_worker = StabWorker(
            worker.rp_ip, worker.ssh_user, worker.ssh_pass,
            worker.remote_launch_command(), worker.pulse_threshold, worker.edge_scales,
        )
        self.stab_worker.signals.reply.connect(self.on_stab_reply)
        self.stab_worker.signals.finished.connect(self.on_stab_finished)

        self.update_connection_button()
        self.threadpool.start(self.stab_worker)

    @pyqtSlot(str)
    def append_rp_log(self, text):
        scrollbar = self.rp_log.verticalScrollBar()
        follow = scrollbar.value() == scrollbar.maximum()
        cursor = self.rp_log.textCursor()
        cursor.movePosition(QTextCursor.End)
        cursor.insertText(text)
        if follow:
            scrollbar.setValue(scrollbar.maximum())

    def stop_workers(self, stop_remote=True):
        if self.disconnect_pending:
            return
        if self.trigger_worker is None and self.stab_worker is None:
            return

        self.disconnect_pending = True
        self.wave_connected = False
        self.stab_ready = False
        self.stab_status.setText(
            "PI control: disconnecting…" if self.stab_worker is not None and stop_remote
            else "PI control: disconnected"
        )
        self.update_connection_button()
        self.save_checkbox.setChecked(False)

        if self.trigger_worker is not None:
            self.trigger_worker.stop()
        if self.stab_worker is not None:
            if stop_remote:
                self.stab_worker.requests.put_nowait({"cmd": "shutdown_if_unlocked"})
            else:
                self.stab_worker.stopped.set()

    def closeEvent(self, event):
        self.stop_workers()
        super().closeEvent(event)

    @pyqtSlot()
    def _on_worker_finished(self):
        self.trigger_worker = None
        self.save_checkbox.setChecked(False)
        self.wave_connected = False
        if self.stab_worker is not None and not self.disconnect_pending:
            self.disconnect_pending = True
            self.stab_worker.stopped.set()
        self.refresh_disconnected()

    def refresh_disconnected(self):
        if self.trigger_worker is None and self.stab_worker is None:
            self.disconnect_pending = False
            self.wave_connected = False
        self.update_connection_button()

    @pyqtSlot()
    def clear_pulse_plots(self):
        self.pulse_history.clear()
        self.area_curve.setData([], [])
        self.width_curve.setData([], [])
        self.plot_widget_area.enableAutoRange()

    def update_pulse_plots(self, frame, area, width):
        self.pulse_history.append((frame, np.nan if area is None else area, np.nan if width is None else width))
        frames, areas, widths = np.asarray(self.pulse_history, dtype=float).T

        # История и уставка остаются в вольтах. Масштаб в мВ нужен только графику.
        levels_mv = areas * 1000.0
        self.area_curve.setData(frames, levels_mv, connect="finite")
        self.width_curve.setData(frames, widths, connect="finite")

        valid = levels_mv[np.isfinite(levels_mv)]
        if valid.size:
            low, high = float(valid.min()), float(valid.max())
            margin = max(0.01, 0.1 * (high - low))
            self.plot_widget_area.setYRange(low - margin, high + margin, padding=0)

    @pyqtSlot(object, object, object, object, object)
    def update_plot_trigger(self, data, area, width, pulse_bounds, stream):
        if not self.wave_connected or self.disconnect_pending:
            return

        stream_id, revision, channels, _, _ = stream
        profile = self.current_profile
        if profile is not None and stream_id == profile["stream_id"] and revision < profile["capture_revision"]:
            return
        if stream != self.plot_stream:
            self.plot1.setData([])
            self.plot1_tail.setData([])
            self.pulse_curve.setData([])
            self.plot2.setData([])
            self.last_frame_time = None
            self.plot_stream = stream

        level_text = "—" if area is None else f"{area:.6f} V"
        self.pulse_area_label.setText(f"Pulse level: {level_text}")

        now = time.perf_counter()
        if self.last_frame_time is not None:
            dt = (now - self.last_frame_time) * 1000
            print(f"Frame {self.frame_counter}: {dt:.3f} ms")

        self.last_frame_time = now
        self.update_pulse_plots(self.frame_counter, area, width)
        self.frame_counter += 1

        if channels == "CH1+CH2":
            ch1, ch2 = data
            self.plot2.setData(ch2)
        elif channels == "CH1":
            ch1 = data
        else:
            self.plot2.setData(data)
            return

        if pulse_bounds is None:
            self.plot1.setData(ch1)
            self.pulse_curve.setData([])
            self.plot1_tail.setData([])
        else:
            start, stop = pulse_bounds
            # Соседние участки сходятся в граничных отсчётах, чтобы линия не прерывалась.
            self.plot1.setData(ch1[:start + 1])
            self.pulse_curve.setData(
                np.arange(start, stop), ch1[start:stop], symbol="o" if stop - start == 1 else None,
            )
            self.plot1_tail.setData(np.arange(stop - 1, ch1.size), ch1[stop - 1:])


if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = MainWindow()
    window.show()
    exit_code = app.exec_()
    window.stop_workers()
    window.threadpool.waitForDone()
    sys.exit(exit_code)
