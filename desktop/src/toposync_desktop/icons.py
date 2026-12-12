"""Full-color launcher artwork and a separate monochrome status item."""

import sys
from pathlib import Path

from PySide6.QtCore import QSettings, QSize, Qt, QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QSystemTrayIcon


def window_icon():
    name = "icon.ico" if sys.platform == "win32" else "icon.png"
    return QIcon(str(Path(__file__).with_name(name)))


def dark_panel():
    if sys.platform == "win32":
        # Windows lets users choose different themes for the taskbar and apps.
        settings = QSettings(
            r"HKEY_CURRENT_USER\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            QSettings.Format.NativeFormat,
        )
        light = settings.value("SystemUsesLightTheme")
        if light in (0, 1):
            return light == 0
    scheme = QApplication.styleHints().colorScheme()
    if scheme == Qt.ColorScheme.Unknown:
        return QApplication.palette().window().color().lightness() < 128
    return scheme == Qt.ColorScheme.Dark


class TrayIcon(QSystemTrayIcon):
    def __init__(self, parent):
        super().__init__(parent)
        self.artwork = None
        self.refresh()
        if sys.platform == "win32":
            # A taskbar-only change does not emit Qt's application theme signal.
            self.theme_timer = QTimer(self)
            self.theme_timer.timeout.connect(self.refresh)
            self.theme_timer.start(5000)
        elif sys.platform != "darwin":
            QApplication.styleHints().colorSchemeChanged.connect(self.refresh)

    def refresh(self):
        template = sys.platform == "darwin"
        name = "tray-white.svg" if not template and dark_panel() else "tray-black.svg"
        if name != self.artwork:
            source = QIcon(str(Path(__file__).with_name(name)))
            # Some tray hosts enumerate availableSizes(), empty for vector icons.
            icon = QIcon()
            for size in (16, 18, 20, 22, 24, 32, 36, 40, 44, 48, 64):
                icon.addPixmap(source.pixmap(QSize(size, size), 1.0))
            icon.setIsMask(template)
            self.setIcon(icon)
            self.artwork = name
