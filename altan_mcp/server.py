"""Локальный сервер в QGIS: принимает команды Claude только с этого компьютера (127.0.0.1).

Протокол: одна строка JSON на запрос {"cmd": "...", "params": {...}} и одна строка JSON
на ответ {"ok": true, "result": ...} или {"ok": false, "error": "..."}.
Всё выполняется в главном потоке QGIS — как если бы человек нажимал кнопки.
"""

import collections
import hmac
import json
import os
import secrets
import time

from qgis.core import Qgis, QgsApplication, QgsMessageLog
from qgis.PyQt.QtCore import QObject
from qgis.PyQt.QtNetwork import QHostAddress, QTcpServer

from .commands import CommandError, Commands

DEFAULT_PORT = 9876
# Ключ доступа: без него на порт мог бы писать любой сайт из браузера (POST на 127.0.0.1 с телом-командой).
# Файл читает только владелец; mcp_server.py берёт ключ оттуда же. В журнал ключ не пишется.
TOKEN_FILE = os.path.join(os.path.expanduser("~"), ".altan_mcp", "token")
HTTP_START = (b"GET ", b"POST ", b"PUT ", b"OPTIONS ", b"HEAD ", b"DELETE ", b"PATCH ", b"CONNECT ")
MAX_REQUEST = 20 * 1024 * 1024
TAG = "Связь с Claude"
LOG = collections.deque(maxlen=500)  # журнал QGIS для команды log
_LEVELS = {
    Qgis.MessageLevel.Info: "info",
    Qgis.MessageLevel.Warning: "warning",
    Qgis.MessageLevel.Critical: "critical",
    Qgis.MessageLevel.Success: "success",
}


def load_token(path=None):
    """Ключ из файла; если файла нет — создать (папка 700, файл 600)."""
    path = path or TOKEN_FILE
    if os.path.isfile(path):
        with open(path, encoding="ascii") as f:
            token = f.read().strip()
        if token:
            return token
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    token = secrets.token_hex(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as f:
        f.write(token)
    return token


def _log_signal():
    # в QGIS 4 журнал шлёт только messageReceivedWithFormat, messageReceived молчит
    log = QgsApplication.messageLog()
    return getattr(log, "messageReceivedWithFormat", None) or log.messageReceived


def _remember(message, tag, level, *_):
    LOG.append({"time": time.strftime("%H:%M:%S"), "tag": tag, "level": _LEVELS.get(level, str(level)),
                "message": message})


class Bridge(QObject):
    def __init__(self, iface=None, parent=None):
        super().__init__(parent)
        self.commands = Commands(iface)
        self.server = QTcpServer(self)
        self.server.newConnection.connect(self._accept)
        self.buffers = {}
        self.busy = False
        self.token = None
        _log_signal().connect(_remember)

    def start(self, port=DEFAULT_PORT):
        self.token = load_token()
        return self.server.listen(QHostAddress(QHostAddress.SpecialAddress.LocalHost), port)

    def port(self):
        return self.server.serverPort()

    def stop(self):
        try:
            _log_signal().disconnect(_remember)
        except (TypeError, RuntimeError):
            pass
        for sock in list(self.buffers):
            sock.abort()
        self.buffers.clear()
        self.server.close()

    def _accept(self):
        while self.server.hasPendingConnections():
            sock = self.server.nextPendingConnection()
            self.buffers[sock] = b""
            sock.readyRead.connect(lambda s=sock: self._read(s))
            sock.disconnected.connect(lambda s=sock: self._drop(s))

    def _drop(self, sock):
        self.buffers.pop(sock, None)
        sock.deleteLater()

    def _read(self, sock):
        buf = self.buffers.get(sock, b"") + bytes(sock.readAll())
        if buf.startswith(HTTP_START):  # браузер или чужая программа: не отвечаем и закрываем
            sock.abort()
            return
        if len(buf) > MAX_REQUEST:
            sock.write(self.reply_error("Слишком большой запрос"))
            sock.abort()
            return
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            if line.strip():
                sock.write(self.handle(line))
        if sock in self.buffers:
            self.buffers[sock] = buf

    @staticmethod
    def reply_error(text):
        return json.dumps({"ok": False, "error": text}, ensure_ascii=False).encode("utf-8") + b"\n"

    def handle(self, line):
        """Строка запроса → строка ответа (bytes с переводом строки)."""
        try:
            request = json.loads(line.decode("utf-8"))
            name = request["cmd"]
            token = str(request.get("token", ""))
        except (ValueError, KeyError, TypeError, AttributeError):
            return self.reply_error("Запрос не разобран: нужна строка JSON вида {\"cmd\": ..., \"token\": ..., \"params\": {...}}")
        if not self.token or not hmac.compare_digest(token, self.token):
            return self.reply_error("Нет ключа доступа. Запускайте команды через mcp_server.py: он берёт ключ из ~/.altan_mcp/token")
        if self.busy:  # окно с exec() внутри команды крутит события и может впустить вторую
            return self.reply_error("QGIS ещё выполняет предыдущую команду")
        self.busy = True
        # в журнал — только имя команды: параметры могут содержать код и пути заказчиков
        QgsMessageLog.logMessage("Команда: {}".format(name), TAG, Qgis.MessageLevel.Info)
        try:
            answer = {"ok": True, "result": self.commands.run(name, request.get("params"))}
        except CommandError as e:
            answer = {"ok": False, "error": str(e)}
        except TypeError as e:  # лишний или пропущенный параметр
            answer = {"ok": False, "error": "Неверные параметры команды {}: {}".format(name, e)}
        except Exception as e:  # noqa: BLE001 — QGIS не должен падать из-за команды
            answer = {"ok": False, "error": "{}: {}".format(type(e).__name__, e)}
        finally:
            self.busy = False
        return json.dumps(answer, ensure_ascii=False, default=str).encode("utf-8") + b"\n"
