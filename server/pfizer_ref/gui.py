"""
GUI Designed for Pfizer Project

Original Author: Michael Kaca
Copyright @2026 Olden Labs
"""
import logging
import os
import sys
import getpass
import time
import signal
import subprocess
import threading
import importlib
from concurrent.futures import ThreadPoolExecutor
import shutil
from datetime import datetime
from logging.handlers import RotatingFileHandler
from PyQt5.QtWidgets import (
    QApplication, QWidget, QPushButton, QLabel, QVBoxLayout,
    QHBoxLayout, QComboBox, QGroupBox, QMessageBox,
    QTableWidget, QTableWidgetItem, QHeaderView, QSizePolicy,
    QStyledItemDelegate, QStyle, QDialog, QPlainTextEdit,
    QLineEdit, QTextEdit, QProgressBar, QSlider
)
from PyQt5.QtCore import Qt, QTimer, QEvent, pyqtSignal, QFileSystemWatcher
from PyQt5.QtGui import QColor, QPainter, QIntValidator

from src.utils import smart_print, run_remote_command, get_ip_from_uid, run_local_command, get_videos_dir, get_disk_usage, get_uid_mappings

USERNAME = getpass.getuser()
VIDEOS_DIR = get_videos_dir()
DOME_USER = "oldendome"
DOME_SSH_PORT = 22
STATUS_TIMER_INTERVAL = 120000  # 120 seconds = 120,000 milliseconds
DISK_REFRESH_INTERVAL = 30000        # 30 seconds
DISK_REFRESH_INTERVAL_HIGH = 10000  # 10 seconds when disk >= 90%
PHASE3_ALERT_FILE = "/var/log/pfi-server/phase3_alert.txt"
CABLE_SWAP_ALERT_FILE = "/var/log/pfi-server/cable_swap_alert.txt"
CONSTANTS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "src", "constants.py")

# Stylesheet constants
BTN_H      = 54   # main action buttons
BTN_H_MD   = 40   # small secondary buttons (refresh)
BTN_H_SM   = 36   # small secondary buttons (refresh)
DROP_H     = 46   # dropdown

STYLE_BUTTON_START = """
QPushButton {
    background-color: #8FBCAF; color: #1a1a1a;
    font-size: 16px; font-weight: bold;
    padding: 0 20px; border-radius: 8px; border: none;
}
QPushButton:hover { background-color: #7AADA2; }
QPushButton:pressed { background-color: #5E9690; }
"""
STYLE_BUTTON_STOP = """
QPushButton {
    background-color: #C48181; color: #1a1a1a;
    font-size: 16px; font-weight: bold;
    padding: 0 20px; border-radius: 8px; border: none;
}
QPushButton:hover { background-color: #B56E6E; }
QPushButton:pressed { background-color: #9E5A5A; }
"""
STYLE_BUTTON_PREVIEW = """
QPushButton {
    background-color: #F4A621; color: #1a1a1a;
    font-size: 16px; font-weight: bold;
    padding: 0 20px; border-radius: 8px; border: none;
}
QPushButton:hover { background-color: #D9921E; }
QPushButton:pressed { background-color: #BD7E1A; }
"""
STYLE_BUTTON_SETTINGS = """
QPushButton {
    background-color: #78909C; color: #ffffff;
    font-size: 16px; font-weight: bold;
    padding: 0 20px; border-radius: 8px; border: none;
}
QPushButton:hover { background-color: #607D8B; }
QPushButton:pressed { background-color: #546E7A; }
"""
STYLE_BUTTON_DISABLED = """
QPushButton {
    background-color: #C8C8C8; color: #888888;
    font-size: 16px; font-weight: bold;
    padding: 0 20px; border-radius: 8px; border: none;
}
"""
STYLE_BUTTON_REFRESH = """
QPushButton {
    background-color: transparent; color: #5A9B91;
    font-size: 14px; font-weight: bold;
    border: 2px solid #8FBCAF; border-radius: 6px;
    padding: 0 12px;
}
QPushButton:hover { background-color: #E8F5F3; }
QPushButton:pressed { background-color: #C5E8E3; }
QPushButton:disabled { background-color: transparent; color: #AAAAAA; border-color: #CCCCCC; }
"""
STYLE_BUTTON_ADD = """
QPushButton {
    background-color: transparent; color: #5A9B91;
    font-size: 20px; font-weight: bold;
    border: 2px solid #8FBCAF; border-radius: 6px;
    padding: 0 12px;
}
QPushButton:hover { background-color: #E8F5F3; }
QPushButton:pressed { background-color: #C5E8E3; }
QPushButton:disabled { background-color: transparent; color: #AAAAAA; border-color: #CCCCCC; }
"""
STYLE_DROPDOWN = """
QComboBox {
    font-size: 15px; font-weight: bold;
    padding: 0 14px;
    border: 2px solid #8FBCAF; border-radius: 8px;
    background-color: #f8f9fa; color: #1a1a1a;
}
QComboBox:hover { border-color: #5E9690; background-color: #eef7f5; }
QComboBox::drop-down {
    subcontrol-origin: padding; subcontrol-position: top right;
    width: 28px; border-left: 1px solid #8FBCAF;
    border-radius: 0 6px 6px 0;
}
QComboBox::down-arrow { image: none; }
QComboBox QAbstractItemView {
    border: 2px solid #8FBCAF; border-radius: 4px;
    selection-background-color: #8FBCAF;
    font-size: 15px; padding: 4px;
}
"""
STYLE_GROUPBOX = """
QGroupBox {
    font-size: 12px; font-weight: bold; color: #666666;
    border: 2px solid #d8d8d8; border-radius: 8px;
    margin-top: 10px; padding-top: 4px;
}
QGroupBox::title {
    subcontrol-origin: margin; subcontrol-position: top left;
    padding: 0 6px; left: 10px;
}
"""
STYLE_TABLE = """
QTableWidget {
    border: 2px solid #d8d8d8; border-radius: 6px;
    gridline-color: #ebebeb; font-size: 14px;
    background-color: #fafafa; outline: none;
}
QHeaderView::section {
    background-color: #5A9B91; color: white;
    font-weight: bold; font-size: 13px;
    padding: 6px 12px; border: none;
    border-right: 1px solid #4a8b81;
}
QTableWidget::item { padding: 4px 12px; }
QTableWidget::item:selected { background-color: #fafafa; color: #1a1a1a; }
"""
STYLE_LABEL_DEFAULT  = "background-color: #94BFC6; color: #1a1a1a; padding: 0 12px; font-size: 14px; font-weight: bold; border-radius: 6px;"
STYLE_LABEL_FETCHING = "background-color: #B0BEC5; color: #37474F;  padding: 0 12px; font-size: 14px; font-weight: bold; border-radius: 6px;"
STYLE_LABEL_OFFLINE  = "background-color: #C48181; color: #1a1a1a; padding: 0 12px; font-size: 14px; font-weight: bold; border-radius: 6px;"
STYLE_LABEL_STOPPED  = "background-color: #F4A621; color: #1a1a1a; padding: 0 12px; font-size: 14px; font-weight: bold; border-radius: 6px;"
STYLE_LABEL_RECORDING= "background-color: #8FBCAF; color: #1a1a1a; padding: 0 12px; font-size: 14px; font-weight: bold; border-radius: 6px;"
STYLE_LABEL_ERROR    = "background-color: #FF3535; color: #ffffff;  padding: 0 12px; font-size: 14px; font-weight: bold; border-radius: 6px;"
STYLE_LABEL_TIMEOUT  = "background-color: #FF6B35; color: #ffffff;  padding: 0 12px; font-size: 14px; font-weight: bold; border-radius: 6px;"

STATUS_TABLE_COLORS = {
    "RECORDING": "#8FBCAF",
    "STOPPED":   "#F4A621",
    "OFFLINE":   "#C48181",
    "ERROR":     "#FF3535",
    "TIMEOUT":   "#FF6B35",
}
STATUS_TABLE_FG = {
    "RECORDING": "#1a1a1a",
    "STOPPED":   "#1a1a1a",
    "OFFLINE":   "#1a1a1a",
    "ERROR":     "#ffffff",
    "TIMEOUT":   "#ffffff",
}

LOG_LEVEL = os.environ.get("GUI_LOG_LEVEL", "INFO").upper()
numeric_level = getattr(logging, LOG_LEVEL, logging.INFO)
logging.basicConfig(level=numeric_level)
logger = logging.getLogger("gui")


file_handler = RotatingFileHandler(
    "/var/log/pfi-server/log_gui.txt",
    maxBytes=10*1024*1024,
    backupCount=10
)
file_handler.setLevel(logging.INFO)
file_handler.setFormatter(logging.Formatter('%(asctime)s - %(levelname)s - %(message)s'))
logger.addHandler(file_handler)
smart_print("Logger initialized", sp_logger=logger, level="info")

# Track orphaned VLC subprocesses for cleanup on shutdown
_vlc_processes = []

_status_executor = ThreadPoolExecutor(max_workers=10)


def stop_orphan_vlc():
    for proc in _vlc_processes[:]:
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
            except Exception:
                pass
    _vlc_processes.clear()


def cleanup(gui_instance):
    if getattr(cleanup, "_done", False):
        return
    cleanup._done = True

    try:
        if hasattr(gui_instance, "status_timer") and gui_instance.status_timer.isActive():
            gui_instance.status_timer.stop()
    except Exception:
        pass
    try:
        if hasattr(gui_instance, "disk_timer") and gui_instance.disk_timer.isActive():
            gui_instance.disk_timer.stop()
    except Exception:
        pass
    try:
        if hasattr(gui_instance, "_constants_poll_timer") and gui_instance._constants_poll_timer.isActive():
            gui_instance._constants_poll_timer.stop()
    except Exception:
        pass

    stop_orphan_vlc()
    from src.utils import close_all_ssh
    close_all_ssh()
    try:
        _status_executor.shutdown(wait=False)
    except Exception:
        pass
    logging.shutdown()


def is_device_reachable(ip):
    result = subprocess.run(["ping", "-c", "1", "-W", "1", ip], capture_output=True)
    if result.returncode != 0:
        smart_print(f"{ip} is not pingable", sp_logger=logger, level="debug")
        return False
    return True


def fetch_status(uid):
    # can be RECORDING, STOPPED, OFFLINE
    smart_print(f"Fetching status for UID: {uid}", sp_logger=logger, level="debug")
    ip = get_ip_from_uid(uid, logger=logger)
    smart_print(f"IP for UID {uid}: {ip}", sp_logger=logger, level="debug")
    if ip is None:
        return "OFFLINE"

    if not is_device_reachable(ip):
        smart_print(f"Device {ip} is not reachable", sp_logger=logger, level="info")
        return "OFFLINE"

    smart_print(f"Device {ip} is reachable, checking systemctl status", sp_logger=logger, level="debug")
    success, output = run_remote_command("systemctl is-active video-record.service", hostname=ip, port=DOME_SSH_PORT, username=DOME_USER, logger=logger, connection_timeout=10, sudo=True, wait_until_done=True)
    smart_print(f"systemctl command result - success: {success}, output: '{output}'", sp_logger=logger, level="debug")

    if output and "inactive" in output:
        return "STOPPED"
    elif output and "active" in output:
        return "RECORDING"
    elif output and "failed" in output:
        return "VIDEO_RECORD_FAILED - reboot DOME"
    else:
        return "OFFLINE"


def show_latest_video(uid):
    path = f"{VIDEOS_DIR}/raw/{uid}/recent_file.txt"
    try:
        if not os.path.exists(path):
            smart_print(f"Recent file not found for UID: {uid}", sp_logger=logger, level="error")
            return False

        with open(path, "r") as f:
            latest_video_name = f.read().rstrip('\n')
            print(f"latest={latest_video_name}")
        smart_print(f"Showing latest video: {latest_video_name}", sp_logger=logger, level="info")
        if os.path.exists(f"{VIDEOS_DIR}/raw/{uid}/{latest_video_name}"):
            path_to_play = f"{VIDEOS_DIR}/raw/{uid}/{latest_video_name}"
        elif os.path.exists(f"{VIDEOS_DIR}/used_raw_videos/{uid}/{latest_video_name}"):
            path_to_play = f"{VIDEOS_DIR}/used_raw_videos/{uid}/{latest_video_name}"
        elif os.path.exists(f"{VIDEOS_DIR}/quarantine/{uid}/{latest_video_name}"):
            path_to_play = f"{VIDEOS_DIR}/quarantine/{uid}/{latest_video_name}"
        else:
            smart_print(f"Latest video {latest_video_name} not found in raw, used_raw_videos, or quarantine folders!!!", sp_logger=logger, level="error")
            return False
        _vlc_processes[:] = [p for p in _vlc_processes if p.poll() is None]
        proc = subprocess.Popen(
            ["vlc", "--play-and-exit", "--no-keyboard-events", "--no-mouse-events", "--quiet", path_to_play],
            stdout=subprocess.DEVNULL,
        )
        _vlc_processes.append(proc)
        return True
    except Exception as e:
        smart_print(f"Error in show_latest_video: {e}", sp_logger=logger, level="error")
        return False

class StyledComboBox(QComboBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setPen(QColor("#5A9B91"))
        font = painter.font()
        font.setPixelSize(16)
        painter.setFont(font)
        arrow_rect = self.rect().adjusted(self.width() - 32, 5, 0, 0)
        painter.drawText(arrow_rect, Qt.AlignCenter, "⏷")
        painter.end()


class NoSelectBackgroundDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        if index.column() == 1:  # column 2
            option.state &= ~QStyle.State_Selected
            option.state &= ~QStyle.State_MouseOver
            option.state &= ~QStyle.State_HasFocus
        super().paint(painter, option, index)


class AddDeviceDialog(QDialog):
    device_added = pyqtSignal()
    output_updated = pyqtSignal(str)
    setup_succeeded = pyqtSignal()
    setup_failed = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Add New Devices")
        self.setFixedSize(480, 390)
        self.output_updated.connect(self.append_output)
        self.setup_succeeded.connect(self._on_setup_succeeded)
        self.setup_failed.connect(self._on_setup_failed)
        self.init_ui()

    def init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(20)

        # ===============================================

        uid_label = QLabel("DOME UIDs (one per line):")
        uid_label.setStyleSheet("font-weight: bold; font-size: 12px;")
        self.uid_text = QPlainTextEdit()
        self.uid_text.setPlaceholderText("a1b2c3d4\ne5f6a7b8")
        self.uid_text.setFixedHeight(100)
        self.uid_text.installEventFilter(self)

        uid_group = QVBoxLayout()
        uid_group.setSpacing(8)
        uid_group.addWidget(uid_label)
        uid_group.addWidget(self.uid_text)

        # ===============================================

        output_label = QLabel("Output:")
        output_label.setStyleSheet("font-weight: bold; font-size: 12px;")
        self.output_text = QTextEdit()
        self.output_text.setReadOnly(True)
        self.output_text.setStyleSheet("background-color: #f5f5f5; font-family: monospace; font-size: 12px;")
        self.output_text.setFixedHeight(130)

        output_group = QVBoxLayout()
        output_group.setSpacing(8)
        output_group.addWidget(output_label)
        output_group.addWidget(self.output_text)

        # ===============================================
        
        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)
        self.add_btn = QPushButton("+  Add")
        self.add_btn.setFixedHeight(BTN_H_MD)
        self.add_btn.setStyleSheet(STYLE_BUTTON_START)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setFixedHeight(BTN_H_MD)
        self.cancel_btn.setStyleSheet(STYLE_BUTTON_STOP)
        btn_row.addStretch()
        btn_row.addWidget(self.add_btn)
        btn_row.addWidget(self.cancel_btn)

        layout.addLayout(uid_group)
        layout.addLayout(output_group)
        layout.addLayout(btn_row)

        self.add_btn.clicked.connect(self.on_add)
        self.cancel_btn.clicked.connect(self.reject)

    def eventFilter(self, obj, event):
        if obj is self.uid_text and event.type() == QEvent.KeyPress:
            if event.key() == Qt.Key_Tab:
                return True
            text = event.text()
            if text and text.isprintable() and not (event.modifiers() & Qt.ControlModifier):
                if event.key() not in (Qt.Key_Return, Qt.Key_Enter):
                    # only allow hex chars (0123456789abcdefABCDEF)
                    if text not in '0123456789abcdefABCDEF':
                        return True

                    # limit to 8 chars per line
                    if len(self.uid_text.textCursor().block().text()) >= 8:
                        return True
        return super().eventFilter(obj, event)

    def reject(self):
        if not self.add_btn.isEnabled():
            return
        super().reject()

    def closeEvent(self, event):
        if not self.add_btn.isEnabled():
            event.ignore()
            return
        super().closeEvent(event)

    def append_output(self, text):
        self.output_text.append(text)
        scrollbar = self.output_text.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())

    def on_add(self):
        uids = [line.strip() for line in self.uid_text.toPlainText().split('\n') if line.strip()]

        if not uids:
            QMessageBox.warning(self, "No DOME UIDs", "Please enter at least one DOME UID.")
            return

        self.add_btn.setEnabled(False)
        self.add_btn.setStyleSheet(STYLE_BUTTON_DISABLED)
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.setStyleSheet(STYLE_BUTTON_DISABLED)
        self.uid_text.setEnabled(False)
        self.output_text.clear()

        script_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "setup_domes_batch.sh")
        cmd = ["bash", script_path] + uids

        def run_setup():
            succeeded = False
            try:
                self.output_updated.emit(f"Setting up {len(uids)} device(s)...\n")
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1
                )

                failed_uids = []
                for line in proc.stdout:
                    self.output_updated.emit(line.rstrip('\n'))
                    if line.startswith('>>> ERROR: '):
                        failed_uids.append(line.strip().split(' ')[2])

                proc.wait()
                if proc.returncode == 0:
                    succeeded = True
                    self.device_added.emit()
                    self.setup_succeeded.emit()
                else:
                    self._failed_uids = failed_uids
                    self.setup_failed.emit("Some devices failed. Check the output.")
            except Exception as e:
                self.setup_failed.emit(f"Unexpected error: {e}")
            finally:
                if not succeeded:
                    self.add_btn.setEnabled(True)
                    self.add_btn.setStyleSheet(STYLE_BUTTON_START)
                    self.cancel_btn.setEnabled(True)
                    self.cancel_btn.setStyleSheet(STYLE_BUTTON_STOP)
                    self.uid_text.setEnabled(True)

        threading.Thread(target=run_setup, daemon=True).start()

    def _on_setup_succeeded(self):
        QMessageBox.information(self, "Success", "All devices added successfully.")
        self.accept()

    def _on_setup_failed(self, message):
        failed = getattr(self, '_failed_uids', [])
        if failed:
            self.uid_text.setPlainText('\n'.join(failed))
        QMessageBox.warning(self, "Failed", message)


class SettingsDialog(QDialog):
    value_fetched = pyqtSignal(int)
    fetch_failed = pyqtSignal(str)
    save_finished = pyqtSignal(bool, str)

    def __init__(self, uid, parent=None):
        super().__init__(parent)
        self.uid = uid
        self._loading = True
        self.current_value = 470
        self._spinner_frames = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
        self._spinner_index = 0
        self._spinner_timer = QTimer()
        self._spinner_timer.timeout.connect(self._advance_spinner)
        self.setWindowTitle("Settings")
        self.setFixedSize(500, 200)
        self.init_ui()
        self.value_fetched.connect(self.on_value_fetched)
        self.fetch_failed.connect(self.on_fetch_failed)
        self.save_finished.connect(self.on_save_finished)
        self.fetch_exposure_value()

    def init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(8)

        label = QLabel("Exposure:")
        label.setStyleSheet("font-weight: bold; font-size: 12px;")

        self.slider = QSlider(Qt.Horizontal)
        self.slider.setRange(1, 1000)
        self.slider.setValue(self.current_value)

        self.input_text = QLineEdit()
        self.input_text.setFixedWidth(80)
        self.input_text.setAlignment(Qt.AlignRight)
        self.input_text.setValidator(QIntValidator(1, 1000))
        self.input_text.setFixedHeight(32)

        slider_row = QHBoxLayout()
        slider_row.setSpacing(12)
        slider_row.addWidget(self.slider, 1)
        slider_row.addWidget(self.input_text)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)
        self.save_btn = QPushButton("Save")
        self.save_btn.setFixedHeight(BTN_H_MD)
        self.save_btn.setStyleSheet(STYLE_BUTTON_START)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setFixedHeight(BTN_H_MD)
        self.cancel_btn.setStyleSheet(STYLE_BUTTON_STOP)
        btn_row.addStretch()
        btn_row.addWidget(self.save_btn)
        btn_row.addWidget(self.cancel_btn)

        layout.addWidget(label)
        layout.addLayout(slider_row)

        self.fetch_label = QLabel()
        self.fetch_label.setAlignment(Qt.AlignCenter)
        self.fetch_label.setStyleSheet("color: #888; font-size: 12px;")
        self.fetch_label.hide()
        layout.addWidget(self.fetch_label)

        layout.addStretch()
        layout.addLayout(btn_row)

        self.slider.valueChanged.connect(self.on_slider_changed)
        self.input_text.textChanged.connect(self.on_text_changed)
        self.save_btn.clicked.connect(self.accept)
        self.cancel_btn.clicked.connect(self.reject)

    def reject(self):
        if self._loading:
            return
        super().reject()

    def closeEvent(self, event):
        if self._loading:
            event.ignore()
            return
        super().closeEvent(event)

    def fetch_exposure_value(self):
        self.input_text.setText("")
        self.input_text.setEnabled(False)
        self.slider.setEnabled(False)
        self.save_btn.setEnabled(False)
        self.save_btn.setStyleSheet(STYLE_BUTTON_DISABLED)
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.setStyleSheet(STYLE_BUTTON_DISABLED)
        self._spinner_index = 0
        self.fetch_label.setText(f"{self._spinner_frames[0]}  Fetching exposure value...")
        self.fetch_label.show()
        self._spinner_timer.start(100)
        threading.Thread(target=self._fetch_value_thread, daemon=True).start()

    def _advance_spinner(self):
        self._spinner_index = (self._spinner_index + 1) % len(self._spinner_frames)
        self.fetch_label.setText(f"{self._spinner_frames[self._spinner_index]}  Fetching exposure value...")

    def _fetch_value_thread(self):
        try:
            ip = get_ip_from_uid(self.uid, logger=logger)
            if ip:
                success, output = run_remote_command(
                    "cat ~/exposure.txt",
                    hostname=ip, port=DOME_SSH_PORT, username=DOME_USER,
                    logger=logger, connection_timeout=10
                )
                if success and output:
                    value = int(output.strip())
                    value = max(1, min(1000, value))
                    self.value_fetched.emit(value)
                    return
        except Exception as e:
            smart_print(f"Error fetching exposure for {self.uid}: {e}", sp_logger=logger, level="error")
        self.fetch_failed.emit("Device is offline or unreachable")

    def on_value_fetched(self, value):
        self._spinner_timer.stop()
        self.fetch_label.hide()
        self._loading = False
        self.current_value = value
        self.slider.setEnabled(True)
        self.slider.setValue(value)
        self.input_text.setEnabled(True)
        self.input_text.setText(str(value))
        self.sync_slider_to_text(value)
        self.save_btn.setEnabled(True)
        self.save_btn.setStyleSheet(STYLE_BUTTON_START)
        self.cancel_btn.setEnabled(True)
        self.cancel_btn.setStyleSheet(STYLE_BUTTON_STOP)

    def on_fetch_failed(self, message):
        self._spinner_timer.stop()
        self.fetch_label.hide()
        QMessageBox.warning(self, "Error", message)
        super().reject()

    def accept(self):
        self._loading = True
        self.save_btn.setEnabled(False)
        self.save_btn.setStyleSheet(STYLE_BUTTON_DISABLED)
        self.save_btn.setText("Saving...")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.setStyleSheet(STYLE_BUTTON_DISABLED)
        self.slider.setEnabled(False)
        self.input_text.setEnabled(False)
        threading.Thread(target=self._save_value_thread, daemon=True).start()

    def _save_value_thread(self):
        try:
            ip = get_ip_from_uid(self.uid, logger=logger)
            if ip:
                success, output = run_remote_command(
                    f"echo '{self.current_value}' > ~/exposure.txt && v4l2-ctl -d /dev/video0 -c 'exposure_time_absolute={self.current_value}' > /dev/null 2>&1",
                    hostname=ip, port=DOME_SSH_PORT, username=DOME_USER,
                    logger=logger, connection_timeout=10
                )
                self.save_finished.emit(success, "Saved" if success else "Failed to save exposure value")
            else:
                self.save_finished.emit(False, "Device not reachable")
        except Exception as e:
            smart_print(f"Error saving exposure for {self.uid}: {e}", sp_logger=logger, level="error")
            self.save_finished.emit(False, f"Error: {e}")

    def on_save_finished(self, success, message):
        if success:
            super().accept()
        else:
            QMessageBox.warning(self, "Error", message)
            self._loading = False
            self.save_btn.setEnabled(True)
            self.save_btn.setStyleSheet(STYLE_BUTTON_START)
            self.save_btn.setText("Save")
            self.cancel_btn.setEnabled(True)
            self.cancel_btn.setStyleSheet(STYLE_BUTTON_STOP)
            self.slider.setEnabled(True)
            self.input_text.setEnabled(True)

    def sync_slider_to_text(self, value):
        self.input_text.blockSignals(True)
        self.input_text.setText(str(value))
        self.input_text.blockSignals(False)

    def on_slider_changed(self, value):
        self.current_value = value
        self.sync_slider_to_text(value)

    def on_text_changed(self):
        text = self.input_text.text()
        if text:
            value = max(1, min(1000, int(text)))
            self.current_value = value
            self.slider.blockSignals(True)
            self.slider.setValue(value)
            self.slider.blockSignals(False)
            self.sync_slider_to_text(value)


class VideoControlGUI(QWidget):
    status_updated = pyqtSignal(str)
    all_device_status_updated = pyqtSignal(str, str)  # uid, status
    action_label_updated = pyqtSignal(str)
    refresh_all_requested = pyqtSignal()  # safe cross-thread trigger for update_all_statuses
    start_all_done = pyqtSignal()
    stop_all_done = pyqtSignal()
    start_done = pyqtSignal()
    stop_done = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Olden DOME Video Control")
        self.setFixedSize(1000, 444)
        self.last_update_status_time = time.time()
        self.status_lock = threading.Lock()
        self.status_mappings = {}
        self.last_valid_mappings = get_uid_mappings(VIDEOS_DIR)
        self._refresh_in_progress = False
        self._status_fetch_in_progress = False
        self._phase3_alert_box = None
        self._cable_swap_alert_box = None
        self._cable_swap_was_showed = False
        self._all_fetch_pending = set()
        self._spinner_frames = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
        self._spinner_index = 0
        self._spinner_timer = QTimer()
        self._spinner_timer.timeout.connect(self._advance_fetch_spinner)
        self._spinner_timer.start(100)
        self.setup_constants_file_watcher()
        self.init_dirs()
        self.init_ui()
        self.status_updated.connect(self.on_status_updated)
        self.all_device_status_updated.connect(self.on_single_device_status_updated)
        self.action_label_updated.connect(self.action_label.setText)
        self.refresh_all_requested.connect(self.update_all_statuses)
        self.start_all_done.connect(self._on_start_all_done, Qt.QueuedConnection)
        self.stop_all_done.connect(self._on_stop_all_done, Qt.QueuedConnection)
        self.start_done.connect(self._on_start_done, Qt.QueuedConnection)
        self.stop_done.connect(self._on_stop_done, Qt.QueuedConnection)
        self.setup_status_timer()
        self._update_window_title()
        self.update_disk_usage()
        self.check_cable_swap_alert()

    def init_dirs(self):
        self.dirs = {}
        for uid in self.last_valid_mappings:
            self.dirs[uid] = f"{VIDEOS_DIR}/raw/{uid}"
            os.makedirs(self.dirs[uid], exist_ok=True)
            self.status_mappings[uid] = "OFFLINE"

    def setup_status_timer(self):
        self.status_timer = QTimer()
        self.status_timer.timeout.connect(self.update_all_statuses)
        self.status_timer.start(STATUS_TIMER_INTERVAL)
        smart_print(f"Status timer started with interval: {STATUS_TIMER_INTERVAL}ms", sp_logger=logger, level="info")
        self.disk_timer = QTimer()
        self.disk_timer.timeout.connect(self.update_disk_usage)
        self.disk_timer.timeout.connect(self.check_cable_swap_alert)
        self.disk_timer.start(DISK_REFRESH_INTERVAL)

    def reset_status_timer(self):
        if not hasattr(self, "status_timer"):
            return
        self.status_timer.stop()
        self.status_timer.start(STATUS_TIMER_INTERVAL)
        smart_print(f"Status timer restarted. Active: {self.status_timer.isActive()})", sp_logger=logger, level="debug")

    def check_cable_swap_alert(self):
        if os.path.exists(CABLE_SWAP_ALERT_FILE):
            os.remove(CABLE_SWAP_ALERT_FILE)
            if self._cable_swap_alert_box is None and not self._cable_swap_was_showed:
                box = QMessageBox(self)
                box.setWindowTitle("Network Cable Swap Detected")
                box.setIcon(QMessageBox.Warning)
                box.setText("Network cable swap was detected. Please check the cable connections.")
                box.setStandardButtons(QMessageBox.Ok)
                box.finished.connect(lambda _: setattr(self, '_cable_swap_alert_box', None))
                self._cable_swap_alert_box = box
                box.show()
                self._cable_swap_was_showed = True
        else:
            self._cable_swap_was_showed = False
            if self._cable_swap_alert_box is not None and self._cable_swap_alert_box.isVisible():
                self._cable_swap_alert_box.accept()


    def update_disk_usage(self):
        try:
            used_gb, total_gb, pct = get_disk_usage(VIDEOS_DIR)
        except Exception:
            return
        self.disk_label.setText(f"{used_gb:.1f} GB / {total_gb:.1f} GB")
        self.disk_bar.setValue(pct)
        self.disk_pct_label.setText(f"({pct}%)")
        if pct >= 90:
            color = "#F44336"
        elif pct >= 80:
            color = "#FF9800"
        else:
            color = "#4CAF50"

        self.disk_bar.setStyleSheet(
            "QProgressBar { border: 1px solid #ccc; border-radius: 4px; background: #f0f0f0; }"
            f"QProgressBar::chunk {{ border-radius: 4px; background-color: {color}; }}"
        )

        if os.path.exists(PHASE3_ALERT_FILE):
            os.remove(PHASE3_ALERT_FILE)
            if pct > 90:
                msg = "Storage space is almost full. Video uploads have been temporarily paused on all domes. Free up storage space to resume uploads."
                if self._phase3_alert_box is not None and self._phase3_alert_box.isVisible():
                    self._phase3_alert_box.setText(msg)
                else:
                    box = QMessageBox(QMessageBox.Warning, "Storage Almost Full", msg, QMessageBox.Ok, self)
                    box.finished.connect(lambda: setattr(self, "_phase3_alert_box", None))
                    self._phase3_alert_box = box
                    box.open()

        if pct <= 90 and self._phase3_alert_box is not None and self._phase3_alert_box.isVisible():
            self._phase3_alert_box.accept()

        desired_interval = DISK_REFRESH_INTERVAL_HIGH if pct >= 90 else DISK_REFRESH_INTERVAL
        if self.disk_timer.interval() != desired_interval:
            self.disk_timer.setInterval(desired_interval)

    def setup_constants_file_watcher(self):
        self.file_watcher = QFileSystemWatcher()
        self.file_watcher.addPath(CONSTANTS_PATH)
        self.file_watcher.fileChanged.connect(self.refresh_device_list)
        self._constants_last_mtime = os.path.getmtime(CONSTANTS_PATH) if os.path.exists(CONSTANTS_PATH) else 0
        self._constants_poll_timer = QTimer()
        self._constants_poll_timer.timeout.connect(self._poll_constants_file)
        self._constants_poll_timer.start(2000)
        smart_print(f"File watcher started for: {CONSTANTS_PATH}", sp_logger=logger, level="info")

    def _poll_constants_file(self):
        try:
            mtime = os.path.getmtime(CONSTANTS_PATH)
        except OSError:
            return
        if mtime != self._constants_last_mtime:
            self._constants_last_mtime = mtime
            self.refresh_device_list()

    def refresh_device_list(self):
        self.file_watcher.addPath(CONSTANTS_PATH)
        if os.path.exists(CONSTANTS_PATH):
            self._constants_last_mtime = os.path.getmtime(CONSTANTS_PATH)

        if not os.path.exists(CONSTANTS_PATH):
            return

        if self._refresh_in_progress:
            return

        self._refresh_in_progress = True

        try:
            # Verification 1: File exists
            if not os.path.exists(CONSTANTS_PATH):
                smart_print("Constants file deleted, keeping previous list", sp_logger=logger, level="warning")
                return

            # Verification 2: Syntax check (try loading)
            try:
                # reimport the constants.py
                import src.constants
                importlib.reload(src.constants)
                new_mappings = src.constants.UID_TO_HOSTNAME_MAPPINGS
            except SyntaxError as e:
                smart_print(f"Constants syntax error: {e}", sp_logger=logger, level="error")
                new_mappings = self.last_valid_mappings
            except Exception as e:
                smart_print(f"Constants load error: {e}", sp_logger=logger, level="error")
                new_mappings = self.last_valid_mappings

            # Verification 3: Structure check (must be dict)
            if not isinstance(new_mappings, dict):
                smart_print("Invalid format: not a dict", sp_logger=logger, level="warning")
                new_mappings = self.last_valid_mappings

            # Verification 4: Data validation (keys/values must be strings)
            if new_mappings:
                for k, v in new_mappings.items():
                    if not isinstance(k, str) or not isinstance(v, str):
                        smart_print("Invalid format: non-string key/value", sp_logger=logger, level="warning")
                        new_mappings = self.last_valid_mappings
                        break

            # Update dropdown
            current_uid = self.uid_dropdown.currentText()

            self.uid_dropdown.blockSignals(True)
            self.uid_dropdown.clear()

            if not new_mappings:
                self.last_valid_mappings = {}
                self.status_label.setText("● None")
                self.status_label.setStyleSheet(STYLE_LABEL_DEFAULT)
                self.uid_dropdown.blockSignals(False)
                self.on_status_updated("None")
                self._update_window_title()
                self.populate_status_table()
                return

            self.uid_dropdown.addItems(new_mappings.keys())

            for uid in new_mappings:
                if uid not in self.dirs:
                    self.dirs[uid] = f"{VIDEOS_DIR}/raw/{uid}"
                    os.makedirs(self.dirs[uid], exist_ok=True)
                    self.status_mappings[uid] = "OFFLINE"

            added_uids = set(new_mappings) - set(self.last_valid_mappings)
            self.last_valid_mappings = new_mappings

            if current_uid in new_mappings:
                self.uid_dropdown.setCurrentText(current_uid)
            elif new_mappings:
                self.uid_dropdown.setCurrentIndex(0)
                self.update_uid_label()

            self._update_window_title()
            self.populate_status_table()
            if added_uids:
                self.update_all_statuses(added_uids)
            smart_print(f"Device list refreshed with {len(new_mappings)} devices ({len(added_uids)} new)", sp_logger=logger, level="debug")

        except Exception as e:
            smart_print(f"Error refreshing device list: {e}", sp_logger=logger, level="error")
        finally:
            self.uid_dropdown.blockSignals(False)
            self._refresh_in_progress = False

    def init_ui(self):
        # --- Dropdown row with add button ---
        self.uid_dropdown = StyledComboBox()
        self.uid_dropdown.addItems(self.last_valid_mappings.keys())
        self.uid_dropdown.setCurrentIndex(0)
        self.uid_dropdown.setStyleSheet(STYLE_DROPDOWN)
        self.uid_dropdown.setFixedHeight(DROP_H)

        self.add_device_btn = QPushButton("+")
        self.add_device_btn.setFixedSize(DROP_H, DROP_H)
        self.add_device_btn.setStyleSheet(STYLE_BUTTON_ADD)
        self.add_device_btn.setToolTip("Add new devices")

        dropdown_row = QHBoxLayout()
        dropdown_row.addWidget(self.uid_dropdown)
        dropdown_row.addWidget(self.add_device_btn)
        dropdown_row.setSpacing(10)

        # --- Status row ---
        self.status_label = QLabel("● None")
        self.status_label.setStyleSheet(STYLE_LABEL_DEFAULT)
        self.status_label.setFixedHeight(BTN_H_SM)
        self.status_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        self.last_updated_label = QLabel("Last updated: —")
        self.last_updated_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.last_updated_label.setStyleSheet("color: #777; font-size: 12px;")

        self.refresh_btn = QPushButton("↻")
        self.refresh_btn.setFixedSize(BTN_H_SM, BTN_H_SM)
        self.refresh_btn.setStyleSheet(STYLE_BUTTON_REFRESH)
        self.refresh_btn.setToolTip("Refresh status of selected device now")
        self.refresh_btn.clicked.connect(self.update_status)

        # --- Selected device buttons ---
        self.start_btn = QPushButton("●  Start")
        self.stop_btn = QPushButton("■  Stop")
        self.preview_btn = QPushButton("▶  Preview Video")
        self.settings_btn = QPushButton("⚙  Settings")
        for btn in (self.start_btn, self.stop_btn, self.preview_btn, self.settings_btn):
            btn.setFixedHeight(BTN_H)
        self.start_btn.setStyleSheet(STYLE_BUTTON_START)
        self.stop_btn.setStyleSheet(STYLE_BUTTON_STOP)
        self.preview_btn.setStyleSheet(STYLE_BUTTON_PREVIEW)
        self.settings_btn.setStyleSheet(STYLE_BUTTON_SETTINGS)
        self.start_btn.setToolTip("Start recording on the selected device")
        self.stop_btn.setToolTip("Stop recording on the selected device")
        self.preview_btn.setToolTip("Open the latest recorded video in VLC")
        self.settings_btn.setToolTip("Edit DOME configuration")

        # --- All devices buttons ---
        self.start_all_btn = QPushButton("●  Start All")
        self.stop_all_btn = QPushButton("■  Stop All")
        for btn in (self.start_all_btn, self.stop_all_btn):
            btn.setFixedHeight(BTN_H)
        self.start_all_btn.setStyleSheet(STYLE_BUTTON_START)
        self.stop_all_btn.setStyleSheet(STYLE_BUTTON_STOP)
        self.start_all_btn.setToolTip("Start recording on every device in the list")
        self.stop_all_btn.setToolTip("Stop recording on all devices — you will be asked to confirm")

        # --- Status table ---
        self.status_table = QTableWidget(0, 2)
        self.status_table.setHorizontalHeaderLabels(["Device", "Status"])
        self.status_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.status_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.status_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.status_table.setSelectionMode(QTableWidget.SingleSelection)
        self.status_table.verticalHeader().setVisible(False)
        self.status_table.verticalHeader().setDefaultSectionSize(38)
        self.status_table.setShowGrid(False)
        self.status_table.setAlternatingRowColors(False)
        self.status_table.setStyleSheet(STYLE_TABLE)
        self.status_table.setItemDelegate(NoSelectBackgroundDelegate())

        self.refresh_all_btn = QPushButton("↻  Refresh All")
        self.refresh_all_btn.setFixedHeight(BTN_H_SM)
        self.refresh_all_btn.setStyleSheet(STYLE_BUTTON_REFRESH)
        self.refresh_all_btn.setToolTip("Refresh status of every device now")
        self.refresh_all_btn.clicked.connect(lambda: self.update_all_statuses())

        self.open_videos_btn = QPushButton(self.style().standardIcon(QStyle.SP_DirOpenIcon), "  Videos")
        self.open_videos_btn.setFixedHeight(BTN_H_SM)
        self.open_videos_btn.setStyleSheet(STYLE_BUTTON_REFRESH)
        self.open_videos_btn.setToolTip(f"Open videos directory\n{VIDEOS_DIR}")

        # --- Action label (status bar) ---
        self.action_label = QLabel("Last action: —")
        self.action_label.setStyleSheet("color: #555; font-size: 13px;")

        # --- Disk usage row ---
        self.disk_title_label = QLabel("Storage")
        self.disk_title_label.setStyleSheet("font-size: 12px; font-weight: bold; color: #666666;")
        self.disk_label = QLabel("— GB / — GB")
        self.disk_label.setStyleSheet("font-size: 13px; color: #333;")
        self.disk_bar = QProgressBar()
        self.disk_bar.setRange(0, 100)
        self.disk_bar.setValue(0)
        self.disk_bar.setTextVisible(False)
        self.disk_bar.setFixedHeight(16)
        self.disk_bar.setFixedWidth(180)
        self.disk_bar.setStyleSheet(
            "QProgressBar { border: 1px solid #ccc; border-radius: 4px; background: #f0f0f0; }"
            "QProgressBar::chunk { border-radius: 4px; background-color: #8FBCAF; }"
        )
        self.disk_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.disk_pct_label = QLabel("—%")
        self.disk_pct_label.setStyleSheet("font-size: 13px; font-weight: bold; color: #555;")
        self.disk_pct_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)

        # --- Layouts ---

        # Device group box
        status_row = QHBoxLayout()
        status_row.addWidget(self.status_label, 1)
        status_row.addWidget(self.last_updated_label, 1)
        status_row.addWidget(self.refresh_btn)

        GRP_MARGINS = (10, 6, 10, 10)  # left, top, right, bottom — same for every group box

        device_inner = QVBoxLayout()
        device_inner.addLayout(dropdown_row)
        device_inner.addLayout(status_row)
        device_inner.setSpacing(8)
        device_inner.setContentsMargins(*GRP_MARGINS)

        device_group = QGroupBox("Device")
        device_group.setLayout(device_inner)
        device_group.setStyleSheet(STYLE_GROUPBOX)
        device_group.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        # Selected device group box
        start_stop_row = QHBoxLayout()
        start_stop_row.addWidget(self.start_btn, 1)
        start_stop_row.addWidget(self.stop_btn, 1)
        start_stop_row.setSpacing(8)

        selected_inner = QVBoxLayout()
        selected_inner.addLayout(start_stop_row)
        preview_row = QHBoxLayout()
        preview_row.addWidget(self.preview_btn, 1)
        preview_row.addWidget(self.settings_btn)
        preview_row.setSpacing(8)
        selected_inner.addLayout(preview_row)
        selected_inner.setSpacing(8)
        selected_inner.setContentsMargins(*GRP_MARGINS)

        selected_group = QGroupBox("Selected Device")
        selected_group.setLayout(selected_inner)
        selected_group.setStyleSheet(STYLE_GROUPBOX)
        selected_group.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        # All devices group box
        all_row = QHBoxLayout()
        all_row.addWidget(self.start_all_btn, 1)
        all_row.addWidget(self.stop_all_btn, 1)
        all_row.setSpacing(8)

        all_inner = QVBoxLayout()
        all_inner.addLayout(all_row)
        all_inner.setContentsMargins(*GRP_MARGINS)

        all_group = QGroupBox("All Devices")
        all_group.setLayout(all_inner)
        all_group.setStyleSheet(STYLE_GROUPBOX)
        all_group.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        # Left panel
        left_layout = QVBoxLayout()
        left_layout.addWidget(device_group)
        left_layout.addWidget(selected_group)
        left_layout.addWidget(all_group)
        left_layout.setSpacing(10)
        left_layout.setContentsMargins(0, 0, 0, 0)

        # Right panel — all device status
        table_inner = QVBoxLayout()
        table_inner.addWidget(self.status_table)

        table_btn_row = QHBoxLayout()
        table_btn_row.setSpacing(8)
        table_btn_row.addWidget(self.refresh_all_btn, 1)
        table_btn_row.addWidget(self.open_videos_btn)
        table_inner.addLayout(table_btn_row)

        table_inner.setSpacing(8)
        table_inner.setContentsMargins(*GRP_MARGINS)

        status_group = QGroupBox("All Device Status")
        status_group.setLayout(table_inner)
        status_group.setStyleSheet(STYLE_GROUPBOX)
        status_group.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

        # Left panel wrapper — Fixed policy so sizeHint() drives the column height
        left_container = QWidget()
        left_container.setLayout(left_layout)
        left_container.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        # Cap right panel to left panel's natural height (sizeHint is accurate
        # before show() because all left children have fixed heights)
        status_group.setMaximumHeight(left_container.sizeHint().height())

        # Content layout (left + right side by side)
        content_layout = QHBoxLayout()
        content_layout.addWidget(left_container, 1)
        content_layout.addWidget(status_group, 1)
        content_layout.setSpacing(15)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setAlignment(Qt.AlignTop)

        # Disk usage row layout
        disk_row = QHBoxLayout()
        disk_row.setSpacing(10)
        disk_row.setContentsMargins(0, 0, 0, 0)

        disk_row.addStretch()
        disk_row.addWidget(self.disk_label)
        disk_row.addSpacing(8)
        disk_row.addWidget(self.disk_pct_label)
        disk_row.addSpacing(10)
        disk_row.addWidget(self.disk_bar)

        disk_row_container = QWidget()
        disk_row.setSpacing(0)
        disk_row.setContentsMargins(0, 0, 0, 0)
        disk_row_container.setLayout(disk_row)
        disk_row_container.setToolTip("Disk Usage")

        status_bar_layout = QHBoxLayout()
        status_bar_layout.setContentsMargins(0, 10, 0, 4)
        status_bar_layout.setSpacing(0)
        status_bar_layout.addWidget(self.action_label)
        status_bar_layout.addStretch()
        status_bar_layout.addWidget(disk_row_container)

        # Disk row container — border-top matches action_label style
        status_bar_container = QWidget()
        status_bar_container.setObjectName("statusBarContainer")
        status_bar_container.setLayout(status_bar_layout)
        status_bar_container.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        status_bar_container.setStyleSheet("QWidget#statusBarContainer { border-top: 1px solid #ccc; }")

        # Main layout
        main_layout = QVBoxLayout()
        main_layout.addLayout(content_layout)
        main_layout.addWidget(status_bar_container)
        main_layout.setContentsMargins(12, 10, 12, 6)
        main_layout.setSpacing(4)
        self.setLayout(main_layout)

        # --- Signals ---
        self.uid_dropdown.currentTextChanged.connect(self.update_uid_label)
        self.start_btn.clicked.connect(self._start)
        self.stop_btn.clicked.connect(self._stop)
        self.start_all_btn.clicked.connect(self._start_all)
        self.stop_all_btn.clicked.connect(self._confirm_stop_all)
        self.preview_btn.clicked.connect(self.handle_preview)
        self.settings_btn.clicked.connect(self.open_settings_dialog)
        self.add_device_btn.clicked.connect(self.open_add_device_dialog)
        self.open_videos_btn.clicked.connect(self.open_videos_directory)

        # Populate table and trigger initial status fetch
        self.populate_status_table()
        self.update_uid_label()
        self.update_all_statuses()

    def _update_window_title(self):
        # count = len(self.last_valid_mappings)
        self.setWindowTitle(f"Olden DOME Video Control")

    def populate_status_table(self):
        mappings = self.last_valid_mappings
        self.status_table.setRowCount(len(mappings))
        for row, uid in enumerate(mappings.keys()):
            uid_item = QTableWidgetItem(uid)
            uid_item.setTextAlignment(Qt.AlignCenter)
            self.status_table.setItem(row, 0, uid_item)
            self._set_table_row_status(row, uid, self.status_mappings.get(uid, "OFFLINE"))

    def _set_table_row_status(self, row, uid, status):
        display = status if len(status) <= 28 else status[:26] + "…"
        
        if status == "RECORDING":
            text = f"●  {display}" 
        elif status == "STOPPED": 
            text = f"■  {display}" 
        else:
            text = f"{display}" 
        
        item = QTableWidgetItem(text)
        item.setTextAlignment(Qt.AlignCenter)
        item.setBackground(QColor(STATUS_TABLE_COLORS.get(status, "#E0E0E0")))
        item.setForeground(QColor(STATUS_TABLE_FG.get(status, "#1a1a1a")))
        self.status_table.setItem(row, 1, item)
        self.status_mappings[uid] = status

    def update_all_statuses(self, uids=None):
        uids = list(uids) if uids is not None else list(self.last_valid_mappings.keys())
        if not uids:
            return
        self._all_fetch_pending.update(uids)
        self.refresh_all_btn.setEnabled(False)
        self.refresh_btn.setEnabled(False)

        for uid in uids:
            # Mark row as fetching immediately
            for row in range(self.status_table.rowCount()):
                if self.status_table.item(row, 0) and self.status_table.item(row, 0).text() == uid:
                    item = QTableWidgetItem(f"{self._spinner_frames[0]} Fetching…")
                    item.setTextAlignment(Qt.AlignCenter)
                    item.setBackground(QColor("#B0BEC5"))
                    item.setForeground(QColor("#37474F"))
                    self.status_table.setItem(row, 1, item)
                    break

            def fetch(u=uid):
                try:
                    status = fetch_status(u)
                except Exception as e:
                    smart_print(f"Error fetching status for {u}: {e}", sp_logger=logger, level="error")
                    status = "ERROR"
                self.all_device_status_updated.emit(u, status)

            _status_executor.submit(fetch)

    def on_single_device_status_updated(self, uid, status):
        self.status_mappings[uid] = status
        self._all_fetch_pending.discard(uid)
        if not self._all_fetch_pending:
            self.refresh_all_btn.setEnabled(True)
            if not self._status_fetch_in_progress:
                self.refresh_btn.setEnabled(True)
            self.reset_status_timer()
            self.last_updated_label.setText(f"Last updated: {datetime.now().strftime('%H:%M:%S')}")

        if uid == self.uid_dropdown.currentText():
            if status == "None":
                self.status_label.setText("● None")
                self.status_label.setStyleSheet(STYLE_LABEL_DEFAULT)
            else:
                self.update_status_display(status)
            self.stop_btn.setEnabled(status == "RECORDING")
            self.stop_btn.setStyleSheet(STYLE_BUTTON_STOP if status == "RECORDING" else STYLE_BUTTON_DISABLED)
            self.start_btn.setEnabled(status == "STOPPED")
            self.start_btn.setStyleSheet(STYLE_BUTTON_START if status == "STOPPED" else STYLE_BUTTON_DISABLED)

        for row in range(self.status_table.rowCount()):
            if self.status_table.item(row, 0) and self.status_table.item(row, 0).text() == uid:
                self._set_table_row_status(row, uid, status)
                break

    def _advance_fetch_spinner(self):
        self._spinner_index = (self._spinner_index + 1) % len(self._spinner_frames)
        spinner = self._spinner_frames[self._spinner_index]

        if self._status_fetch_in_progress:
            self.status_label.setText(f"{spinner} Fetching…")
            uid = self.uid_dropdown.currentText()
            for row in range(self.status_table.rowCount()):
                if self.status_table.item(row, 0) and self.status_table.item(row, 0).text() == uid:
                    self.status_table.item(row, 1).setText(f"{spinner} Fetching…")
                    break

        for row in range(self.status_table.rowCount()):
            uid_item = self.status_table.item(row, 0)
            if uid_item and uid_item.text() in self._all_fetch_pending:
                self.status_table.item(row, 1).setText(f"{spinner} Fetching…")

    def _confirm_stop_all(self):
        reply = QMessageBox.question(
            self, "Confirm Stop All",
            "Stop recording on ALL devices?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No
        )
        if reply == QMessageBox.Yes:
            self._stop_all()

    def _set_action_label(self, text):
        self.action_label_updated.emit(
            f"Last action: {text}  ·  {datetime.now().strftime('%H:%M:%S')}"
        )

    def update_uid_label(self):
        self.update_status()

    def update_status(self):
        with self.status_lock:
            if self._status_fetch_in_progress:
                return
            self.last_update_status_time = time.time()
            uid = self.uid_dropdown.currentText()
            if uid:
                self._status_fetch_in_progress = True
                timer_active = self.status_timer.isActive() if hasattr(self, "status_timer") else False
                smart_print(f"Update status called for UID: {uid} (Timer active: {timer_active})", sp_logger=logger, level="info")
                self.set_gui_enabled(False)
                self.status_label.setText(f"{self._spinner_frames[0]} Fetching…")
                self.status_label.setStyleSheet(STYLE_LABEL_FETCHING)

                for row in range(self.status_table.rowCount()):
                    if self.status_table.item(row, 0) and self.status_table.item(row, 0).text() == uid:
                        item = QTableWidgetItem(f"{self._spinner_frames[0]} Fetching…")
                        item.setTextAlignment(Qt.AlignCenter)
                        item.setBackground(QColor("#B0BEC5"))
                        item.setForeground(QColor("#37474F"))
                        self.status_table.setItem(row, 1, item)
                        break

                def fetch_and_update():
                    try:
                        status = fetch_status(uid)
                        self.status_updated.emit(status)
                    except Exception as e:
                        smart_print(f"Error in fetch_and_update: {e}", sp_logger=logger, level="error")
                        self.status_updated.emit("ERROR")

                threading.Thread(target=fetch_and_update, daemon=True).start()
            else:
                self.on_status_updated("None")

    def on_status_updated(self, status):
        self._status_fetch_in_progress = False
        uid = self.uid_dropdown.currentText()
        self.status_mappings[uid] = status

        self.uid_dropdown.setEnabled(True)
        self.refresh_btn.setEnabled(True)
        if not self._all_fetch_pending:
            self.refresh_all_btn.setEnabled(True)

        if status != "RECORDING":
            self.stop_btn.setEnabled(False)
            self.stop_btn.setStyleSheet(STYLE_BUTTON_DISABLED)
        else:
            self.stop_btn.setEnabled(True)
            self.stop_btn.setStyleSheet(STYLE_BUTTON_STOP)
        if status != "STOPPED":
            self.start_btn.setEnabled(False)
            self.start_btn.setStyleSheet(STYLE_BUTTON_DISABLED)
        else:
            self.start_btn.setEnabled(True)
            self.start_btn.setStyleSheet(STYLE_BUTTON_START)

        if self.uid_dropdown.count() > 0:
            self.preview_btn.setEnabled(True)
            self.preview_btn.setStyleSheet(STYLE_BUTTON_PREVIEW)
            self.settings_btn.setEnabled(True)
            self.settings_btn.setStyleSheet(STYLE_BUTTON_SETTINGS)
            self.start_all_btn.setEnabled(True)
            self.start_all_btn.setStyleSheet(STYLE_BUTTON_START)
            self.stop_all_btn.setEnabled(True)
            self.stop_all_btn.setStyleSheet(STYLE_BUTTON_STOP)
        else:
            self.preview_btn.setEnabled(False)
            self.preview_btn.setStyleSheet(STYLE_BUTTON_DISABLED)
            self.settings_btn.setEnabled(False)
            self.settings_btn.setStyleSheet(STYLE_BUTTON_DISABLED)
            self.start_all_btn.setEnabled(False)
            self.start_all_btn.setStyleSheet(STYLE_BUTTON_DISABLED)
            self.stop_all_btn.setEnabled(False)
            self.stop_all_btn.setStyleSheet(STYLE_BUTTON_DISABLED)

        if status == "None":
            self.status_label.setText("● None")
            self.status_label.setStyleSheet(STYLE_LABEL_DEFAULT)
        else:
            self.update_status_display(status)

        self.last_updated_label.setText(f"Last updated: {datetime.now().strftime('%H:%M:%S')}")

        # Update this device's row in the table
        for row in range(self.status_table.rowCount()):
            if self.status_table.item(row, 0) and self.status_table.item(row, 0).text() == uid:
                self._set_table_row_status(row, uid, status)
                break

        self.reset_status_timer()
        smart_print(f"Status update completed: {status}", sp_logger=logger, level="debug")

    def set_gui_enabled(self, enabled):
        self.uid_dropdown.setEnabled(enabled)
        self.refresh_btn.setEnabled(enabled)
        self.start_btn.setEnabled(enabled)
        self.stop_btn.setEnabled(enabled)
        self.start_all_btn.setEnabled(enabled)
        self.stop_all_btn.setEnabled(enabled)
        self.preview_btn.setEnabled(enabled)
        self.settings_btn.setEnabled(enabled)

        if not enabled:
            self.refresh_all_btn.setEnabled(False)
            self.start_btn.setStyleSheet(STYLE_BUTTON_DISABLED)
            self.stop_btn.setStyleSheet(STYLE_BUTTON_DISABLED)
            self.start_all_btn.setStyleSheet(STYLE_BUTTON_DISABLED)
            self.stop_all_btn.setStyleSheet(STYLE_BUTTON_DISABLED)
            self.preview_btn.setStyleSheet(STYLE_BUTTON_DISABLED)
            self.settings_btn.setStyleSheet(STYLE_BUTTON_DISABLED)
        # Note: Button styles will be properly restored in the status update logic

    def update_status_display(self, status):
        display = status if len(status) <= 28 else status[:26] + "…"
        self.status_label.setText(f"● {display}")
        if status == "OFFLINE":
            self.status_label.setStyleSheet(STYLE_LABEL_OFFLINE)
        elif status == "STOPPED":
            self.status_label.setStyleSheet(STYLE_LABEL_STOPPED)
        elif status == "RECORDING":
            self.status_label.setStyleSheet(STYLE_LABEL_RECORDING)
        elif status == "ERROR":
            self.status_label.setStyleSheet(STYLE_LABEL_ERROR)
        elif status == "TIMEOUT":
            self.status_label.setStyleSheet(STYLE_LABEL_TIMEOUT)
        else:
            self.status_label.setStyleSheet(STYLE_LABEL_DEFAULT)

    def start_recording(self):
        with self.status_lock:
            uid = self.uid_dropdown.currentText()
            ip = get_ip_from_uid(uid, logger=logger)
            if ip:
                smart_print(f"Starting recording for {ip}", sp_logger=logger, level="info")
                run_remote_command('ACTIVE=$(systemctl is-active video-record.service); if [ "$ACTIVE" != "active" ]; then sudo systemctl start video-record.service; fi; sudo systemctl restart video-upload.service;', hostname=ip, port=DOME_SSH_PORT, username=DOME_USER, logger=logger, wait_until_done=True, sudo=False)
            else:
                smart_print(f"Could not get IP for {uid}, skipping", sp_logger=logger, level="warning")

    def _start(self):
        self.set_gui_enabled(False)
        self.start_btn.setText("Starting...")
        uid = self.uid_dropdown.currentText()
        self._set_action_label(f"Starting recording on {uid}...")
        threading.Thread(target=self._start_worker, daemon=True).start()

    def _start_worker(self):
        self.start_recording()
        self.start_done.emit()

    def _on_start_done(self):
        self.start_btn.setText("●  Start")
        uid = self.uid_dropdown.currentText()
        self._set_action_label(f"Started recording on {uid}")
        self.update_status()

    def stop_recording(self):
        with self.status_lock:
            uid = self.uid_dropdown.currentText()
            ip = get_ip_from_uid(uid, logger=logger)
            if ip:
                smart_print(f"Stopping recording for {ip}", sp_logger=logger, level="info")
                run_remote_command('sudo systemctl stop video-record.service', hostname=ip, port=DOME_SSH_PORT, username=DOME_USER, logger=logger, wait_until_done=True, sudo=False)
            else:
                smart_print(f"Could not get IP for {uid}, skipping", sp_logger=logger, level="warning")

    def _stop(self):
        self.set_gui_enabled(False)
        self.stop_btn.setText("Stopping...")
        uid = self.uid_dropdown.currentText()
        self._set_action_label(f"Stopping recording on {uid}...")
        threading.Thread(target=self._stop_worker, daemon=True).start()

    def _stop_worker(self):
        self.stop_recording()
        self.stop_done.emit()

    def _on_stop_done(self):
        self.stop_btn.setText("■  Stop")
        uid = self.uid_dropdown.currentText()
        self._set_action_label(f"Stopped recording on {uid}")
        self.update_status()

    def start_all_recording(self):
        smart_print("Starting recording on all devices", sp_logger=logger, level="info")
        for uid in self.last_valid_mappings.keys():
            ip = get_ip_from_uid(uid, logger=logger)
            if ip:
                smart_print(f"Starting recording for {uid} ({ip})", sp_logger=logger, level="info")
                run_remote_command('ACTIVE=$(systemctl is-active video-record.service); if [ "$ACTIVE" != "active" ]; then sudo systemctl start video-record.service; fi; sudo systemctl restart video-upload.service;', hostname=ip, port=DOME_SSH_PORT, username=DOME_USER, logger=logger, wait_until_done=True, sudo=False)
            else:
                smart_print(f"Could not get IP for {uid}, skipping", sp_logger=logger, level="warning")

    def _start_all(self):
        self.set_gui_enabled(False)
        self.start_all_btn.setText("Starting...")
        self._set_action_label("Starting recording on all devices...")
        threading.Thread(target=self._start_all_worker, daemon=True).start()

    def _start_all_worker(self):
        self.start_all_recording()
        self.start_all_done.emit()

    def _on_start_all_done(self):
        self.start_all_btn.setText("●  Start All")
        self._set_action_label("Started recording on all devices")
        self.update_status()
        self.refresh_all_requested.emit()

    def stop_all_recording(self):
        smart_print("Stopping recording on all devices", sp_logger=logger, level="info")
        for uid in self.last_valid_mappings.keys():
            ip = get_ip_from_uid(uid, logger=logger)
            if ip:
                smart_print(f"Stopping recording for {uid} ({ip})", sp_logger=logger, level="info")
                run_remote_command('sudo systemctl stop video-record.service', hostname=ip, port=DOME_SSH_PORT, username=DOME_USER, logger=logger, wait_until_done=True, sudo=False)
            else:
                smart_print(f"Could not get IP for {uid}, skipping", sp_logger=logger, level="warning")

    def _stop_all(self):
        self.set_gui_enabled(False)
        self.stop_all_btn.setText("Stopping...")
        self._set_action_label("Stopping recording on all devices...")
        threading.Thread(target=self._stop_all_worker, daemon=True).start()

    def _stop_all_worker(self):
        self.stop_all_recording()
        self.stop_all_done.emit()

    def _on_stop_all_done(self):
        self.stop_all_btn.setText("■  Stop All")
        self._set_action_label("Stopped recording on all devices")
        self.update_status()
        self.refresh_all_requested.emit()

    def run_function(self, button, func):
        def task():
            func()

        threading.Thread(target=task, daemon=True).start()

    def set_button_state(self, button, enabled):
        button.setEnabled(enabled)
        if enabled:
            if "Start" in button.text():
                button.setStyleSheet(STYLE_BUTTON_START)
            elif "Stop" in button.text():
                button.setStyleSheet(STYLE_BUTTON_STOP)
            elif "Preview" in button.text():
                button.setStyleSheet(STYLE_BUTTON_PREVIEW)
            elif "Settings" in button.text():
                button.setStyleSheet(STYLE_BUTTON_SETTINGS)
        else:
            button.setStyleSheet(STYLE_BUTTON_DISABLED)

    def handle_preview(self):
        self.reset_status_timer()
        uid = self.uid_dropdown.currentText()
        if not uid:
            smart_print(f"No DOME was selected, skipping", sp_logger=logger, level="warning")
            return

        recent_path = f"{VIDEOS_DIR}/raw/{uid}/recent_file.txt"
        if not os.path.exists(recent_path):
            QMessageBox.warning(self, "Preview", f"No video recorded.")
            return

        with open(recent_path, "r") as f:
            latest_video_name = f.read().rstrip('\n')
        if not latest_video_name:
            QMessageBox.warning(self, "Preview", f"No video recorded.")
            return

        video_in_raw = f"{VIDEOS_DIR}/raw/{uid}/{latest_video_name}"
        video_in_used = f"{VIDEOS_DIR}/used_raw_videos/{uid}/{latest_video_name}"
        video_in_quarantine = f"{VIDEOS_DIR}/quarantine/{uid}/{latest_video_name}"
        if not os.path.exists(video_in_raw) and not os.path.exists(video_in_used) and not os.path.exists(video_in_quarantine):
            QMessageBox.warning(self, "Preview", f"Video file '{latest_video_name}' is missing.")
            return

        if self.status_mappings.get(uid, "OFFLINE") == "OFFLINE":
            QMessageBox.warning(
                self, "Preview",
                f"DOME {uid} is offline.\n"
                "The preview may show outdated footage."
            )

        self._set_action_label(f"Previewing video for {uid}")
        self.run_function(self.preview_btn, lambda: show_latest_video(uid))

    def open_settings_dialog(self):
        uid = self.uid_dropdown.currentText()
        if not uid:
            return
        dialog = SettingsDialog(uid, self)
        dialog.exec_()

    def open_add_device_dialog(self):
        dialog = AddDeviceDialog(self)
        dialog.device_added.connect(self.on_devices_added)
        dialog.exec_()

    def on_devices_added(self):
        self.refresh_device_list()
        self.refresh_all_requested.emit()

    def open_videos_directory(self):
        subprocess.Popen(["xdg-open", VIDEOS_DIR])


if __name__ == "__main__":
    app = QApplication(sys.argv)
    gui = VideoControlGUI()
    gui.show()

    # Heartbeat timer — lets Python signal handlers fire during the Qt event loop
    wakeup_timer = QTimer()
    wakeup_timer.timeout.connect(lambda: None)
    wakeup_timer.start(200)

    def handle_signal(signum, frame):
        QTimer.singleShot(0, app.quit)

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    app.aboutToQuit.connect(lambda: cleanup(gui))

    sys.exit(app.exec_())

