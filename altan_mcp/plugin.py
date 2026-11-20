import os

from qgis.core import Qgis, QgsSettings
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import QMenu, QToolButton

from . import altan_toolbar
from .commands import ALLOW_CODE, SETTINGS

try:  # Qt6 / QGIS 4: QAction живёт в QtGui
    from qgis.PyQt.QtGui import QAction
except ImportError:  # Qt5 / QGIS 3
    from qgis.PyQt.QtWidgets import QAction

PLUGIN_DIR = os.path.dirname(__file__)
ENABLED = SETTINGS + "enabled"


class AltanMcpPlugin:
    def __init__(self, iface):
        self.iface = iface
        self.action = None
        self.code_action = None
        self.menu = None
        self.bridge = None

    def initGui(self):
        win = self.iface.mainWindow()
        self.action = QAction(QIcon(os.path.join(PLUGIN_DIR, "icon.svg")), "Связь с Claude", win)
        self.action.setCheckable(True)
        self.action.setToolTip("Связь с Claude: включена — Claude видит проект и может работать в QGIS "
                               "(только с этого компьютера)")
        self.action.toggled.connect(self.set_enabled)

        self.code_action = QAction("Разрешить Claude выполнять код Python в QGIS", win)
        self.code_action.setCheckable(True)
        self.code_action.setChecked(QgsSettings().value(ALLOW_CODE, False, type=bool))
        self.code_action.setToolTip("Claude сможет выполнить в QGIS любой код Python: "
                                    "включайте только на время работы с модулями")
        self.code_action.toggled.connect(self.set_code_allowed)

        # стрелка у кнопки на панели: разрешение на код рядом со связью, а не только в меню «Модули».
        # Меню ставится кнопке, а не действию: у действия с меню пункт в «Модулях» стал бы подменю.
        self.menu = QMenu(win)
        self.menu.addAction(self.code_action)
        bar = altan_toolbar.add_action(self.iface, self.action)
        button = bar.widgetForAction(self.action)
        if isinstance(button, QToolButton):
            button.setMenu(self.menu)
            button.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        altan_toolbar.add_to_menu(self.iface, self.action)
        altan_toolbar.add_to_menu(self.iface, self.code_action)
        # связь включается сама, если была включена при закрытии QGIS
        if QgsSettings().value(ENABLED, False, type=bool):
            self.action.setChecked(True)

    def unload(self):
        self._stop()
        for action in (self.action, self.code_action):
            if action:
                altan_toolbar.remove_from_menu(self.iface, action)
                altan_toolbar.remove_action(self.iface, action)
                action.deleteLater()
        self.action = self.code_action = None
        if self.menu:
            self.menu.deleteLater()
            self.menu = None

    def set_enabled(self, on):
        bar = self.iface.messageBar()
        if not on:
            self._stop()
            QgsSettings().setValue(ENABLED, False)
            bar.pushInfo("Связь с Claude", "Выключена")
            return
        from .server import DEFAULT_PORT, Bridge

        port = QgsSettings().value(SETTINGS + "port", DEFAULT_PORT, type=int)
        self.bridge = Bridge(self.iface)
        if not self.bridge.start(port):
            self._stop()
            self.action.blockSignals(True)
            self.action.setChecked(False)
            self.action.blockSignals(False)
            bar.pushWarning("Связь с Claude", "Порт {} занят: возможно, связь уже включена в другом окне QGIS. "
                            "Закройте её там и включите снова".format(port))
            return
        QgsSettings().setValue(ENABLED, True)
        bar.pushMessage("Связь с Claude", "Включена: Claude может работать в этом окне QGIS", Qgis.MessageLevel.Success, 5)

    def set_code_allowed(self, on):
        QgsSettings().setValue(ALLOW_CODE, bool(on))
        if on:
            self.iface.messageBar().pushWarning(
                "Связь с Claude", "Claude может выполнять код Python в QGIS. Выключите, когда закончите")
        else:
            self.iface.messageBar().pushInfo("Связь с Claude", "Выполнение кода выключено")

    def _stop(self):
        if self.bridge:
            self.bridge.stop()
            self.bridge.deleteLater()
            self.bridge = None
