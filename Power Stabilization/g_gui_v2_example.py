import sys
import os
import re
import numpy as np
import struct
import traceback
import pyqtgraph as pg
import pandas as pd
from scipy.optimize import curve_fit
from datetime import datetime
from scipy.signal import savgol_filter, find_peaks
from scipy.interpolate import interp1d
from itertools import product
from time import time, perf_counter

from PyQt5 import uic
from PyQt5.QtSerialPort import QSerialPort, QSerialPortInfo
from PyQt5.QtWidgets import QApplication, QMessageBox, QSpinBox, QMainWindow, QVBoxLayout, QFileDialog
from PyQt5.QtNetwork import QTcpSocket, QAbstractSocket
from PyQt5.QtCore import QIODevice, QTimer, Qt, QSignalBlocker, QByteArray
from PyQt5.QtGui import QFont
from PyQt5.QtCore import QThread, pyqtSignal


class Interface(QMainWindow):
    def __init__(self):
        super().__init__()
        uic.loadUi('gravimeter_v2.ui', self)

        # resize the main window________________________________________________________________________________________
        # self.resize(960, 743)      # (width, height)
        # self.showFullScreen()

        # flags settings________________________________________________________________________________________________
        self.is_tcp_open = False
        self.is_scanned = False

        self.data = {}
        self.clear_data()

        self.mod_data = np.array([])
        self.scan_data = np.array([])
        self.scan_state = 0
        self.scan_counter = 0
        self.value_before_scan = 0.0
        self.scan_items = {'param': self.cmbScanParam,
                           'start': self.spbScanStart,
                           'stop': self.spbScanStop,
                           'center': self.spbScanCenter,
                           'span': self.spbScanSpan,
                           'step': self.spbScanStep,
                           'points': self.spbScanNPoints,
                           'n_cycles': self.spbScanNCycles,
                           'type': self.cmbScanType}

        self.scan_cfg = {'param': '', 'start': 0.0, 'stop': 0.0, 'center': 0.0, 'span': 0.0,
                         'step': 0.0, 'points': 0, 'n_cycles': 1, 'type': 'in series'}

        self.scan_params = {'advantex+_raman1': self.spbRaman1Freq,
                            'advantex+_raman3': self.spbRaman3Freq,
                            'chirp_rate': self.spbChirpRate,
                            'phase_k': self.spbRaman3Phase,
                            'tau_raman1': self.spbTau,
                            'T_time': self.spbT}

        self.lock_params = {'state': False, 'old_alpha': 0.0, 'sign': +1,
                            'counts+': -2, 'counts-': -2,
                            'norm+': np.array([]), 'scan+': np.array([]), 'vibr+': np.array([]), 'g+': 0.0, 'corr+': np.array([]),
                            'norm-': np.array([]), 'scan-': np.array([]), 'vibr-': np.array([]), 'g-': 0.0, 'corr-': np.array([]),
                            'fit_scan+': np.array([]), 'fit_scan-': np.array([])}

        self.markers = {'raman1': 0, 'raman2': 0, 'raman3': 0, 'imag1': 0, 'imag2': 0, 'imag3': 0}
        self.int_error = 0.0

        # constants and variables_______________________________________________________________________________________
        self.buffer = QByteArray()

        # Serial communication settings_________________________________________________________________________________
        self.mw_serial = QSerialPort()
        self.refresh_ports('mw')

        # TCP communication settings____________________________________________________________________________________
        self.socket = QTcpSocket(self)
        self.socket.connected.connect(self.on_connected)
        self.socket.readyRead.connect(self.on_ready_read)
        self.socket.disconnected.connect(self.on_disconnected)
        self.socket.errorOccurred.connect(self.on_socket_error)

        # plot settings_________________________________________________________________________________________________
        self.plotPlot = pg.PlotWidget()
        self.plotPlot.setBackground((255, 255, 255))
        self.plotPlot.showGrid(x=True, y=True, alpha=0.5)
        self.layoutPlot.addWidget(self.plotPlot)
        self.plotPlot.getAxis('left').setLabel('Channel 1')
        self.plotPlot.getAxis('left').setPen(pg.mkPen(color='b'))
        self.plotPlot.getAxis('left').setTextPen(pg.mkPen(color='b'))
        self.plotPlot.getAxis('right').setLabel('Channel 2')
        self.plotPlot.getAxis('right').setPen(pg.mkPen(color='r'))
        self.plotPlot.getAxis('right').setTextPen(pg.mkPen(color='r'))
        self.plotPlot.showAxis('right')
        self.right_plot = pg.ViewBox()
        self.plotPlot.scene().addItem(self.right_plot)
        self.plotPlot.getAxis('right').linkToView(self.right_plot)
        self.plotPlot.getViewBox().sigResized.connect(lambda: self.update_views('main'))
        self.curve_left = self.plotPlot.plot([0], [0], pen='b')
        self.curve_right = pg.PlotDataItem([0], [0], pen='r')
        self.right_plot.addItem(self.curve_right)

        self.plotPlot_2 = pg.PlotWidget()
        self.plotPlot_2.setBackground((255, 255, 255))
        self.plotPlot_2.showGrid(x=True, y=True, alpha=0.5)
        self.layoutPlot_2.addWidget(self.plotPlot_2)
        self.plotPlot_2.getAxis('left').setLabel('Channel 1: APD Signal')
        self.plotPlot_2.getAxis('left').setPen(pg.mkPen(color='b'))
        self.plotPlot_2.getAxis('left').setTextPen(pg.mkPen(color='b'))
        self.plotPlot_2.getAxis('right').setLabel('Channel 2: Accelerometer')
        self.plotPlot_2.getAxis('right').setPen(pg.mkPen(color='r'))
        self.plotPlot_2.getAxis('right').setTextPen(pg.mkPen(color='r'))
        self.plotPlot_2.showAxis('right')
        self.plotPlot_2.setXRange(0, 16383)
        self.plotPlot_2.setYRange(-1.0, 0)
        self.rp_plot = pg.ViewBox()
        self.rp_plot.setYRange(-10, 10)
        self.plotPlot_2.scene().addItem(self.rp_plot)
        self.plotPlot_2.getAxis('right').linkToView(self.rp_plot)
        self.plotPlot_2.getViewBox().sigResized.connect(lambda: self.update_views('rp'))
        self.pd_curve_1 = self.plotPlot_2.plot([0], [0], pen='b')
        self.pd_curve_2 = pg.PlotDataItem([0], [0], pen='r')
        self.rp_plot.addItem(self.pd_curve_2)
        self.area = {'raman1': pg.LinearRegionItem([0, 0.1], brush=pg.mkBrush( 0, 255, 255, 100), pen=pg.mkPen(  0, 255, 255, 100), movable=False),
                     'raman2': pg.LinearRegionItem([0, 0.1], brush=pg.mkBrush( 0, 255, 255, 100), pen=pg.mkPen(  0, 255, 255, 100), movable=False),
                     'raman3': pg.LinearRegionItem([0, 0.1], brush=pg.mkBrush( 0, 255, 255, 100), pen=pg.mkPen(  0, 255, 255, 100), movable=False),
                     'imag1': pg.LinearRegionItem([0, 0.1], brush=pg.mkBrush(255, 127,  80, 100), pen=pg.mkPen(255, 127,  80, 100), movable=False),
                     'imag2': pg.LinearRegionItem([0, 0.1], brush=pg.mkBrush(255, 127,  80, 100), pen=pg.mkPen(255, 127,  80, 100), movable=False),
                     'imag3': pg.LinearRegionItem([0, 0.1], brush=pg.mkBrush(255, 127,  80, 100), pen=pg.mkPen(255, 127,  80, 100), movable=False)}
        for key in self.area.keys():
            self.plotPlot_2.addItem(self.area[key])

        # initialize qt items___________________________________________________________________________________________
        self.btnOpen.clicked.connect(self.connect)
        self.btnClearData.clicked.connect(self.clear_data)
        self.btnScanData.clicked.connect(self.start_scan)
        self.btnOpenMW.clicked.connect(self.open_mw)
        self.btnRefreshPort.clicked.connect(lambda: self.refresh_ports('mw'))
        self.btnSaveData.clicked.connect(self.save_data)
        self.btnLock.clicked.connect(self.lock_fringe)

        self.cmbAxisX.addItems(['frame', 'scan_data', 'aver_scan', 'measurements'])
        self.cmbAxisY_1.addItems(['sum_1', 'norm', 'accel', 'gravity', 'raman'])  # 'pulse1', 'pulse2', 'pulse3'])
        self.cmbAxisY_2.addItems(['sum_2', 'aver_data', 'accel', 'fit_param'])  # , 'pulse2', 'pulse3'])
        self.cmbAxisX.currentTextChanged.connect(self.plot_data)
        self.cmbAxisY_1.currentTextChanged.connect(self.plot_data)
        self.cmbAxisY_2.currentTextChanged.connect(self.plot_data)

        for key in self.scan_params.keys():
            self.scan_items['param'].addItem(key)
        self.scan_items['param'].currentTextChanged.connect(lambda: self.update_scan_cfg('param'))
        self.scan_items['start'].editingFinished.connect(lambda: self.update_scan_cfg('start'))
        self.scan_items['stop'].editingFinished.connect(lambda: self.update_scan_cfg('stop'))
        self.scan_items['center'].editingFinished.connect(lambda: self.update_scan_cfg('center'))
        self.scan_items['span'].editingFinished.connect(lambda: self.update_scan_cfg('span'))
        self.scan_items['step'].editingFinished.connect(lambda: self.update_scan_cfg('step'))
        self.scan_items['points'].editingFinished.connect(lambda: self.update_scan_cfg('points'))
        self.scan_items['n_cycles'].valueChanged.connect(lambda: self.update_scan_cfg('n_cycles'))
        self.scan_items['type'].currentTextChanged.connect(lambda: self.update_scan_cfg('type'))
        self.cmbAverParam.addItems(['sum_1', 'sum_2', 'norm'])

        self.ckbModEn.toggled.connect(lambda: self.update_scan_cfg('modulation'))
        self.spbPeriodDots.editingFinished.connect(lambda: self.update_scan_cfg('modulation'))
        self.spbModDepth.editingFinished.connect(lambda: self.update_scan_cfg('modulation'))

        self.spbRaman1Freq.valueChanged.connect(lambda: self.process_advantex_plus())
        self.spbRaman2Freq.valueChanged.connect(lambda: self.process_advantex_plus())
        self.spbRaman3Freq.valueChanged.connect(lambda: self.process_advantex_plus())
        self.spbRaman3Phase.valueChanged.connect(lambda: self.process_advantex_plus())
        self.spbT.valueChanged.connect(lambda: self.chirp_changed())
        self.spbTau.valueChanged.connect(lambda: self.chirp_changed())
        self.spbChirpRate.valueChanged.connect(lambda: self.chirp_changed())
        self.ckbRaman1Pulse.stateChanged.connect(lambda: self.process_advantex_plus())
        self.ckbRaman2Pulse.stateChanged.connect(lambda: self.process_advantex_plus())
        self.ckbRaman3Pulse.stateChanged.connect(lambda: self.process_advantex_plus())

        self.spbStabOut.valueChanged.connect(lambda val: self.update_dac(val))

    """_______________________________TCP socket functions______________________________________"""

    def connect(self, state):
        try:
            if state:
                print("Connecting...")
                self.socket.disconnectFromHost()
                host = self.txtIP.text()
                port = int(self.txtPort.text())
                self.socket.connectToHost(host, port)
            else:
                print("Disconnecting...")
                self.socket.disconnectFromHost()
        except Exception:
            traceback.print_exc()

    def on_socket_error(self, error):
        print("Socket error:", self.socket.errorString())
        # self.btnEnConnection.setChecked(False)

    def on_connected(self):
        print("Connected to server")
        self.is_tcp_open = True
        self.btnStartCam.setEnabled(True)
        # self.initialize()

    def on_disconnected(self):
        print("Connection closed")
        self.is_tcp_open = False
        self.btnStartCam.setEnabled(False)

    def on_ready_read(self):
        try:
            self.buffer.append(self.socket.readAll())
            while True:
                if self.buffer.size() < 4:
                    break

                header = self.buffer.left(4).data()
                size = struct.unpack('!I', header)[0]
                if self.buffer.size() < (4 + size):
                    break

                self.buffer.remove(0, 4)
                payload = self.buffer.left(size).data()
                self.buffer.remove(0, size)

                if size == 16384 * 4 * 2:
                    raw_data = np.frombuffer(payload, dtype=np.float32)
                    if self.btnStartCam.isChecked():
                        self.data['rp_ch1'] = raw_data[:16384]
                        self.data['rp_ch2'] = raw_data[16384:]
                        self.process_data()
                        self.run_scan()
                        self.measure_g()
                        self.stabilize_raman()
                        self.plot_data()
                        self.save_raw_data()
        except Exception:
            traceback.print_exc()

    def send_request(self, val):
        try:
            cmd = f"SET:DAC:{val};"
            self.socket.write(cmd.encode())
        except Exception:
            traceback.print_exc()

    """______________________________data processing functions______________________________"""
    def process_data(self):
        try:
            # start_time = perf_counter()


            if len(self.data['frame']) < 1000:
                self.data['frame'] = np.append(self.data['frame'], len(self.data['frame']))
            # self.data['rp_ch1'] = self.data['rp_ch1'] - np.mean(self.data['rp_ch1'][:4000])

            # set markers
            width = self.spbRamanSpan.value()
            derivative = np.gradient(self.data['rp_ch1'])
            markers = find_peaks(derivative, height=0.01, distance=100)[0] - 2
            if len(markers) >= 3:
                for key, num in zip(['raman1', 'raman2', 'raman3'], [0, 1, 2]):
                    self.markers[key] = markers[num]
            # print(markers)

            # process raman pulses
            pulse1_back = np.mean(self.data['rp_ch1'][markers[1]-width:markers[1]])
            self.data['rp_ch1'] = self.data['rp_ch1'] - pulse1_back
            pulse1 = np.mean(self.data['rp_ch1'][markers[1]:markers[1]+width]) - np.mean(self.data['rp_ch1'][markers[1]-width:markers[1]])
            # pulse2 = np.mean(self.data['rp_ch1'][markers[1]:markers[1]+width]) / 2
            # pulse3 = np.mean(self.data['rp_ch1'][markers[2]:markers[2]+width]) - np.mean(self.data['rp_ch1'][markers[2]-width:markers[2]])
            raman = np.mean([pulse1]) / 1
            self.data['raman'] = np.append(self.data['raman'], round(raman, 8))[-1000:]
            # self.data['pulse1'] = np.append(self.data['pulse1'], round(pulse1, 6))
            # self.data['pulse2'] = np.append(self.data['pulse2'], round(pulse2, 6))
            # self.data['pulse3'] = np.append(self.data['pulse3'], round(pulse3, 6))

            # process apd data
            cut1 = int(self.spbSum1PulsePos.value())
            cut2 = int(self.spbSum2PulsePos.value())
            cut3 = int(self.spbBackPulsePos.value())
            self.markers['imag1'] = cut1
            self.markers['imag2'] = cut2
            self.markers['imag3'] = cut3
            width = int(self.spbPulseWidth.value())
            sum1 = np.mean(self.data['rp_ch1'][cut1:(cut1+width)]) / 1
            sum2 = np.mean(self.data['rp_ch1'][cut2:(cut2+width)]) / 1
            back = np.mean(self.data['rp_ch1'][cut3:(cut3+width)]) / 1
            self.data['sum_1'] = np.append(self.data['sum_1'], round(sum1, 8))[-1000:]
            self.data['sum_2'] = np.append(self.data['sum_2'], round(sum2, 8))[-1000:]
            self.data['norm'] = np.append(self.data['norm'], round((sum1 - back) / (sum2 - back), 8))[-1000:]
            # if not self.btnFitImage.isChecked():

            # process accelerometer data
            """dt = 2.048e-6
            T = self.spbT.value() * 1e-6
            delay = int(self.spbAccDelay.value()) * dt
            self.data['time'] = np.linspace(0, dt * 16383, 16384) - dt * self.spb1stPulsePos.value() - delay
            H_s = np.zeros_like(self.data['time'])
            mask_part1 = (self.data['time'] >= 0) & (self.data['time'] <= T)
            mask_part2 = (self.data['time'] > T) & (self.data['time'] <= 2*T)
            H_s[mask_part1] = self.data['time'][mask_part1]
            H_s[mask_part2] = 2 * T - self.data['time'][mask_part2]
            accel = np.trapz(H_s * self.data['rp_ch2'], dx=dt) * 1e6
            self.data['accel'] = np.append(self.data['accel'], round(accel, 12))
            self.data['corr'] = np.append(self.data['corr'], round(np.mean(self.data['rp_ch2']), 12))"""

            # end_time = perf_counter()
            # print(f"Executing time: {start_time-end_time:.6f} sec")
            # self.process_apd()
            """acc_filtered = savgol_filter(self.data['rp_ch2'], 20, 3)
            integ1 = np.cumsum(acc_filtered) * dt
            integ2 = np.cumsum(integ1) * dt
            delay = int(self.spbAccDelay.value())
            raman1, raman2, raman3 = self.spb1stPulsePos.value(), self.spb2ndPulsePos.value(), self.spb3rdPulsePos.value()
            accel = integ2[raman1+delay] - 2 * integ2[raman2+delay] + integ2[raman3+delay]
            self.data['accel'] = np.append(self.data['accel'], round(accel, 6))"""
        except Exception:
            traceback.print_exc()

    def save_raw_data(self):
        try:
            if self.btnFitImage.isChecked():
                file_name = self.txtSaveFolder.text()
                with open(f'{file_name}', 'a') as f:
                    alpha = self.data['scan_data'][-1]
                    norm = self.data['norm'][-1]
                    accel = self.data['rp_ch2']
                    data2write = [alpha, norm, *accel]
                    f.write(", ".join(map(str, data2write)) + "\n")
        except Exception:
            traceback.print_exc()

    def process_apd(self):
        try:
            if self.btnFitImage.isChecked():
                span = 400
                start1 = 15025
                start2 = 15825

                t1 = self.data['time'][start1]
                t2 = self.data['time'][start2]
                fit_time1 = self.data['time'][start1:start1 + span]
                fit_data1 = self.data['rp_ch1'][start1:start1 + span]
                fit_time2 = self.data['time'][start2:start2 + span]
                fit_data2 = self.data['rp_ch1'][start2:start2 + span]

                # fit
                guess1 = [np.amin(fit_data1),
                          # 300,
                          0,
                          t1]
                popt1, pcov1 = curve_fit(self.fit_func, fit_time1, fit_data1, p0=guess1, maxfev=10000)
                A1, C1, t_0_1 = popt1
                guess2 = [np.amin(fit_data2),
                          # 300,
                          0,
                          t2]
                popt2, pcov2 = curve_fit(self.fit_func, fit_time2, fit_data2, p0=guess2, maxfev=10000)
                A2, C2, t_0_2 = popt2

                self.data['norm'] = np.append(self.data['norm'], round((A1 - C1) / (A2 - C2), 8))
                # print(round((A1 - C1) / (A2 - C2), 5))
        except Exception:
            traceback.print_exc()

    def fit_func(self, x, A, C, t_0):
        return A * np.exp(1 * (t_0 - x)) + C

    def plot_data(self):
        try:
            # handle RP plot
            self.pd_curve_1.setData(self.data['rp_ch1'], pen='b')
            self.pd_curve_2.setData(self.data['rp_ch2'], pen='r')
            width_r = self.spbRamanSpan.value()
            width_i = self.spbPulseWidth.value()
            if len(self.area) == 6:
                for key in self.area.keys():
                    if key == 'imag1' or key == 'imag2' or key == 'imag3':
                        self.area[key].setRegion([self.markers[key], self.markers[key] + width_i])
                    else:
                        self.area[key].setRegion([self.markers[key], self.markers[key]+width_r])

            # handle Processing plot
            x = self.cmbAxisX.currentText()
            y1 = self.cmbAxisY_1.currentText()
            y2 = self.cmbAxisY_2.currentText()
            if y2 == 'fit_param':
                y2 = self.cmbImageFitParam.currentText()
            if x == 'aver_scan':
                self.cmbAxisY_2.setCurrentText('aver_data')
                self.curve_left.setData([0], [0], pen='b')
                self.curve_right.setData(self.data[x], self.data['aver_data'], pen='r')
                return
            elif x == 'scan_data' or x == 'frame':
                # self.cmbAxisY_2.setCurrentText('sum_2')
                if x == 'scan_data' and not self.is_scanned:
                    self.curve_left.setData([0], [0], pen='b')
                    self.curve_right.setData([0], [0], pen='r')
                    return
            elif x == 'measurements':
                self.cmbAxisY_1.setCurrentText('gravity')
                self.curve_left.setData(self.data[x], self.data['gravity'], pen='b')
                self.curve_right.setData([0], [0], pen='r')
                return
            self.curve_left.setData(self.data[x], self.data[y1], pen='b')
            self.curve_right.setData(self.data[x], self.data[y2], pen='r')
        except Exception:
            traceback.print_exc()

    def stabilize_raman(self):
        try:
            if self.btnStabRaman.isChecked():
                K_p = self.spbStabKp.value()
                K_i = self.spbStabKi.value()

                error = self.spbStabSetPoint.value() - self.data['raman'][-1]
                self.int_error += error
                output = K_p * error + K_i * self.int_error

                Out = np.clip(output, -1, 1)
                if Out == -1 or Out == 1:
                    self.int_error -= error

                self.update_dac(Out)

                self.spbStabSTD.setValue(np.std(self.data['raman'][-20:]))

                #self.spbStabOut.setEnabled(False)
                self.spbStabOut.setValue(Out)
            else:
                if self.int_error != 0:
                    self.int_error = 0.0
                    self.update_dac(0.0)
                    #self.spbStabOut.setEnabled(True)
                    self.spbStabOut.setValue(0)
        except Exception:
            traceback.print_exc()

    def update_dac(self, val):
        try:
            self.send_request(round(val, 5))
        except Exception:
            traceback.print_exc()

    def clear_data(self):
        try:
            self.data = {'frame': np.array([]), 'time': np.array([]),
                         'sum_1': np.array([]), 'sum_2': np.array([]), 'norm': np.array([]),
                         'scan_data': np.array([]), 'aver_scan': np.array([]), 'aver_data': np.array([]),
                         'gravity': np.array([]), 'measurements': np.array([]),
                         'accel': np.array([]), 'corr': np.array([]),
                         'atoms': np.array([]), 'ampl': np.array([]), 'x_pos': np.array([]), 'y_pos': np.array([]),
                         'x_sigma': np.array([]), 'y_sigma': np.array([]),
                         'rp_ch1': np.array([]), 'rp_ch2': np.array([]), 'raman': np.array([])}
                         # 'pulse1': np.array([]), 'pulse2': np.array([]), 'pulse3': np.array([])}
        except Exception:
            traceback.print_exc()

    """_____________________________scan_functions____________________________________"""
    def update_scan_cfg(self, key):
        try:
            self.scan_cfg['param'] = self.scan_items['param'].currentText()

            if key in ['start', 'stop', 'center', 'span', 'step']:
                if key == 'start':
                    self.scan_cfg[key] = self.scan_items[key].value()
                    self.scan_cfg['span'] = self.scan_cfg['stop'] - self.scan_cfg[key]
                    self.scan_cfg['center'] = self.scan_cfg['span'] / 2 + self.scan_cfg[key]
                elif key == 'stop':
                    self.scan_cfg[key] = self.scan_items[key].value()
                    self.scan_cfg['span'] = self.scan_cfg[key] - self.scan_cfg['start']
                    self.scan_cfg['center'] = self.scan_cfg['span'] / 2 + self.scan_cfg['start']
                elif key == 'center':
                    self.scan_cfg[key] = self.scan_items[key].value()
                    self.scan_cfg['start'] = self.scan_cfg[key] - self.scan_cfg['span'] / 2
                    self.scan_cfg['stop'] = self.scan_cfg[key] + self.scan_cfg['span'] / 2
                elif key == 'span':
                    self.scan_cfg[key] = self.scan_items[key].value()
                    self.scan_cfg['start'] = self.scan_cfg['center'] - self.scan_cfg[key] / 2
                    self.scan_cfg['stop'] = self.scan_cfg['center'] + self.scan_cfg[key] / 2
                elif key == 'step':
                    self.scan_cfg[key] = self.scan_items[key].value() * np.sign(self.scan_cfg['span'])

                if self.scan_cfg['step'] != 0:
                    self.scan_cfg['points'] = int(self.scan_cfg['span'] / self.scan_cfg['step']) + 1
                    if self.scan_cfg['span'] != 0:
                        self.scan_cfg['step'] = self.scan_cfg['span'] / (self.scan_cfg['points'] - 1)
                    else:
                        self.scan_cfg['step'] = 0
                else:
                    if self.scan_cfg['points'] > 1:
                        self.scan_cfg['step'] = self.scan_cfg['span'] / (self.scan_cfg['points'] - 1)
            elif key == 'points':
                self.scan_cfg[key] = self.scan_items[key].value()

                if self.scan_cfg['points'] > 1:
                    self.scan_cfg['step'] = self.scan_cfg['span'] / (self.scan_cfg['points'] - 1)
                else:
                    if self.scan_cfg['step'] != 0:
                        self.scan_cfg['points'] = int(self.scan_cfg['span'] / self.scan_cfg['step']) + 1
                        if self.scan_cfg['span'] != 0:
                            self.scan_cfg['step'] = self.scan_cfg['span'] / (self.scan_cfg['points'] - 1)
                        else:
                            self.scan_cfg['step'] = 0
            elif key in ['n_cycles', 'type']:
                if key == 'n_cycles':
                    self.scan_cfg[key] = self.scan_items[key].value()
                elif key == 'type':
                    self.scan_cfg[key] = self.scan_items[key].currentText()

            self.calc_modulation()

            self.scan_data = np.linspace(self.scan_cfg['start'], self.scan_cfg['stop'], self.scan_cfg['points'])

            if self.ckbModEn.isChecked():
                self.scan_data = self.scan_data + self.mod_data

            if self.scan_cfg['type'] == 'in series':
                self.scan_data = np.tile(self.scan_data, self.scan_cfg['n_cycles'])
            elif self.scan_cfg['type'] == 'in parallel':
                self.scan_data = np.repeat(self.scan_data, self.scan_cfg['n_cycles'])

            for key in ['start', 'stop', 'center', 'span', 'step', 'points']:
                self.block_and_update(self.scan_items[key], self.scan_cfg[key])
        except Exception:
            traceback.print_exc()

    def calc_modulation(self):
        try:
            dots = self.spbPeriodDots.value()
            interval = 2 * np.pi / (dots - 1)
            self.mod_data = self.spbModDepth.value() * np.sin(interval * np.linspace(0, self.scan_cfg['points']-1, self.scan_cfg['points']))
        except Exception:
            traceback.print_exc()

    def block_and_update(self, item, val):
        try:
            item.blockSignals(True)
            item.setValue(val)
            item.blockSignals(False)
        except Exception:
            traceback.print_exc()

    def start_scan(self, state):
        try:
            if state:
                if self.scan_cfg['points'] == 0:
                    self.btnScanData.setChecked(False)
                    return QMessageBox.information(self, 'Scan Error', 'Scan Points Number is 0.')
                self.widgetScan.setEnabled(False)
                self.scan_state = 0
                self.scan_counter = 0
                self.is_scanned = True
            else:
                self.is_scanned = False
                self.widgetScan.setEnabled(True)
                self.scan_params[self.scan_cfg['param']].setValue(self.value_before_scan)
        except Exception:
            traceback.print_exc()

    def run_scan(self):
        try:
            if self.is_scanned:
                # clear data and set first value
                if self.scan_state == 0:
                    self.clear_data()
                    self.value_before_scan = self.scan_params[self.scan_cfg['param']].value()
                    self.scan_params[self.scan_cfg['param']].setValue(self.scan_data[0])
                    self.scan_state = 1
                    self.pgbScan.setMaximum(len(self.scan_data) - 1)
                    return
                # start scanning
                elif self.scan_state == 1:
                    if self.scan_counter < len(self.scan_data) - 1:
                        self.data['scan_data'] = np.append(self.data['scan_data'], round(self.scan_data[self.scan_counter], 5))
                        self.pgbScan.setValue(self.scan_counter)
                        self.scan_counter += 1
                        self.scan_params[self.scan_cfg['param']].setValue(self.scan_data[self.scan_counter])
                        # print(self.scan_data[self.scan_counter])
                        self.average_data()
                    elif self.scan_counter == len(self.scan_data) - 1:
                        self.data['scan_data'] = np.append(self.data['scan_data'], round(self.scan_data[self.scan_counter], 5))
                        self.pgbScan.setValue(self.scan_counter)
                        self.start_scan(False)
        except Exception:
            traceback.print_exc()

    def average_data(self):
        try:
            for aver_param, param in zip(['aver_scan', 'aver_data'], ['scan_data', self.cmbAverParam.currentText()]):
                rest_size = self.scan_cfg['points'] - len(self.data[param]) % self.scan_cfg['points']
                data = np.append(self.data[param], np.zeros(rest_size))
                n_cycles = len(data) // self.scan_cfg['points']
                data = np.reshape(data, (n_cycles, self.scan_cfg['points']))
                col_lim = int(self.scan_cfg['points'] - rest_size)
                row_lim = n_cycles - 1 if rest_size else n_cycles
                if n_cycles > 1:
                    self.data[aver_param] = np.append(np.mean(data[:, :col_lim], axis=0), np.mean(data[:row_lim, col_lim:], axis=0))
                else:
                    self.data[aver_param] = self.data[param]
        except Exception:
            traceback.print_exc()

    """________________________MW generator functions_________________________________"""
    def open_mw(self, state):
        try:
            if state:
                self.mw_serial.setPortName(self.cmbPorts.currentText())
                self.mw_serial.setBaudRate(115200)
                if not self.mw_serial.open(QIODevice.ReadWrite):
                    self.btnOpenMW.setChecked(False)
                    print("Cannot open port!")
                    return
            else:
                self.mw_serial.close()
        except Exception:
            traceback.print_exc()

    def refresh_ports(self, key):
        try:
            ports = [port.portName() for port in QSerialPortInfo.availablePorts()]
            if key == 'mw':
                self.cmbPorts.clear()
                self.cmbPorts.addItems(ports)
                if 'COM48' in ports:
                    self.cmbPorts.setCurrentText('COM48')
            elif key == 'acc':
                self.cmbPorts_2.clear()
                self.cmbPorts_2.addItems(ports)
                if 'COM25' in ports:
                    self.cmbPorts_2.setCurrentText('COM25')
            print("Available COM ports:", ports)
        except Exception:
            traceback.print_exc()

    def process_advantex_plus(self):
        try:
            if self.btnOpenMW.isChecked():
                raman_1 = self.spbRaman1Freq.value()
                raman_2 = self.spbRaman2Freq.value()
                raman_3 = self.spbRaman3Freq.value()
                phase_3 = self.spbRaman3Phase.value()
                tau_us = self.spbTau.value()
                T_us = self.spbT.value()
                ttl_1 = int(self.ckbRaman1Pulse.isChecked())
                ttl_2 = int(self.ckbRaman2Pulse.isChecked())
                ttl_3 = int(self.ckbRaman3Pulse.isChecked())

                dt = 20     # ns
                freq_1 = (round(2 ** 51 * (147e6 / raman_1)) >> 8) & ((1 << 28) - 1)   # 3.5 bytes
                freq_2 = (round(2 ** 51 * (147e6 / raman_2)) >> 0) & ((1 << 36) - 1)   # 4.5 bytes
                freq_3 = (round(2 ** 51 * (147e6 / raman_3)) >> 0) & ((1 << 36) - 1)   # 4.5 bytes
                phase_1 = (round(2 ** 14 * phase_3 * 147e6 / (2 * np.pi * raman_3))) & ((1 << 16) - 1)  # 2 bytes
                tau_ticks = int(tau_us / 2 * 1000 / dt)
                T_ticks = int(T_us * 1000 / dt)
                ttl = (ttl_3 << 2) | (ttl_2 << 1) | ttl_1
                data = (phase_1 << 144) | (ttl << 140) | (T_ticks << 116) | (tau_ticks << 100) | (freq_1 << 72) | (freq_2 << 36) | freq_3

                byte_list = list(data.to_bytes(22, byteorder='big'))
                # print(byte_list)

                self.mw_serial.write(bytes(byte_list))
        except Exception:
            traceback.print_exc()

    def chirp_changed(self):
        try:
            if self.btnOpenMW.isChecked():
                freq_add = self.spbChirpRate.value() * self.spbT.value() * 1e-6
                raman_1 = self.spbRaman1Freq.value()
                # raman_1 = float((round(2 ** 51 * (147e6 / raman_1)) >> 8) << 28)
                # raman_1 = 147e6 / (raman_1 / 2 ** 51)
                # print(freq_add)

                self.spbRaman2Freq.blockSignals(True)
                self.spbRaman3Freq.blockSignals(True)
                self.spbRaman2Freq.setValue(raman_1 + freq_add)
                self.spbRaman3Freq.setValue(raman_1 + 2 * freq_add)
                self.spbRaman2Freq.blockSignals(False)
                self.spbRaman3Freq.blockSignals(False)
                self.spbRaman1Freq.valueChanged.emit(raman_1)
        except Exception:
            traceback.print_exc()

    """______________________________lock functions______________________________________"""
    def lock_fringe(self, state):
        try:
            if state:
                self.clear_data()
                for key in ['norm+', 'norm-', 'scan+', 'scan-', 'vibr+', 'vibr-', 'corr+', 'corr-']:
                    self.lock_params[key] = np.array([])
                self.lock_params['g+'] = 0.0
                self.lock_params['g-'] = 0.0
                self.lock_params['sign'] = +1
                self.lock_params['counts+'], self.lock_params['counts-'] = -2, -2
                self.lock_params['old_alpha'] = self.spbChirpRate.value()
                T = self.spbT.value() * 1e-6
                a_p, a_m, da = self.spbPlusAlpha.value(), self.spbMinusAlpha.value(), 1/(4*T**2)
                alpha = a_p + self.lock_params['counts+'] * da
                self.lock_params['fit_scan+'] = np.linspace(a_p - 2*da, a_p + 2*da, 500000)
                self.lock_params['fit_scan-'] = np.linspace(a_m - 2*da, a_m + 2*da, 500000)
                self.spbRaman1Freq.setValue(self.spbPlusRamanFreq.value())
                self.spbChirpRate.setValue(alpha)
                self.lock_params['state'] = True
            else:
                self.lock_params['state'] = False
                self.spbChirpRate.setValue(self.lock_params['old_alpha'])
                self.spbRaman1Freq.setValue(self.spbPlusRamanFreq.value())
        except Exception:
            traceback.print_exc()

    def measure_g(self):
        try:
            if self.lock_params['state']:
                T = self.spbT.value() * 1e-6
                c = 299792458
                k = 2 * np.pi * (self.spbOmega1.value() + self.spbOmega2.value()) / c * 1e12
                a_p, a_m, da = self.spbPlusAlpha.value(), self.spbMinusAlpha.value(), 1/(4*T**2)
                a_c, g_c = self.spbAccCoeff.value(), self.spbGCoeff.value()
                num = self.spbNumPerFit.value()

                # handle income data
                if self.lock_params['sign'] > 0:
                    s, k, a_c, g_c = '+', +k, +a_c, +g_c
                else:
                    s, k, a_c, g_c = '-', -k, -a_c, -g_c
                # old_params = f'norm{s}, scan{s}, vibr{s}, {self.lock_params[f"counts{s}"]}, g{s}'

                self.lock_params[f'norm{s}'] = np.append(self.lock_params[f'norm{s}'], self.data['norm'][-1])[-num:]
                self.lock_params[f'scan{s}'] = np.append(self.lock_params[f'scan{s}'], self.spbChirpRate.value())[-num:]
                self.lock_params[f'vibr{s}'] = np.append(self.lock_params[f'vibr{s}'], self.data['accel'][-1])[-num:]
                # self.lock_params[f'corr{s}'] = np.append(self.lock_params[f'corr{s}'], self.data['corr'][-1])[-5:]
                # self.lock_params[f'vibr{s}'] = self.lock_params[f'vibr{s}'] - self.lock_params[f'vibr{s}'][0]   # - np.mean(self.lock_params[f'vibr{s}'])

                if self.lock_params[f'counts{s}'] < 2:
                    self.lock_params[f'counts{s}'] += 1
                else:
                    self.lock_params[f'counts{s}'] = -2

                # calculate g from fit
                if len(self.lock_params[f'norm{s}']) >= num:
                    norm = self.lock_params[f'norm{s}']
                    corr = self.lock_params[f'scan{s}'] + a_c * self.lock_params[f'vibr{s}'] # + g_c * self.lock_params[f'corr{s}']
                    guess = [abs(np.amax(norm) - np.amin(norm)) / 2,
                             np.mean(norm),
                             np.pi]  # 9.8143
                    popt, pcov = curve_fit(self.fit_cos, corr, norm, p0=guess, maxfev=10000)
                    fit_y = self.fit_cos(self.lock_params[f'fit_scan{s}'], *popt)
                    self.lock_params[f'g{s}'] = round(self.lock_params[f'fit_scan{s}'][np.argmin(fit_y)] * 2 * np.pi / k, 8)
                    # self.lock_params[f'g{s}'] = round(popt[-1], 8)

                if self.lock_params['g+'] != 0.0 and self.lock_params['g-'] != 0.0:
                    g = round((self.lock_params['g+'] + self.lock_params['g-']) / 2, 8)
                    self.data['gravity'] = np.append(self.data['gravity'], g)
                    self.data['measurements'] = np.append(self.data['measurements'], len(self.data['gravity']))

                # set new output data
                self.lock_params['sign'] *= -1
                s = '+' if self.lock_params['sign'] > 0 else '-'
                n = self.lock_params[f'counts{s}']
                if self.lock_params['sign'] > 0:
                    alpha = a_p + n * da
                    self.spbRaman1Freq.setValue(self.spbPlusRamanFreq.value())
                else:
                    alpha = a_m - n * da            # ! replace + by -
                    self.spbRaman1Freq.setValue(self.spbMinusRamanFreq.value())
                self.spbChirpRate.setValue(alpha)
                # new_params = f', {s}, {n}, {int(alpha)}, {int(n * da)}, {int(self.spbRaman1Freq.value())}'
                # print(old_params+new_params)

                if len(self.data['gravity']) > 20:
                    self.spbGravSTD.setValue(np.std(self.data['gravity'][-20:]))

                # save data
                if len(self.data['gravity']):
                    file_name = self.txtSaveFolder.text()
                    with open(f'{file_name}', 'a') as f:
                        date = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
                        g_p = self.lock_params['g+']
                        g_m = self.lock_params['g-']
                        g = self.data['gravity'][-1]
                        f.write(f"{date} {g_p:.8f} {g_m:.8f} {g:.8f}\n")
        except Exception:
            traceback.print_exc()

    def fit_cos(self, alpha, A, B, phi):
        try:
            T = self.spbT.value() * 1e-6
            """c = 299792458
            k = 2 * np.pi * (self.spbOmega1.value() + self.spbOmega2.value()) / c * 1e12
            k = +k if self.lock_params['sign'] > 0 else -k"""
            return A * np.cos(2*np.pi * T**2 * alpha - phi) + B     # k * g * T**2
        except Exception:
            traceback.print_exc()

    """______________________________some general functions______________________________"""
    def save_data(self):
        try:
            if self.btnStartCam.isChecked():
                self.btnStartCam.click()
                data = {'sum_1': self.data['sum_1'],
                        'sum_2': self.data['sum_2'],
                        'norm': self.data['norm'],
                        'accel': self.data['accel'],
                        'corr': self.data['corr']}
                if self.btnScanData.isChecked():
                    data['scan'] = self.data['scan_data']
                df = pd.DataFrame(data)
                file_path, _ = QFileDialog.getSaveFileName(self, "Save File as...", "", "CSV Data (*.csv);;All Files (*)")
                if file_path:
                    df.to_csv(file_path, index=False)
                self.btnStartCam.click()
        except Exception:
            traceback.print_exc()

    def update_views(self, plot):
        try:
            if plot == 'main':
                self.right_plot.setGeometry(self.plotPlot.getViewBox().sceneBoundingRect())
            elif plot == 'rp':
                self.rp_plot.setGeometry(self.plotPlot_2.getViewBox().sceneBoundingRect())
        except Exception:
            traceback.print_exc()

    def closeEvent(self, event):
        reply = QMessageBox.question(self, 'Quit', 'Are you sure you want to quit?', QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if reply == QMessageBox.Yes:
            QApplication.quit()
            event.accept()
        else:
            event.ignore()


def main():
    app = QApplication(sys.argv)
    app.setStyle("Fusion")

    window = Interface()
    window.show()

    sys.exit(app.exec_())


if __name__ == '__main__':
    main()
