#!/usr/bin/env python3

from ipaddress import IPv4Address
import json
import math
import os
from pathlib import Path
import queue
import select
import shlex
import socket
import struct
import sys
import tempfile
import time
import uuid

import paramiko
from PyQt5.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtWidgets import (
    QAbstractSpinBox, QApplication, QComboBox, QDialog, QDoubleSpinBox, QFileDialog,
    QFormLayout, QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton,
    QSizePolicy, QSpinBox, QVBoxLayout, QWidget,
)


DEFAULT_RP_IP = "192.168.54.228"
SCRIPT_NAME = "powerlock.py"
REMOTE_SCRIPT = f"/root/{SCRIPT_NAME}"
SETTINGS_NAME = "rp_acq_settings.json"
DATA_PORT = 5000
CONTROL_PORT = 5001
TELEMETRY_FORMAT = "pulse_level_tcp_v4"
TELEMETRY_PACKET = struct.Struct("!4sQd")
TELEMETRY_MAGIC = b"PSL4"
DECIMATIONS = (1, 2, 4, 8, 16, 32, 64, 128, 256, 512, 1024)
TRIGGER_SOURCES = ("CHA_PE", "CHA_NE", "CHB_PE", "CHB_NE")
GAIN_MODES = ("LV", "HV")
N = 16384
DEFAULT_BORDERS = (0, N - 1)
DEFAULT_RESERVE = 0
NORMALIZATION_PEAK_SAMPLES = 5
MIN_PULSE_THRESHOLD = 0.000005
MAX_PULSE_THRESHOLD = 500.0
WAITING_FOR_PULSE = "Waiting for a valid second CH1 pulse…"
DEFAULT_ACQ = {
    "dec": 256, "trig_src": "CHB_PE", "trig_lvl": 1.0, "trig_dly": -6800,
    "mode_ch1": "LV", "mode_ch2": "HV", "pulse_threshold": 0.05, "pulse_borders": DEFAULT_BORDERS,
    "pulse_reserve": DEFAULT_RESERVE,
}


def settings_path():
    app = sys.executable if getattr(sys, "frozen", False) else __file__
    return Path(app).resolve().parent / SETTINGS_NAME


def normalize_settings(data):
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object.")
    settings = {key: data.get(key, default) for key, default in DEFAULT_ACQ.items()}
    if "edge_k" in data and "pulse_borders" not in data:
        # Старый Threshold задавал градиент в В/отсчёт.
        settings["pulse_threshold"] = DEFAULT_ACQ["pulse_threshold"]
    for key, valid in (
        ("dec", DECIMATIONS), ("trig_src", TRIGGER_SOURCES),
        ("mode_ch1", GAIN_MODES), ("mode_ch2", GAIN_MODES),
    ):
        if settings[key] not in valid:
            raise ValueError(f"Invalid value for {key}.")
    if type(settings["trig_dly"]) is not int or not -8192 <= settings["trig_dly"] <= 100000:
        raise ValueError("Invalid trigger delay.")
    if type(settings["dec"]) is not int:
        raise ValueError("Decimation must be an integer.")
    for key, low, high in (
        ("trig_lvl", -20.0, 20.0),
        ("pulse_threshold", MIN_PULSE_THRESHOLD, MAX_PULSE_THRESHOLD),
    ):
        value = float(settings[key])
        if not low <= value <= high:
            raise ValueError(f"Invalid value for {key}.")
        settings[key] = value
    borders = settings["pulse_borders"]
    if not isinstance(borders, (tuple, list)) or len(borders) != 2 or any(type(index) is not int for index in borders):
        raise ValueError("Borders must contain two integer sample indices.")
    first, last = borders
    if not 0 <= first <= last < N or last - first + 1 < NORMALIZATION_PEAK_SAMPLES:
        raise ValueError(f"Borders must select at least {NORMALIZATION_PEAK_SAMPLES} samples from 0 to {N - 1}.")
    settings["pulse_borders"] = (first, last)
    reserve = settings["pulse_reserve"]
    if type(reserve) is not int or not 0 <= reserve < N:
        raise ValueError(f"Reserve must be an integer from 0 to {N - 1} samples.")
    return settings


def read_settings():
    local_path = settings_path()
    bundled_dir = getattr(sys, "_MEIPASS", None)
    if bundled_dir and not local_path.exists():
        local_path = Path(bundled_dir) / SETTINGS_NAME
    try:
        return normalize_settings(json.loads(local_path.read_text(encoding="utf-8-sig")))
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TypeError, OverflowError) as exc:
        print(f"[Settings] {local_path}: {exc}", file=sys.stderr, flush=True)
    return DEFAULT_ACQ.copy()


def save_settings(settings):
    path = settings_path()
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False,
        ) as handle:
            tmp = Path(handle.name)
            json.dump(settings, handle, indent=2, allow_nan=False)
            handle.write("\n")
        os.replace(tmp, path)
    finally:
        if tmp is not None and tmp.exists():
            tmp.unlink()


def local_ipv4_for_rp(rp_ip):
    destination = (rp_ip, 22)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            # Выбираем интерфейс по маршруту к RP, не отправляя UDP-данные.
            probe.connect(destination)
            pc_ip = probe.getsockname()[0]
            if pc_ip != "0.0.0.0":
                return pc_ip
    except OSError:
        pass
    # Для версий Winsock, которые не возвращают адрес UDP-сокета сразу.
    with socket.create_connection(destination, timeout=1.0) as probe:
        return probe.getsockname()[0]


def report_pc_ip(rp_ip):
    try:
        pc_ip = local_ipv4_for_rp(rp_ip)
    except OSError as exc:
        print(f"[Network] Cannot determine PC IP for {rp_ip}: {exc}", file=sys.stderr, flush=True)
        return None
    print(f"[Network] PC IP for {rp_ip}: {pc_ip}", flush=True)
    return pc_ip


def connect_ssh(rp_ip):
    ssh = paramiko.SSHClient()
    ssh.load_system_host_keys()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        ssh.connect(rp_ip, username="root", password="root",
                    timeout=3, banner_timeout=3, auth_timeout=3)
    except Exception:
        ssh.close()
        raise
    return ssh


def run_remote(ssh, command, timeout):
    _, stdout, stderr = ssh.exec_command(command, timeout=timeout)
    channel = stdout.channel
    deadline = time.monotonic() + timeout
    try:
        while not channel.exit_status_ready():
            if time.monotonic() >= deadline:
                raise TimeoutError("Timed out waiting for the RP command.")
            time.sleep(0.05)
        if channel.recv_exit_status() != 0:
            message = stderr.read(4096).decode("utf-8", errors="replace").strip()
            raise RuntimeError(message or "RP did not confirm the command.")
    finally:
        channel.close()


def control_request(ssh, request):
    transport = ssh.get_transport()
    with transport.open_channel(
        "direct-tcpip", ("127.0.0.1", CONTROL_PORT), ("127.0.0.1", 0), timeout=3,
    ) as channel:
        channel.settimeout(3)
        channel.sendall((json.dumps(request, allow_nan=False) + "\n").encode("utf-8"))
        with channel.makefile("rb") as stream:
            reply = json.loads(stream.readline(8192))
    if not isinstance(reply, dict):
        raise ValueError("Invalid RP response.")
    if reply.get("ok") and reply.get("telemetry") != TELEMETRY_FORMAT:
        raise RuntimeError(f"An older RP script is running. Stop it and upload {SCRIPT_NAME}.")
    return reply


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


def launch_command(pc_ip, settings, base):
    args = ["/usr/bin/python3", "-c", REMOTE_LAUNCHER, REMOTE_SCRIPT,
            "--pc-ip", pc_ip, "--out2-base-v", str(base)]
    for key, value in settings.items():
        if key == "pulse_borders":
            args.extend(("--borders", str(value[0]), str(value[1])))
        else:
            args.extend(("--" + key.replace("_", "-"), str(value)))
    return shlex.join(args)


NETWORK_ERRORS = (OSError, EOFError, ValueError, RuntimeError, paramiko.SSHException)


class ConnectionWorker(QThread):
    reply = pyqtSignal(str, object)
    pulse = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, rp_ip, settings, base):
        super().__init__()
        self.rp_ip = rp_ip
        self.settings = settings
        self.base = base
        self.commands = queue.Queue()

    def send(self, command, **fields):
        self.commands.put({"cmd": command, **fields})

    def run(self):
        try:
            self._run_connection()
        except NETWORK_ERRORS as exc:
            self.failed.emit(str(exc))

    def _run_connection(self):
        rp_ip = socket.gethostbyname(self.rp_ip)
        pc_ip = report_pc_ip(rp_ip)
        if pc_ip is None:
            raise OSError("Could not determine the PC IP address.")

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            # На Windows SO_REUSEADDR разрешает другим процессам занять тот же порт.
            if sys.platform != "win32":
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind((pc_ip, DATA_PORT))
            listener.listen(3)
            listener.setblocking(False)

            ssh = connect_ssh(rp_ip)
            try:
                run_remote(ssh, launch_command(pc_ip, self.settings, self.base), timeout=20)
                status = control_request(ssh, {"cmd": "status"})
                if not status.get("ok"):
                    raise RuntimeError(status.get("error", "Could not read RP status."))
                status = control_request(ssh, {"cmd": "set_stream", "pc_ip": pc_ip})
                if not status.get("ok"):
                    raise RuntimeError(status.get("error", "Could not start telemetry."))
                self.reply.emit("connect", status)
                self._monitor(ssh, listener, rp_ip, status["stream_id"])
            finally:
                ssh.close()

    def _monitor(self, ssh, listener, rp_ip, stream_id):
        incoming = None
        pending = bytearray()
        next_status = time.monotonic() + 0.5
        try:
            while True:
                try:
                    request = self.commands.get_nowait()
                except queue.Empty:
                    request = {"cmd": "status"} if time.monotonic() >= next_status else None
                if request is not None:
                    cmd = request["cmd"]
                    answer = control_request(ssh, request)
                    if answer.get("ok") and answer["stream_id"] != stream_id:
                        raise RuntimeError("RP restarted. Reconnect to monitor the new process.")
                    if cmd == "shutdown_if_unlocked" and answer.get("shutdown"):
                        command = shlex.join([
                            "/usr/bin/python3", "-c", REMOTE_WAIT_FOR_EXIT, str(answer["pid"]),
                        ])
                        run_remote(ssh, command, timeout=7)
                    self.reply.emit(cmd, answer)
                    if cmd == "shutdown_if_unlocked":
                        return
                    next_status = time.monotonic() + 0.5

                readers = [listener] if incoming is None else [incoming, listener]
                ready, _, _ = select.select(readers, [], [], 0.05)
                if incoming is not None and incoming in ready:
                    try:
                        chunk = incoming.recv(4096)
                    except OSError:
                        chunk = b""
                    if chunk:
                        pending.extend(chunk)
                        level = None
                        received = False
                        consumed = len(pending) // TELEMETRY_PACKET.size * TELEMETRY_PACKET.size
                        for offset in range(0, consumed, TELEMETRY_PACKET.size):
                            magic, stream, value = TELEMETRY_PACKET.unpack_from(pending, offset)
                            if magic != TELEMETRY_MAGIC:
                                incoming.close()
                                incoming = None
                                pending.clear()
                                self.pulse.emit(None)
                                break
                            if stream == stream_id:
                                level = value if math.isfinite(value) else None
                                received = True
                        else:
                            del pending[:consumed]
                            if received:
                                self.pulse.emit(level)
                    else:
                        incoming.close()
                        incoming = None
                        pending.clear()
                        self.pulse.emit(None)

                if listener in ready:
                    connection, peer = listener.accept()
                    if peer[0] != rp_ip:
                        connection.close()
                    else:
                        if incoming is not None:
                            incoming.close()
                        connection.setblocking(False)
                        incoming = connection
                        pending.clear()
        finally:
            if incoming is not None:
                incoming.close()


class UploadWorker(QThread):
    result = pyqtSignal(bool, str)

    def __init__(self, rp_ip, source):
        super().__init__()
        self.rp_ip = rp_ip
        self.source = source

    def run(self):
        try:
            if not Path(self.source).stat().st_size:
                raise ValueError("The local script is empty.")
            ssh = connect_ssh(self.rp_ip)
            temp_path = f"{REMOTE_SCRIPT}.{uuid.uuid4().hex}.tmp"
            try:
                with ssh.open_sftp() as sftp:
                    sftp.get_channel().settimeout(10)
                    try:
                        sftp.put(self.source, temp_path)
                        run_remote(ssh, shlex.join(["mv", "-f", temp_path, REMOTE_SCRIPT]), timeout=5)
                    except Exception:
                        try:
                            sftp.remove(temp_path)
                        except OSError:
                            pass
                        raise
            finally:
                ssh.close()
        except NETWORK_ERRORS as exc:
            self.result.emit(False, str(exc))
        else:
            self.result.emit(True, f"Uploaded {REMOTE_SCRIPT}.")


def voltage_input(low, high, decimals, step=0.001):
    widget = QDoubleSpinBox()
    widget.setDecimals(decimals)
    widget.setRange(low, high)
    widget.setSingleStep(step)
    widget.setKeyboardTracking(False)
    return widget


def readout():
    label = QLabel("—")
    label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    return label


class AcquisitionDialog(QDialog):
    load_clicked = pyqtSignal(object)

    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("RP ACQ SET")

        self.dec = QComboBox()
        self.dec.addItems([str(value) for value in DECIMATIONS])
        self.trig_src = QComboBox()
        self.trig_src.addItems(TRIGGER_SOURCES)
        self.mode_ch1 = QComboBox()
        self.mode_ch2 = QComboBox()
        self.mode_ch1.addItems(GAIN_MODES)
        self.mode_ch2.addItems(GAIN_MODES)
        self.trig_lvl = voltage_input(-20, 20, 4, step=0.1)
        self.trig_dly = QSpinBox()
        self.trig_dly.setRange(-8192, 100000)
        self.border_inputs = (QSpinBox(), QSpinBox())
        borders_row = QWidget()
        borders_layout = QHBoxLayout(borders_row)
        borders_layout.setContentsMargins(0, 0, 0, 0)
        borders_layout.setSpacing(4)
        for field, initial, side in zip(self.border_inputs, DEFAULT_BORDERS, ("First", "Last")):
            field.setRange(0, N - 1)
            field.setValue(initial)
            field.setFixedWidth(max(62, field.sizeHint().width()))
            field.setToolTip(f"{side} CH1 sample to analyze, inclusive.")
            borders_layout.addWidget(field)
        borders_layout.addStretch()
        self.pulse_threshold = voltage_input(MIN_PULSE_THRESHOLD, MAX_PULSE_THRESHOLD, 6, step=0.005)
        self.pulse_threshold.setToolTip("CH1 level after division by the median of the five largest samples within Borders.")
        self.pulse_threshold.setFixedWidth(max(90, self.pulse_threshold.sizeHint().width()))
        self.pulse_reserve = QSpinBox()
        self.pulse_reserve.setRange(0, N - 1)
        self.pulse_reserve.setValue(DEFAULT_RESERVE)
        self.pulse_reserve.setFixedWidth(max(62, self.pulse_reserve.sizeHint().width()))
        self.pulse_reserve.setToolTip("Extra samples on each side of the pulse window, within Borders.")

        fields = QFormLayout()
        fields.addRow("Decimation", self.dec)
        fields.addRow("Trigger source", self.trig_src)
        fields.addRow("Mode CH1", self.mode_ch1)
        fields.addRow("Mode CH2", self.mode_ch2)
        fields.addRow("Trigger level (V)", self.trig_lvl)
        fields.addRow("Trigger delay (samples)", self.trig_dly)
        fields.addRow("Borders", borders_row)
        fields.addRow("Threshold (normalized)", self.pulse_threshold)
        fields.addRow("Reserve (samples)", self.pulse_reserve)
        self.load_button = QPushButton("Load")
        self.load_button.clicked.connect(self._load)
        close_button = QPushButton("Close")
        close_button.clicked.connect(self.hide)
        buttons = QHBoxLayout()
        buttons.addStretch()
        buttons.addWidget(self.load_button)
        buttons.addWidget(close_button)

        self.message = QLabel()
        self.message.setWordWrap(True)
        self.message.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.message.setMinimumHeight(36)
        layout = QVBoxLayout(self)
        layout.addLayout(fields)
        layout.addWidget(self.message)
        layout.addLayout(buttons)
        self.resize(340, 300)

    def fill(self, settings):
        self.dec.setCurrentText(str(settings["dec"]))
        self.trig_src.setCurrentText(settings["trig_src"])
        self.mode_ch1.setCurrentText(settings["mode_ch1"])
        self.mode_ch2.setCurrentText(settings["mode_ch2"])
        self.trig_lvl.setValue(settings["trig_lvl"])
        self.trig_dly.setValue(settings["trig_dly"])
        self.pulse_threshold.setValue(settings["pulse_threshold"])
        self.pulse_reserve.setValue(settings["pulse_reserve"])
        for field, index in zip(self.border_inputs, settings["pulse_borders"]):
            field.setValue(index)

    def _load(self):
        self.load_clicked.emit({
            "dec": int(self.dec.currentText()), "trig_src": self.trig_src.currentText(),
            "mode_ch1": self.mode_ch1.currentText(), "mode_ch2": self.mode_ch2.currentText(),
            "trig_lvl": self.trig_lvl.value(), "trig_dly": self.trig_dly.value(),
            "pulse_threshold": self.pulse_threshold.value(),
            "pulse_borders": tuple(field.value() for field in self.border_inputs),
            "pulse_reserve": self.pulse_reserve.value(),
        })


class MainWindow(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Red Pitaya Power Stabilizer")
        self.saved_acq = read_settings()
        self.remote_acq = None
        self.remote_base = 0.5
        self.worker = None
        self.upload_worker = None
        self.ready = False
        self.normalized = False
        self.locked = False
        self.lock_pending = False
        self.disconnecting = False
        self.closing = False
        self.base_sent = None
        self.base_dirty = False
        self.load_pending = None
        self.disconnect_message = None

        self.ip_input = QLineEdit(DEFAULT_RP_IP)
        self.ip_input.setFixedWidth(self.ip_input.fontMetrics().horizontalAdvance("255.255.255.255") + 12)
        self.setpoint = voltage_input(-1e9, 1e9, 6)
        self.setpoint.setToolTip("Second-pulse level setpoint. The first valid pulse is scaled to 0.140 V.")
        self.kp_input = QLineEdit("0")
        self.ki_input = QLineEdit("0")
        self.out2 = readout()
        self.pulse_level = readout()
        self.base_input = voltage_input(0.0, 1.0, 5)
        self.base_input.setValue(0.5)
        self.base_input.setToolTip("OUT2 working point (V). Applied when the value changes.")
        self.base_input.setAccessibleName("OUT2 working point in volts")
        self.base_input.valueChanged.connect(self._base_changed)

        field_width = self.setpoint.fontMetrics().horizontalAdvance("0.000000") + 12
        self.base_input.setButtonSymbols(QAbstractSpinBox.NoButtons)
        self.setpoint.setButtonSymbols(QAbstractSpinBox.NoButtons)
        for field in (self.base_input, self.setpoint, self.ki_input, self.kp_input):
            field.setFixedWidth(field_width)

        self.connection_button = QPushButton("Connect")
        # Резервируем место для всех состояний кнопки, чтобы окно не меняло ширину.
        self.connection_button.setFixedHeight(self.ip_input.sizeHint().height())
        self.connection_button.setFixedWidth(
            self.connection_button.fontMetrics().horizontalAdvance("Disconnecting…") + 24
        )
        self.connection_button.clicked.connect(self._connect_or_disconnect)
        self.lock_button = QPushButton("Lock")
        self.lock_button.clicked.connect(self._toggle_lock)
        self.status = readout()
        self.status.setText("Disconnected")

        self.acq_button = QPushButton("options")
        self.acq_button.clicked.connect(self._open_acq)
        self.upload_button = QPushButton("load")
        self.upload_button.setMaximumWidth(
            self.upload_button.fontMetrics().horizontalAdvance(self.upload_button.text()) + 26
        )
        self.upload_button.setToolTip(f"Upload {SCRIPT_NAME} to Red Pitaya")
        self.upload_button.setAccessibleName(f"Upload {SCRIPT_NAME}")
        self.upload_button.clicked.connect(self._upload)

        separator = QFrame()
        separator.setFrameShape(QFrame.HLine)
        separator.setFrameShadow(QFrame.Sunken)

        ip_label = QLabel("RP IP")
        ip_label.setBuddy(self.ip_input)
        upload_cell = QHBoxLayout()
        upload_cell.addStretch()
        upload_cell.addWidget(self.upload_button)
        header = QGridLayout()
        header.addWidget(self.acq_button, 0, 0, 1, 2, Qt.AlignLeft)
        header.addLayout(upload_cell, 0, 2)
        header.setRowMinimumHeight(1, 3)
        header.addWidget(separator, 2, 0, 1, 4)
        header.addWidget(ip_label, 3, 0)
        header.addWidget(self.ip_input, 3, 1)
        header.addWidget(self.connection_button, 3, 2)
        header.setColumnStretch(3, 1)

        panel = QGridLayout()
        panel.setSpacing(6)
        fields = (
            ("Base", self.base_input),
            ("Set Point", self.setpoint),
            ("ki", self.ki_input),
            ("kp", self.kp_input),
        )
        for row, (title, field) in enumerate(fields):
            label = QLabel(title)
            label.setBuddy(field)
            panel.addWidget(label, row, 0)
            panel.addWidget(field, row, 1)
        lock_row = len(fields)
        panel.addWidget(self.lock_button, lock_row, 0, 1, 2)
        panel.setColumnMinimumWidth(2, 6)
        readout_width = self.pulse_level.fontMetrics().horizontalAdvance("-40.000000 V") + 2
        self.out2.setMinimumWidth(readout_width)
        self.pulse_level.setMinimumWidth(readout_width)
        panel.addWidget(QLabel("Pulse lvl"), 1, 3)
        panel.addWidget(self.pulse_level, 1, 4)
        panel.addWidget(QLabel("OUT2"), lock_row, 3)
        panel.addWidget(self.out2, lock_row, 4)
        panel.setColumnStretch(5, 1)

        layout = QVBoxLayout(self)
        layout.addLayout(header)
        layout.addLayout(panel)
        layout.addWidget(self.status)
        layout.addStretch()

        self.acq_dialog = AcquisitionDialog(self)
        self.acq_dialog.load_clicked.connect(self._load_acq)
        self.base_timer = QTimer(self)
        self.base_timer.setSingleShot(True)
        self.base_timer.setInterval(150)
        self.base_timer.timeout.connect(self._send_base)
        self.pulse_timer = QTimer(self)
        self.pulse_timer.setSingleShot(True)
        self.pulse_timer.setInterval(3000)
        self.pulse_timer.timeout.connect(lambda: self.pulse_level.setText("—"))

        self._update_buttons()
        self.resize(self.minimumSizeHint())

    def _message(self, text):
        self.status.setText(text)
        self.status.setToolTip(text)

    def _update_buttons(self):
        starting = self.worker is not None and not self.ready
        busy = self.disconnecting or self.closing
        if self.disconnecting:
            self.connection_button.setText("Disconnecting…")
        elif starting:
            self.connection_button.setText("Connecting…")
        else:
            self.connection_button.setText("Disconnect" if self.ready else "Connect")
        self.connection_button.setEnabled(not starting and not busy and self.upload_worker is None)
        self.ip_input.setEnabled(self.worker is None and self.upload_worker is None and not busy)
        self.upload_button.setEnabled(self.upload_worker is None and not busy)
        self.lock_button.setText("Unlock" if self.locked else "Lock")
        self.lock_button.setEnabled(
            self.ready and (self.locked or self.normalized) and not self.lock_pending and not busy
        )
        self.base_input.setEnabled(not starting and not busy)
        self.acq_dialog.load_button.setEnabled(not starting and not busy and self.load_pending is None)

    def _connect_or_disconnect(self):
        if self.worker is not None:
            self._disconnect()
            return

        host = self.ip_input.text().strip()
        try:
            host = str(IPv4Address(host))
        except ValueError:
            QMessageBox.warning(self, "Connect", "Enter the IPv4 address of Red Pitaya.")
            return
        self.worker = ConnectionWorker(host, self.saved_acq, self.base_input.value())
        self.worker.reply.connect(self._reply)
        self.worker.pulse.connect(self._show_pulse)
        self.worker.failed.connect(self._connection_failed)
        self.worker.finished.connect(self._connection_finished)
        self.disconnect_message = None
        self._message("Connecting to Red Pitaya…")
        self._update_buttons()
        self.worker.start()

    def _disconnect(self):
        if self.worker is None or self.disconnecting:
            return
        self.base_timer.stop()
        # Отправляем последнее значение, если закрытие совпало с редактированием.
        if self.ready and self.base_dirty:
            expected = self.remote_base if self.base_sent is None else self.base_sent
            if self.base_input.value() != expected:
                self.worker.send("set_out2_base", out2_base_v=self.base_input.value())
        self.disconnecting = True
        self.worker.send("shutdown_if_unlocked")
        self._message("Disconnecting…")
        self._update_buttons()

    def _show_pulse(self, value):
        if not self.ready or self.disconnecting:
            return
        self.pulse_level.setText("—" if value is None else f"{value:.6f} V")
        self.pulse_timer.start()

    def _sync_status(self, reply):
        self.locked = reply["stab_enabled"]
        self.normalized = reply["normalization_factor"] is not None
        output = reply["out2_v"]
        self.out2.setText("—" if output is None else f"{output:.5f} V")
        self.remote_base = reply["out2_base_v"]
        profile = reply["pending"] or reply
        self.remote_acq = {
            **profile["capture"], "pulse_threshold": profile["pulse_threshold"],
            "pulse_borders": profile["pulse_borders"],
            "pulse_reserve": profile["pulse_reserve"],
        }

    def _reply(self, cmd, reply):
        was_normalized = self.normalized
        success = reply.get("ok", False)
        if success:
            previous_base = self.remote_base
            self._sync_status(reply)
            if self.remote_base != previous_base and not self.base_dirty and self.base_sent is None:
                self._fill_base()
        else:
            self._message(reply.get("error", "Command rejected."))

        if cmd == "connect":
            self.ready = True
            self._fill_base()
            pi = reply["pi"]
            if self.locked and pi is not None:
                self.setpoint.setValue(pi["setpoint_area"])
                self.kp_input.setText(str(pi["kp"]))
                self.ki_input.setText(str(pi["ki"]))
            if self.acq_dialog.isVisible():
                self.acq_dialog.fill(self.remote_acq)
            if self.locked:
                self._message("Locked")
            else:
                self._message("Connected" if self.normalized else WAITING_FOR_PULSE)
        elif cmd == "status" and success and self.ready and not self.locked and self.normalized != was_normalized:
            self._message("Connected" if self.normalized else WAITING_FOR_PULSE)
        elif cmd == "load_settings":
            settings = self.load_pending
            self.load_pending = None
            if success:
                self._save_acq(settings, "Saved. Applies on next Lock." if reply["pending"] else "Loaded and saved.",
                               applied=True)
            else:
                self.acq_dialog.message.setText(reply.get("error", "RP rejected these settings."))
        elif cmd in ("start_stab", "stop_stab"):
            self.lock_pending = False
            if success:
                self._message("Locked" if self.locked else "Unlocked")
        elif cmd == "set_out2_base":
            self.base_sent = None
            if not self.disconnecting:
                if self.base_dirty:
                    self.base_timer.start()
                else:
                    self._fill_base()
        elif cmd == "shutdown_if_unlocked":
            if success:
                self.disconnect_message = (
                    "Disconnected. PI remains active on RP." if self.locked
                    else "Disconnected. RP script stopped."
                )
            else:
                self.disconnect_message = "Disconnected. Could not confirm RP state."
        self._update_buttons()

    def _connection_failed(self, message):
        print(f"[RP] {message}", file=sys.stderr, flush=True)
        self.disconnect_message = message
        if not self.closing:
            QMessageBox.warning(self, "Red Pitaya", message)

    def _connection_finished(self):
        self.worker.deleteLater()
        self.worker = None
        self.ready = self.locked = self.normalized = self.disconnecting = self.lock_pending = False
        self.base_dirty = False
        self.base_sent = self.load_pending = self.remote_acq = None
        self.base_timer.stop()
        self.pulse_timer.stop()
        self.out2.setText("—")
        self.pulse_level.setText("—")
        self._message(self.disconnect_message or "Disconnected")
        self._update_buttons()
        if self.closing and self.upload_worker is None:
            self.close()

    def _fill_base(self):
        old = self.base_input.blockSignals(True)
        self.base_input.setValue(self.remote_base)
        self.base_input.blockSignals(old)

    def _base_changed(self):
        if self.ready and not self.disconnecting:
            self.base_dirty = True
            self.base_timer.start()

    def _send_base(self):
        if not self.ready or self.disconnecting or self.base_sent is not None or not self.base_dirty:
            return
        value = self.base_input.value()
        self.base_dirty = False
        if value != self.remote_base:
            self.base_sent = value
            self.worker.send("set_out2_base", out2_base_v=value)

    def _toggle_lock(self):
        if not self.ready or self.lock_pending:
            return
        if self.locked:
            self.worker.send("stop_stab")
        else:
            target = self.setpoint.value()
            try:
                kp = float(self.kp_input.text().replace(",", "."))
                ki = float(self.ki_input.text().replace(",", "."))
                if not all(map(math.isfinite, (kp, ki))) or target == 0:
                    raise ValueError
            except ValueError:
                QMessageBox.warning(self, "Lock", "Enter a nonzero set point and finite Kp and Ki.")
                return
            self._send_base()
            self.worker.send("start_stab", pi={"setpoint_area": target, "kp": kp, "ki": ki})
        self.lock_pending = True
        self._update_buttons()

    def _open_acq(self):
        if not self.acq_dialog.isVisible():
            self.acq_dialog.fill(self.load_pending or self.remote_acq or self.saved_acq)
            self.acq_dialog.message.setText("Sending to Red Pitaya…" if self.load_pending else "")
        self.acq_dialog.show()
        self.acq_dialog.raise_()
        self.acq_dialog.activateWindow()

    def _load_acq(self, settings):
        try:
            settings = normalize_settings(settings)
        except ValueError as exc:
            self.acq_dialog.message.setText(str(exc))
            return
        if self.ready and not self.disconnecting:
            self.load_pending = settings
            capture = settings.copy()
            threshold = capture.pop("pulse_threshold")
            borders = capture.pop("pulse_borders")
            reserve = capture.pop("pulse_reserve")
            self.worker.send("load_settings", capture=capture, pulse_threshold=threshold, pulse_borders=borders,
                             pulse_reserve=reserve)
            self.acq_dialog.message.setText("Sending to Red Pitaya…")
            self._update_buttons()
        elif self.worker is None:
            self._save_acq(settings, "Saved. Applies on next Connect.")

    def _save_acq(self, settings, message, applied=False):
        try:
            save_settings(settings)
        except OSError as exc:
            text = f"RP accepted settings. Local save failed: {exc}" if applied else f"Could not save settings: {exc}"
            self.acq_dialog.message.setText(text)
            print(text, file=sys.stderr, flush=True)
        else:
            self.saved_acq = settings
            self.acq_dialog.message.setText(message)

    def _upload(self):
        rp_ip = self.ip_input.text().strip()
        try:
            rp_ip = str(IPv4Address(rp_ip))
        except ValueError:
            QMessageBox.warning(self, "Upload", "Enter the IPv4 address of Red Pitaya.")
            return
        path, _ = QFileDialog.getOpenFileName(
            self, f"Choose {SCRIPT_NAME}", str(settings_path().parent / SCRIPT_NAME), "Python files (*.py)",
        )
        if path:
            self.upload_worker = UploadWorker(rp_ip, path)
            self.upload_worker.result.connect(self._upload_result)
            self.upload_worker.finished.connect(self._upload_finished)
            self._message(f"Uploading {SCRIPT_NAME}…")
            self._update_buttons()
            self.upload_worker.start()

    def _upload_result(self, ok, text):
        self._message(text)
        if not ok and not self.closing:
            QMessageBox.warning(self, "Upload failed", text)

    def _upload_finished(self):
        self.upload_worker.deleteLater()
        self.upload_worker = None
        self._update_buttons()
        if self.closing and self.worker is None:
            self.close()

    def closeEvent(self, event):
        if self.worker is None and self.upload_worker is None:
            event.accept()
            return
        event.ignore()
        self.closing = True
        self.acq_dialog.hide()
        self._disconnect()
        self._update_buttons()


def main():
    report_pc_ip(DEFAULT_RP_IP)
    app = QApplication(sys.argv)
    window = MainWindow()
    window.show()
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
