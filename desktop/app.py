"""
SecurePhoneCam — Standalone Windows Desktop App (PySide6).
- User-friendly dark UI with 3-step onboarding bar, live preview, QR pairing, and Kill Switch.
- Uses bundled adb.exe when present (zero extra setup for end users) or falls back to system PATH.
- Feeds directly into SecurePhoneCamDriver.dll (NO OBS Studio required).
- Enforces Zero-Cloud, TLS + DTLS-SRTP encryption, Single-Device Lock, and User-Only RAM.
"""
from __future__ import annotations

import io
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import qrcode
from PySide6.QtCore import Qt, Signal, QObject
from PySide6.QtGui import QIcon, QImage, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from security import SessionSecurity, get_local_ip
from shm_bridge import SharedMemoryBridge
from webrtc_server import SecureWebRTCServer

PORT = 8443


def _app_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).parent


def _resource_path(relative: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))
    return base / relative


def _find_adb_executable() -> str | None:
    """Prefer bundled adb.exe shipped inside the installer so end users need zero setup."""
    candidates = [
        _app_base_dir() / "adb" / "adb.exe",
        _app_base_dir() / "adb.exe",
        _resource_path("adb/adb.exe"),
    ]
    for path in candidates:
        if path.exists():
            return str(path)
    return shutil.which("adb")


class _UiSignals(QObject):
    frame_ready = Signal(QImage)
    status_changed = Signal(bool, str)


class SecurePhoneCamWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("SecurePhoneCam — Private Virtual Webcam")
        self.setMinimumSize(1060, 700)

        icon_path = _resource_path("assets/icon.ico")
        if icon_path.exists():
            self.setWindowIcon(QIcon(str(icon_path)))

        self.local_ip = get_local_ip()
        self.usb_mode = False
        self.security = SessionSecurity(self.local_ip)
        self.shm = SharedMemoryBridge()
        self.signals = _UiSignals()

        self.server = SecureWebRTCServer(
            security=self.security,
            shm=self.shm,
            port=PORT,
            on_frame=self._emit_frame,
            on_status=self._emit_status,
        )

        self._build_ui()
        self.signals.frame_ready.connect(self._update_preview)
        self.signals.status_changed.connect(self._update_status)

        self._refresh_qr()
        self.server.start()

    def _build_ui(self) -> None:
        self.setStyleSheet(
            """
            QMainWindow, QWidget { background-color: #0b0f19; color: #f1f5f9; font-family: 'Segoe UI', sans-serif; }
            QFrame#card { background-color: #111827; border: 1px solid #1f2937; border-radius: 14px; }
            QFrame#secBox { background-color: #0f172a; border: 1px solid #1e293b; border-radius: 10px; }
            QFrame#guideBar { background-color: #0f172a; border: 1px solid #1e3a5f; border-radius: 10px; }
            QPushButton {
                background-color: #1f2937; color: #f8fafc; border: 1px solid #374151;
                border-radius: 10px; padding: 10px 14px; font-size: 13px; font-weight: 600;
            }
            QPushButton:hover { background-color: #374151; }
            QPushButton#killBtn { background-color: #b91c1c; border-color: #ef4444; }
            QPushButton#killBtn:hover { background-color: #dc2626; }
            QPushButton#usbBtn { background-color: #1d4ed8; border-color: #3b82f6; }
            QPushButton#usbBtn:hover { background-color: #2563eb; }
            """
        )

        root = QWidget()
        self.setCentralWidget(root)
        main_layout = QHBoxLayout(root)
        main_layout.setContentsMargins(18, 18, 18, 18)
        main_layout.setSpacing(16)

        # Left Panel: Header + Quick Start Guide + Live Preview + Controls
        left_col = QVBoxLayout()
        left_col.setSpacing(12)

        header_row = QHBoxLayout()
        title = QLabel("SecurePhoneCam")
        title.setStyleSheet("font-size: 20px; font-weight: 700;")
        self.status_badge = QLabel("STANDBY — SCAN QR TO PAIR")
        self.status_badge.setStyleSheet(
            "padding: 6px 12px; border-radius: 999px; font-size: 12px; font-weight: 700;"
            "background-color: #1e293b; color: #94a3b8; border: 1px solid #334155;"
        )
        help_btn = QPushButton("How to Connect")
        help_btn.setStyleSheet("padding: 6px 12px; font-size: 12px;")
        help_btn.clicked.connect(self._show_help_dialog)

        header_row.addWidget(title)
        header_row.addStretch()
        header_row.addWidget(self.status_badge)
        header_row.addWidget(help_btn)
        left_col.addLayout(header_row)

        guide_bar = QFrame()
        guide_bar.setObjectName("guideBar")
        guide_layout = QHBoxLayout(guide_bar)
        guide_layout.setContentsMargins(14, 10, 14, 10)
        guide_lbl = QLabel(
            "1. Scan the QR code on your phone (or click Enable USB Mode)   →   "
            "2. Tap Start Stream   →   3. Select 'SecurePhoneCam' in Zoom / Meet"
        )
        guide_lbl.setWordWrap(True)
        guide_lbl.setStyleSheet("font-size: 12px; color: #93c5fd; background: transparent;")
        guide_layout.addWidget(guide_lbl)
        left_col.addWidget(guide_bar)

        preview_card = QFrame()
        preview_card.setObjectName("card")
        preview_layout = QVBoxLayout(preview_card)
        preview_layout.setContentsMargins(10, 10, 10, 10)

        self.preview_label = QLabel(
            "Waiting for encrypted phone stream...\n\nSelect 'SecurePhoneCam' in Zoom, Google Meet, or Microsoft Teams"
        )
        self.preview_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_label.setMinimumSize(640, 360)
        self.preview_label.setStyleSheet(
            "color: #64748b; font-size: 14px; background: #020617; border-radius: 10px;"
        )
        preview_layout.addWidget(self.preview_label)
        left_col.addWidget(preview_card, stretch=1)

        controls_row = QHBoxLayout()
        controls_row.setSpacing(10)

        self.flip_btn = QPushButton("Mirror Horizontal")
        self.flip_btn.clicked.connect(self._toggle_flip)

        self.rotate_btn = QPushButton("Rotate 90°")
        self.rotate_btn.clicked.connect(self._rotate_frame)

        self.usb_btn = QPushButton("Enable USB Mode")
        self.usb_btn.setObjectName("usbBtn")
        self.usb_btn.clicked.connect(self._enable_usb_adb)

        self.kill_btn = QPushButton("Kill Switch (Disconnect)")
        self.kill_btn.setObjectName("killBtn")
        self.kill_btn.clicked.connect(self._trigger_kill_switch)

        controls_row.addWidget(self.flip_btn)
        controls_row.addWidget(self.rotate_btn)
        controls_row.addWidget(self.usb_btn)
        controls_row.addWidget(self.kill_btn)
        left_col.addLayout(controls_row)

        main_layout.addLayout(left_col, stretch=3)

        # Right Panel: QR Pairing + Security Telemetry
        right_card = QFrame()
        right_card.setObjectName("card")
        right_card.setFixedWidth(320)
        right_layout = QVBoxLayout(right_card)
        right_layout.setContentsMargins(16, 16, 16, 16)
        right_layout.setSpacing(10)

        self.qr_title = QLabel("One-Time Pairing QR (Wi-Fi)")
        self.qr_title.setStyleSheet("font-size: 15px; font-weight: 700; background: transparent;")
        self.qr_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        right_layout.addWidget(self.qr_title)

        self.qr_label = QLabel()
        self.qr_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.qr_label.setFixedSize(216, 216)
        self.qr_label.setStyleSheet("background: #ffffff; border-radius: 12px; padding: 6px;")
        right_layout.addWidget(self.qr_label, alignment=Qt.AlignmentFlag.AlignCenter)

        self.url_label = QLabel()
        self.url_label.setWordWrap(True)
        self.url_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.url_label.setStyleSheet("font-size: 11px; color: #94a3b8; background: transparent;")
        right_layout.addWidget(self.url_label)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        new_qr_btn = QPushButton("Rotate Token")
        new_qr_btn.clicked.connect(self._trigger_kill_switch)
        self.mode_toggle_btn = QPushButton("QR: Wi-Fi")
        self.mode_toggle_btn.clicked.connect(self._toggle_qr_mode)
        btn_row.addWidget(new_qr_btn)
        btn_row.addWidget(self.mode_toggle_btn)
        right_layout.addLayout(btn_row)

        sec_box = QFrame()
        sec_box.setObjectName("secBox")
        sec_layout = QVBoxLayout(sec_box)
        sec_layout.setContentsMargins(12, 12, 12, 12)
        sec_layout.setSpacing(6)

        sec_head = QLabel("Active Security Protections")
        sec_head.setStyleSheet("font-size: 12px; font-weight: 700; color: #38bdf8; background: transparent;")
        sec_layout.addWidget(sec_head)

        for item in [
            "• Zero Cloud (Local LAN / USB only)",
            "• Ephemeral ECDSA TLS + DTLS-SRTP",
            "• 256-bit One-Time Pairing Token",
            "• Single-Device Lock (1 Phone Max)",
            "• User-Only RAM (Zero Disk Writes)",
        ]:
            lbl = QLabel(item)
            lbl.setWordWrap(True)
            lbl.setStyleSheet("font-size: 11px; color: #cbd5e1; background: transparent;")
            sec_layout.addWidget(lbl)

        self.fp_label = QLabel(f"Cert FP: {self.security.short_fingerprint()}")
        self.fp_label.setStyleSheet(
            "font-size: 10px; color: #64748b; background: transparent; padding-top: 4px;"
        )
        sec_layout.addWidget(self.fp_label)

        right_layout.addWidget(sec_box)
        right_layout.addStretch()
        main_layout.addWidget(right_card)

    def _show_help_dialog(self) -> None:
        QMessageBox.information(
            self,
            "How to Connect Your Phone",
            "Wi-Fi Mode (Android & iPhone — Easiest):\n"
            "1. Connect your phone and laptop to the same Wi-Fi network.\n"
            "2. Scan the QR code on the right with your phone camera.\n"
            "3. On the local HTTPS warning, tap Advanced -> Proceed, then tap Start Stream.\n\n"
            "USB Mode (Android — Zero Lag):\n"
            "1. Enable USB Debugging on your Android phone and plug in a USB cable.\n"
            "2. Click 'Enable USB Mode' — the camera page opens automatically on your phone.\n\n"
            "Finally, open Zoom, Google Meet, or Teams and select 'SecurePhoneCam' as your camera.",
        )

    def _current_pair_url(self) -> str:
        host = "localhost" if self.usb_mode else self.local_ip
        return f"https://{host}:{PORT}/#token={self.security.pairing_token}"

    def _refresh_qr(self) -> None:
        pair_url = self._current_pair_url()
        img = qrcode.make(pair_url)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        pix = QPixmap()
        pix.loadFromData(buf.getvalue())
        self.qr_label.setPixmap(
            pix.scaled(
                200,
                200,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )
        if self.usb_mode:
            self.qr_title.setText("One-Time Pairing QR (USB)")
            self.mode_toggle_btn.setText("QR: USB")
            self.url_label.setText(
                f"Active Mode: USB (https://localhost:{PORT})\n(One-time token embedded inside QR)"
            )
        else:
            self.qr_title.setText("One-Time Pairing QR (Wi-Fi)")
            self.mode_toggle_btn.setText("QR: Wi-Fi")
            self.url_label.setText(
                f"Active Mode: Wi-Fi (https://{self.local_ip}:{PORT})\n(One-time token embedded inside QR)"
            )

    def _toggle_qr_mode(self) -> None:
        self.usb_mode = not self.usb_mode
        self._refresh_qr()

    def _emit_frame(self, rgb: np.ndarray) -> None:
        h, w, ch = rgb.shape
        qimg = QImage(rgb.data, w, h, ch * w, QImage.Format.Format_RGB888).copy()
        self.signals.frame_ready.emit(qimg)

    def _emit_status(self, live: bool, text: str) -> None:
        self.signals.status_changed.emit(live, text)

    def _update_preview(self, qimg: QImage) -> None:
        pix = QPixmap.fromImage(qimg)
        self.preview_label.setPixmap(
            pix.scaled(
                self.preview_label.size(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )

    def _update_status(self, live: bool, text: str) -> None:
        self.status_badge.setText(text.upper())
        if live:
            self.status_badge.setStyleSheet(
                "padding: 6px 12px; border-radius: 999px; font-size: 12px; font-weight: 700;"
                "background-color: #052e16; color: #4ade80; border: 1px solid #166534;"
            )
        else:
            self.status_badge.setStyleSheet(
                "padding: 6px 12px; border-radius: 999px; font-size: 12px; font-weight: 700;"
                "background-color: #1e293b; color: #94a3b8; border: 1px solid #334155;"
            )
            self.preview_label.setPixmap(QPixmap())
            self.preview_label.setText(
                "Camera Standby (RAM Wiped)\n\nScan the new QR code or click Enable USB Mode"
            )
            self._refresh_qr()

    def _toggle_flip(self) -> None:
        self.server.flip_horizontal = not self.server.flip_horizontal
        self.flip_btn.setText("Mirror: ON" if self.server.flip_horizontal else "Mirror Horizontal")

    def _rotate_frame(self) -> None:
        self.server.rotation_steps = (self.server.rotation_steps + 1) % 4
        self.rotate_btn.setText(f"Rotate ({self.server.rotation_steps * 90}°)")

    def _trigger_kill_switch(self) -> None:
        self.server.kill_switch()

    def _enable_usb_adb(self) -> None:
        adb_bin = _find_adb_executable()
        if not adb_bin:
            QMessageBox.warning(
                self,
                "USB Tool Missing",
                "ADB was not bundled or found in PATH.\nUse Wi-Fi QR pairing, or reinstall the full SecurePhoneCam installer.",
            )
            return

        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            res = subprocess.run(
                [adb_bin, "reverse", f"tcp:{PORT}", f"tcp:{PORT}"],
                capture_output=True,
                text=True,
                timeout=8,
                creationflags=creation_flags,
            )
            if res.returncode == 0:
                self.usb_mode = True
                self._refresh_qr()
                usb_url = self._current_pair_url()
                subprocess.run(
                    [
                        adb_bin,
                        "shell",
                        "am",
                        "start",
                        "-a",
                        "android.intent.action.VIEW",
                        "-d",
                        usb_url,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=8,
                    creationflags=creation_flags,
                )
                QMessageBox.information(
                    self,
                    "USB Mode Active",
                    "Your phone is connected over USB and the encrypted camera page was opened automatically!\n\n"
                    "Tap 'Start Stream' on your phone, then select 'SecurePhoneCam' in Zoom.",
                )
            else:
                QMessageBox.warning(
                    self,
                    "Phone Not Detected",
                    "Plug in your Android phone with USB Debugging enabled, unlock it, and tap 'Allow USB debugging' if prompted.\n\n"
                    f"Details: {res.stderr.strip()}",
                )
        except subprocess.TimeoutExpired:
            QMessageBox.warning(
                self,
                "Waiting for Phone Approval",
                "Unlock your phone, tap 'Allow USB debugging', and click 'Enable USB Mode' again.",
            )

    def closeEvent(self, event) -> None:
        self.server.stop()
        self.shm.close()
        self.security.cleanup()
        super().closeEvent(event)


def main() -> None:
    app = QApplication(sys.argv)
    win = SecurePhoneCamWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
