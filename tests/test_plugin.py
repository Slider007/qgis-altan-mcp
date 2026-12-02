"""Проверки модуля без окна QGIS: настоящий сервер на случайном порту, клиент — обычный сокет.

Запуск: tests/run_tests.sh (QGIS_APP=… для другой сборки).
"""

import json
import os
import shutil
import socket
import sys
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from qgis.PyQt.QtCore import QCoreApplication, QSettings  # noqa: E402

PROFILE = os.path.join(HERE, "_profile")
shutil.rmtree(PROFILE, ignore_errors=True)
QSettings.setDefaultFormat(QSettings.Format.IniFormat)
QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, PROFILE)
QCoreApplication.setOrganizationName("altan-mcp-tests")
QCoreApplication.setApplicationName("altan-mcp-tests")

from qgis.core import QgsApplication, QgsProject, QgsSettings, QgsVectorLayer  # noqa: E402

app = QgsApplication([], True)  # с окнами: тест кнопки на панели
app.initQgis()
sys.path.append(os.path.join(QgsApplication.pkgDataPath(), "python", "plugins"))
from processing.core.Processing import Processing  # noqa: E402

Processing.initialize()

import altan_mcp.server as server  # noqa: E402
from altan_mcp.commands import ALLOW_CODE  # noqa: E402
from altan_mcp.server import Bridge  # noqa: E402

server.TOKEN_FILE = os.path.join(PROFILE, "token")  # не трогать настоящий ~/.altan_mcp


class BridgeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bridge = Bridge(None)
        assert cls.bridge.start(0), "сервер не запустился"
        cls.port = cls.bridge.port()

    @classmethod
    def tearDownClass(cls):
        cls.bridge.stop()

    def raw(self, payload):
        """Отправить байты из другого потока, пока главный крутит события Qt. Ответ — dict или None (закрыто молча)."""
        box = {}

        def worker():
            with socket.create_connection(("127.0.0.1", self.port), timeout=30) as s:
                s.sendall(payload)
                data = b""
                while not data.endswith(b"\n"):
                    try:
                        chunk = s.recv(65536)
                    except ConnectionResetError:
                        chunk = b""
                    if not chunk:
                        break
                    data += chunk
                box["data"] = data

        t = threading.Thread(target=worker)
        t.start()
        while t.is_alive():
            app.processEvents()
            t.join(0.01)
        return json.loads(box["data"].decode("utf-8")) if box["data"] else None

    def call(self, cmd, **params):
        req = {"cmd": cmd, "token": self.bridge.token, "params": params}
        return self.raw(json.dumps(req).encode() + b"\n")

    def setUp(self):
        QgsProject.instance().clear()
        QgsSettings().setValue(ALLOW_CODE, False)

    def add_points(self):
        layer = QgsVectorLayer("Point?crs=EPSG:32637&field=name:string", "Точки", "memory")
        pr = layer.dataProvider()
        from qgis.core import QgsFeature, QgsGeometry, QgsPointXY

        for i, name in enumerate(["А", "Б"]):
            f = QgsFeature(layer.fields())
            f.setAttributes([name])
            f.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(400000 + i * 100, 6200000)))
            pr.addFeature(f)
        layer.updateExtents()
        QgsProject.instance().addMapLayer(layer)
        return layer

    def test_only_localhost(self):
        self.assertTrue(self.bridge.server.serverAddress().isLoopback())

    def test_info(self):
        r = self.call("info")
        self.assertTrue(r["ok"], r)
        self.assertIn("run_code", r["result"]["commands"])
        self.assertFalse(r["result"]["code_allowed"])

    def test_token_required(self):
        QgsSettings().setValue(ALLOW_CODE, True)
        mark = os.path.join(PROFILE, "hacked")
        code = "open(%r, 'w').write('x')" % mark
        r = self.raw(json.dumps({"cmd": "run_code", "params": {"code": code}}).encode() + b"\n")
        self.assertIn("Нет ключа доступа", r["error"])
        r = self.raw(json.dumps({"cmd": "run_code", "token": "0" * 64, "params": {"code": code}}).encode() + b"\n")
        self.assertIn("Нет ключа доступа", r["error"])
        self.assertFalse(os.path.exists(mark))
        self.assertEqual(oct(os.stat(server.TOKEN_FILE).st_mode & 0o777), "0o600")

    def test_browser_post_is_dropped(self):
        # так сайт из браузера мог бы прислать команду: POST с телом text/plain
        QgsSettings().setValue(ALLOW_CODE, True)
        body = json.dumps({"cmd": "info", "token": self.bridge.token}).encode()
        req = (b"POST / HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: text/plain\r\n\r\n\n" + body + b"\n")
        self.assertIsNone(self.raw(req))

    def test_bad_requests(self):
        self.assertFalse(self.raw(b"not json\n")["ok"])
        self.assertFalse(self.raw(b"[1]\n")["ok"])
        r = self.call("no_such")
        self.assertIn("Неизвестная команда", r["error"])
        r = self.call("features", wrong=1)
        self.assertIn("Неверные параметры", r["error"])
        r = self.call("features", layer="нет такого")
        self.assertIn("не найден", r["error"])

    def test_layers_and_features(self):
        layer = self.add_points()
        r = self.call("layers")["result"]
        self.assertEqual(r[0]["name"], "Точки")
        self.assertEqual(r[0]["features"], 2)
        f = self.call("features", layer=layer.id(), expression="\"name\" = 'Б'")["result"]
        self.assertEqual([x["name"] for x in f["features"]], ["Б"])
        self.assertTrue(f["features"][0]["geometry"].startswith("Point"))

    def test_layers_short_by_default(self):
        self.add_points()
        short = self.call("layers")["result"][0]
        self.assertNotIn("source", short)
        self.assertNotIn("fields", short)
        full = self.call("layers", details=True)["result"][0]
        self.assertEqual(full["fields"], ["name"])
        self.assertEqual(self.call("layers", search="точ")["result"][0]["name"], "Точки")
        self.assertEqual(self.call("layers", search="нет")["result"], [])

    def test_images_capped(self):
        from qgis.PyQt.QtGui import QImage

        self.add_points()
        r = self.call("render_map", width=2800, height=2000)["result"]
        img = QImage(r["png"])
        self.assertEqual((img.width(), img.height()), (1000, 714))
        os.remove(r["png"])

    def test_processing(self):
        layer = self.add_points()
        h = self.call("algorithm_help", algorithm="native:buffer")["result"]
        self.assertIn("DISTANCE", [p["name"] for p in h["parameters"]])
        r = self.call("run_algorithm", algorithm="native:buffer",
                      parameters={"INPUT": layer.id(), "DISTANCE": 10, "OUTPUT": "TEMPORARY_OUTPUT"})
        self.assertTrue(r["ok"], r)
        self.assertIn("OUTPUT", r["result"]["results"])
        r = self.call("run_algorithm", algorithm="native:buffer", parameters={"INPUT": "нет"})
        self.assertFalse(r["ok"])

    def test_render_map(self):
        self.add_points()
        r = self.call("render_map", width=200, height=100)
        self.assertTrue(r["ok"], r)
        with open(r["result"]["png"], "rb") as f:
            self.assertEqual(f.read(8), b"\x89PNG\r\n\x1a\n")
        os.remove(r["result"]["png"])

    def test_unsaved_project_is_kept(self):
        self.add_points()
        QgsProject.instance().setDirty(True)
        r = self.call("new_project")
        self.assertIn("несохранённые", r["error"])
        self.assertEqual(len(QgsProject.instance().mapLayers()), 1)

    def test_run_code_needs_permission(self):
        r = self.call("run_code", code="result = 1")
        self.assertIn("выключено", r["error"])
        QgsSettings().setValue(ALLOW_CODE, True)
        r = self.call("run_code", code="x = 20\nprint('привет')")["result"]
        self.assertTrue(r["ok"])
        self.assertIn("привет", r["output"])
        r = self.call("run_code", code="result = x + QgsProject.instance().count()")["result"]
        self.assertEqual(r["result"], 20)
        r = self.call("run_code", code="result = QDockWidget.__name__ + QAction.__name__")["result"]
        self.assertEqual(r["result"], "QDockWidgetQAction")  # окна и действия — без импорта
        r = self.call("run_code", code="1/0")["result"]
        self.assertFalse(r["ok"])
        self.assertIn("ZeroDivisionError", r["output"])

    def test_run_code_crash_chain_refused(self):
        QgsSettings().setValue(ALLOW_CODE, True)
        for code in ("fmt = leg.style(st).textFormat()",
                     "f = leg.style(QgsLegendStyle.Style.Title).textFormat().font()",
                     "f = leg.style( st )\n  .textFormat()"):
            r = self.call("run_code", code=code)
            self.assertIn("QgsLegendStyle(leg.style(st))", r["error"], code)
        r = self.call("run_code", code="s = QgsLegendStyle()\nfmt = QgsTextFormat(s.textFormat())\n"
                                       "result = fmt.font().family() is not None")["result"]
        self.assertTrue(r["result"], r["output"])

    def test_run_code_backs_up_unsaved_project(self):
        QgsSettings().setValue(ALLOW_CODE, True)
        QgsProject.instance().clear()
        self.assertNotIn("backup", self.call("run_code", code="result = 1")["result"])
        self.add_points()
        project = QgsProject.instance()
        project.setFileName(os.path.join(PROFILE, "проект.qgz"))
        project.setDirty(True)
        r = self.call("run_code", code="result = 2")["result"]
        self.assertTrue(os.path.isfile(r["backup"]), r)
        self.assertEqual(project.fileName(), os.path.join(PROFILE, "проект.qgz"))
        self.assertTrue(project.isDirty())
        check = QgsProject()
        self.assertTrue(check.read(r["backup"]))
        self.assertEqual(len(check.mapLayers()), 1)
        os.remove(r["backup"])

    def test_log_has_no_params(self):
        QgsSettings().setValue(ALLOW_CODE, True)
        self.call("run_code", code="secret = 'token=abc123'")
        text = json.dumps(self.call("log", limit=500)["result"], ensure_ascii=False)
        self.assertIn("Команда: run_code", text)
        self.assertNotIn("abc123", text)
        self.assertNotIn(self.bridge.token, text)

    def test_two_requests_one_connection(self):
        line = json.dumps({"cmd": "windows", "token": self.bridge.token}).encode() + b"\n"
        box = {}

        def worker():
            with socket.create_connection(("127.0.0.1", self.port), timeout=30) as s:
                s.sendall(line + line)
                data = b""
                while data.count(b"\n") < 2:
                    data += s.recv(65536)
                box["n"] = data.count(b"\n")

        t = threading.Thread(target=worker)
        t.start()
        while t.is_alive():
            app.processEvents()
            t.join(0.01)
        self.assertEqual(box["n"], 2)


class FakeIface:
    """Минимум iface, который трогает модуль: окно, панель, меню «Модули», строка сообщений."""

    def __init__(self):
        from qgis.PyQt.QtWidgets import QMainWindow, QMenu

        self.win = QMainWindow()
        self.plugin_menu = QMenu()
        self.menus = {}
        self.messages = []
        iface = self

        class Bar:
            def pushInfo(self, *a): iface.messages.append(a)
            pushWarning = pushMessage = pushInfo

        self.bar = Bar()

    def mainWindow(self): return self.win
    def addToolBar(self, name): return self.win.addToolBar(name)
    def pluginMenu(self): return self.plugin_menu
    def messageBar(self): return self.bar

    def addPluginToMenu(self, name, action):
        if name not in self.menus:
            self.menus[name] = self.plugin_menu.addMenu(name)
        self.menus[name].addAction(action)

    def removePluginMenu(self, name, action):
        self.menus[name].removeAction(action)


class PluginGuiTest(unittest.TestCase):
    def test_button_arrow_and_menu(self):
        from qgis.PyQt.QtWidgets import QToolBar, QToolButton

        from altan_mcp.plugin import AltanMcpPlugin

        QgsSettings().setValue("altan_mcp/enabled", False)
        QgsSettings().setValue("altan_mcp/port", 0)  # 9876 может быть занят настоящим QGIS
        iface = FakeIface()
        plugin = AltanMcpPlugin(iface)
        plugin.initGui()
        bar = iface.win.findChild(QToolBar, "AltanEcoToolbar")
        button = bar.widgetForAction(plugin.action)
        self.assertIsInstance(button, QToolButton)
        self.assertEqual(button.popupMode(), QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.assertIn(plugin.code_action, button.menu().actions())
        # в «Модулях» оба пункта — обычные, а не подменю
        items = list(iface.menus.values())[0].actions()
        self.assertEqual([a.text() for a in items], ["Связь с Claude", "Разрешить Claude выполнять код Python в QGIS"])
        self.assertTrue(all(a.menu() is None for a in items))
        plugin.code_action.setChecked(True)
        self.assertTrue(QgsSettings().value(ALLOW_CODE, False, type=bool))
        plugin.code_action.setChecked(False)
        plugin.action.setChecked(True)
        self.assertIsNotNone(plugin.bridge)
        plugin.unload()
        self.assertIsNone(plugin.bridge)
        self.assertEqual(list(iface.menus.values())[0].actions(), [])


class PluginLoadTest(unittest.TestCase):
    def test_metadata(self):
        import configparser

        cfg = configparser.ConfigParser()
        cfg.read(os.path.join(os.path.dirname(HERE), "altan_mcp", "metadata.txt"), encoding="utf-8")
        g = cfg["general"]
        self.assertEqual(g["author"], "Slider007")
        self.assertEqual(g["supportsQt6"], "True")


if __name__ == "__main__":
    result = unittest.main(exit=False, verbosity=2).result
    shutil.rmtree(PROFILE, ignore_errors=True)
    app.exitQgis()
    sys.exit(0 if result.wasSuccessful() else 1)
