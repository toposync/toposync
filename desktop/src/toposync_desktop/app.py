"""Per-user controller. Only the inherited pipe can stop the server."""

import hashlib
import http.client
import os
import platform
import sys
from pathlib import Path
from PySide6.QtCore import QLocale, QLockFile, QProcess, QProcessEnvironment, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication,
    QWidget,
    QVBoxLayout,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QSystemTrayIcon,
    QInputDialog,
)

from .alerts import Receiver, sign
from .identity import CHANNEL, HOST, PORT, SUMMARY, TITLE, PREVIEW
from .icons import TrayIcon, window_icon


def tr(en, pt):
    return pt if QLocale.system().name().startswith("pt") else en


def profile():
    if sys.platform == "win32":
        return Path(os.environ["LOCALAPPDATA"]) / f"Toposync/{CHANNEL}"
    if sys.platform == "darwin":
        return Path.home() / f"Library/Application Support/Toposync/{CHANNEL}"
    base = Path(os.environ.get("XDG_DATA_HOME", ""))
    return (
        base if base.is_absolute() else Path.home() / ".local/share"
    ) / f"toposync/{CHANNEL.lower()}"


def ready(port):
    for path in ("/api/health", "/"):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=0.3)
        try:
            connection.request("GET", path, headers={"Host": f"{HOST}:{port}"})
            response = connection.getresponse()
            if response.status != 200 or not response.read(1):
                return False
        except (OSError, http.client.HTTPException):
            return False
        finally:
            connection.close()
    return True


class Controller(QWidget):
    def __init__(self, root):
        super().__init__()
        self.root = root
        self.port = PORT
        try:
            saved = int((root / "port").read_text())
            if 1024 <= saved <= 65535:
                self.port = saved
        except (ValueError, OSError):
            pass
        self.setWindowTitle(TITLE)
        self.setWindowIcon(window_icon())
        layout = QVBoxLayout(self)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setFixedSize(300, 90)
        layout.addWidget(self.status)
        self.menu = QMenu()
        self.head = self.menu.addAction("Toposync")
        self.head.setEnabled(False)
        for label, action in [
            (tr("Open Toposync", "Abrir Toposync"), self.open),
            (tr("About", "Sobre"), self.about),
            (tr("Copy diagnostics", "Copiar diagnóstico"), self.report),
            (tr("Quit Toposync", "Encerrar Toposync"), self.stop),
        ]:
            button = QPushButton(label)
            button.clicked.connect(action)
            layout.addWidget(button)
            self.menu.addAction(label).triggered.connect(action)
        self.notification_settings = self.menu.addAction(tr("Notification settings", "Configurar avisos"))
        self.notification_settings.triggered.connect(
            lambda: self.open("settings?panel=__desktop_notifications__")
        )
        self.tray = TrayIcon(self)
        self.tray.messageClicked.connect(lambda: self.open("?notices=1"))
        self.alerts = None
        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(
            lambda reason: (
                self.open()
                if reason == QSystemTrayIcon.Trigger and sys.platform != "darwin"
                else None
            )
        )
        self.tray.show()
        self.process = QProcess(self)
        self.process.setStandardErrorFile(QProcess.nullDevice())
        self.process.readyReadStandardOutput.connect(self.read)
        self.process.finished.connect(self.finished)
        self.process.errorOccurred.connect(self.error)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(500)
        self.code = 0
        self.start()

    def state(self, name, message):
        self.phase = name
        self.ticks = 0
        self.status.setText(message)
        self.head.setText(TITLE + " · " + message.split(".")[0])
        self.tray.setToolTip(TITLE + " · " + message)

    def start(self):
        self.marker = False
        self.buffer = b""
        self.state("starting", tr("Starting…", "Iniciando…"))
        self.show()
        python = Path(sys.executable)
        if os.name == "nt":
            python = python.with_name("python.exe")
        if self.alerts:
            self.alerts.socket.close()
            self.alerts = None
        env = QProcessEnvironment.systemEnvironment()
        env.remove("TOPOSYNC_DESKTOP_ALERTS")
        if self.tray.isSystemTrayAvailable() and self.tray.supportsMessages():
            try:
                self.alerts = Receiver()
                env.insert("TOPOSYNC_DESKTOP_ALERTS", self.alerts.environment())
            except OSError:
                pass
        self.notification_settings.setVisible(self.alerts is not None)
        self.process.setProcessEnvironment(env)
        self.process.start(
            str(python),
            ["-I", "-B", "-m", "toposync_desktop.server_child", str(self.root), str(self.port)],
        )

    def read(self):
        self.buffer += bytes(self.process.readAllStandardOutput())
        self.marker |= b"DESKTOP_READY" in self.buffer
        self.buffer = self.buffer[-32:]

    def tick(self):
        if not self.tray.isSystemTrayAvailable() and not self.isVisible():
            self.show()
        if self.alerts and self.phase == "active":
            for action in self.alerts.pending():
                text = {
                    "high": tr("New high priority notification", "Novo aviso de prioridade alta"),
                    "medium": tr("New medium priority notification", "Novo aviso de prioridade média"),
                    "low": tr("New low priority notification", "Novo aviso de prioridade baixa"),
                    "test": tr("Test notification on this computer", "Teste de aviso neste computador"),
                }
                self.tray.showMessage(TITLE, text[action])
        self.ticks += 1
        if self.phase == "starting":
            if self.marker and ready(self.port) and self.process.state() == QProcess.Running:
                self.code = 0
                try:
                    (self.root / "port").write_text(str(self.port))
                except OSError:
                    pass
                self.state(
                    "active",
                    tr(
                        "Running. Reopen from the tray or shortcut.",
                        "Ativo. Reabra pelo ícone ou pelo atalho.",
                    ),
                )
                if self.tray.isSystemTrayAvailable():
                    self.hide()
                    self.tray.showMessage("Toposync", self.status.text())
                self.open()
            elif self.ticks == 120:
                self.status.setText(
                    tr("Still starting. Wait or quit.", "Ainda iniciando. Aguarde ou encerre.")
                )
                self.show()
        elif self.phase == "stopping" and self.ticks == 60:
            answer = QMessageBox.question(
                self,
                "Toposync",
                tr(
                    "Force quit? Unsaved work may be lost.",
                    "Forçar encerramento? Você pode perder alterações.",
                ),
                defaultButton=QMessageBox.No,
            )
            if answer == QMessageBox.Yes:
                self.process.kill()
            self.ticks = 0

    def open(self, target=""):
        if self.phase == "active" and self.process.state() == QProcess.Running:
            url = f"http://{HOST}:{self.port}/"
            if target in ("settings?panel=__desktop_notifications__", "?notices=1"):
                url += target
            if self.alerts:
                url += "#desktop=" + sign(self.alerts.key, "bind")
            if not QDesktopServices.openUrl(QUrl(url)):
                QInputDialog.getText(
                    self, "Toposync", tr("Copy address", "Copie o endereço"), text=url.partition("#")[0]
                )
        elif self.phase == "failed":
            if self.code == 22:
                port, ok = QInputDialog.getInt(
                    self,
                    "Toposync",
                    tr(
                        "Local port (use a separate browser profile for other installations)",
                        "Porta local (use perfis separados do navegador para outras instalações)",
                    ),
                    self.port,
                    1024,
                    65535,
                )
                if not ok or self.phase != "failed":
                    return
                self.port = port
            self.start()
        else:
            self.showNormal()

    def stop(self):
        if self.phase == "failed":
            QApplication.exit(0)
        elif self.phase != "stopping":
            self.state("stopping", tr("Stopping…", "Encerrando…"))
            self.show()
            self.process.closeWriteChannel()

    def finished(self, code, *_):
        if self.phase == "stopping":
            self.tray.hide()
            QApplication.exit(0)
            return
        self.code = code
        message = {
            25: tr("Invalid local address.", "Endereço local inválido."),
            26: tr(
                "Check backup space and installed version.",
                "Confira o espaço para backup e a versão instalada.",
            ),
            21: tr("Profile busy.", "Perfil em uso."),
            22: tr("Port unavailable.", "Porta indisponível."),
        }.get(code, tr("Server stopped.", "Servidor parado."))
        self.state(
            "failed",
            message
            + " "
            + tr(
                "Open to retry or copy diagnostics.",
                "Clique em Abrir para tentar de novo ou copie o diagnóstico.",
            ),
        )
        self.showNormal()

    def error(self, error):
        if error == QProcess.FailedToStart:
            self.finished(24)

    def about(self):
        details = SUMMARY
        if PREVIEW:
            details += "\n" + tr(
                "New profiles start with local streaming. Enable AI in Settings.",
                "Novos perfis começam com transmissão local. Ative a IA em Configurações.",
            )
        QMessageBox.information(self, TITLE, details)

    def report(self):
        summary = f"{SUMMARY}\n{sys.platform} {platform.machine()}\n{self.phase} ({self.code})"
        if (
            QMessageBox.question(self, "Toposync", summary + "\n" + tr("Copy?", "Copiar?"))
            == QMessageBox.Yes
        ):
            QApplication.clipboard().setText(summary)

    def closeEvent(self, event):
        event.ignore()
        if self.tray.isSystemTrayAvailable():
            self.hide()
        else:
            self.showMinimized()


def main():
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Toposync." + CHANNEL)
    os.umask(0o077)
    app = QApplication(sys.argv[:1])
    app.setWindowIcon(window_icon())
    app.setQuitOnLastWindowClosed(False)
    root = profile().resolve()
    try:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError:
        QMessageBox.critical(
            None, "Toposync", tr("Cannot create profile.", "Não foi possível criar o perfil.")
        )
        return 1
    name = "toposync-" + hashlib.sha256(str(root).encode()).hexdigest()[:24]
    guard = QLockFile(str(root / "controller.lock"))
    guard.setStaleLockTime(0)
    if not guard.tryLock(0):
        import time

        for _ in range(20):
            client = QLocalSocket()
            client.connectToServer(name)
            if client.waitForConnected(200) and (
                client.bytesAvailable() or client.waitForReadyRead(3000)
            ):
                return 0
            time.sleep(0.1)
        QMessageBox.warning(None, "Toposync", tr("Profile unavailable.", "Perfil indisponível."))
        return 1
    listener = QLocalServer()
    listener.setSocketOptions(QLocalServer.UserAccessOption)
    QLocalServer.removeServer(name)
    if not listener.listen(name):
        QMessageBox.critical(
            None, "Toposync", tr("Cannot open local channel.", "Falha no canal local.")
        )
        return 1
    window = Controller(root)

    def reopen():
        client = listener.nextPendingConnection()
        client.disconnected.connect(client.deleteLater)
        client.write(b"OK")
        client.disconnectFromServer()
        if window.phase == "active":
            window.open()
        else:
            window.showNormal()

    listener.newConnection.connect(reopen)
    result = app.exec()
    listener.close()
    if window.process.state() != QProcess.NotRunning:
        window.process.closeWriteChannel()
        window.process.waitForFinished(30000)
    guard.unlock()
    return result


if __name__ == "__main__":
    sys.exit(main())
