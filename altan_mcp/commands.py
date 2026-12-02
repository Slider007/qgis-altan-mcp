"""Команды, которые Claude присылает в QGIS. Каждая — метод Commands, имя метода = имя команды.

Выполняются в главном потоке QGIS. iface может быть None (тесты, qgis_process): тогда
команды, которым нужно окно QGIS, отвечают понятной ошибкой.
"""

import contextlib
import io
import os
import re
import tempfile
import time
import traceback

from qgis.core import (
    Qgis,
    QgsApplication,
    QgsCoordinateTransform,
    QgsExpression,
    QgsFeatureRequest,
    QgsMapLayer,
    QgsMapRendererParallelJob,
    QgsMapSettings,
    QgsProcessingFeedback,
    QgsProject,
    QgsRasterLayer,
    QgsRectangle,
    QgsSettings,
    QgsVectorLayer,
    QgsWkbTypes,
)
from qgis.PyQt.QtCore import QSize, Qt
from qgis.PyQt.QtWidgets import QApplication

SETTINGS = "altan_mcp/"
ALLOW_CODE = SETTINGS + "allow_code"
OUT_DIR = os.path.join(tempfile.gettempdir(), "altan_mcp")
MAX_IMAGE = 1000  # длинная сторона картинки для Claude: больше — дороже, а видно не лучше
BACKUPS = 10  # сколько резервных копий проекта держать в OUT_DIR/backup

# Цепочки, на которых QGIS 4 падает (SIGSEGV, 02.12.2026): style() отдаёт временную копию,
# textFormat() — ссылку на её поле, копия удаляется раньше, чем ссылкой воспользовались.
CRASH_CHAIN = re.compile(r"\.style\s*\((?:[^()]|\([^()]*\))*\)\s*\.textFormat\s*\(")
CRASH_HINT = ("Код не выполнен: цепочка «.style(…).textFormat()» роняет QGIS 4 (ссылка на поле временной копии). "
              "Менять: s = QgsLegendStyle(leg.style(st)); s.setTextFormat(fmt); leg.setStyle(st, s). "
              "Читать: s = QgsLegendStyle(leg.style(st)); fmt = QgsTextFormat(s.textFormat())")


class CommandError(Exception):
    """Ошибка, текст которой показывается Claude как есть."""


def code_allowed():
    return QgsSettings().value(ALLOW_CODE, False, type=bool)


def _out_png(prefix):
    os.makedirs(OUT_DIR, exist_ok=True)
    return tempfile.mkstemp(prefix=prefix, suffix=".png", dir=OUT_DIR)[1]


def _layer(ref):
    project = QgsProject.instance()
    layer = project.mapLayer(ref) if ref else None
    if layer is None:
        found = project.mapLayersByName(ref or "")
        layer = found[0] if found else None
    if layer is None:
        names = [lyr.name() for lyr in project.mapLayers().values()]
        raise CommandError("Слой «{}» не найден. Слои проекта: {}".format(ref, ", ".join(names) or "нет"))
    return layer


def _layer_info(layer, details=False):
    """Коротко — то, что нужно почти всегда; details — ещё источник, провайдер и поля."""
    node = QgsProject.instance().layerTreeRoot().findLayer(layer.id())
    info = {
        "id": layer.id(),
        "name": layer.name(),
        "visible": bool(node and node.isVisible()),
        "crs": layer.crs().authid() or layer.crs().description(),
    }
    if isinstance(layer, QgsVectorLayer):
        info["geometry"] = QgsWkbTypes.displayString(layer.wkbType())
        info["features"] = layer.featureCount()
    else:
        info["geometry"] = "raster" if layer.type() == QgsMapLayer.LayerType.RasterLayer else "other"
    if not layer.isValid():
        info["valid"] = False
    if details:
        info["provider"] = layer.providerType()
        info["source"] = layer.source()
        if isinstance(layer, QgsVectorLayer):
            info["fields"] = [f.name() for f in layer.fields()]
    return info


def _plain(value):
    """Значение атрибута или результата Processing → то, что переживёт JSON."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, QgsMapLayer):
        return {"layer": value.name(), "id": value.id(), "source": value.source()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if hasattr(value, "isNull") and value.isNull():  # NULL QVariant в QGIS 3
        return None
    return str(value)


def _backup_project():
    """Несохранённый проект → копия .qgz во временной папке (если код уронит QGIS). Путь или None.

    QgsProject.write(path) переименовывает проект, поэтому имя и «изменён» возвращаются.
    MemoryLayerSaver пишет слои в памяти в копию и сбрасывает свой флаг — флаг тоже возвращается,
    иначе при настоящем сохранении он может не записать изменения слоёв.
    """
    import qgis.utils

    project = QgsProject.instance()
    if not project.isDirty():
        return None
    folder = os.path.join(OUT_DIR, "backup")
    os.makedirs(folder, exist_ok=True)
    name = os.path.splitext(os.path.basename(project.fileName()))[0] or "project"
    path = os.path.join(folder, "{}_{}.qgz".format(name, time.strftime("%Y%m%d_%H%M%S")))
    saver = qgis.utils.plugins.get("MemoryLayerSaver")
    flag = getattr(saver, "has_modified_layers", None)
    old = project.fileName()
    try:
        ok = project.write(path)
    finally:
        project.setFileName(old)
        project.setDirty(True)
        if flag is not None:
            saver.has_modified_layers = flag
    copies = sorted((os.path.join(folder, f) for f in os.listdir(folder)), key=os.path.getmtime)
    for f in copies[:-BACKUPS]:
        os.remove(f)
    return path if ok else None


class Commands:
    def __init__(self, iface=None):
        self.iface = iface
        self.namespace = None  # переменные run_code живут между вызовами

    def run(self, name, params):
        method = getattr(self, "cmd_" + str(name), None)
        if method is None:
            raise CommandError("Неизвестная команда «{}». Есть: {}".format(name, ", ".join(self.names())))
        return method(**(params or {}))

    @classmethod
    def names(cls):
        return sorted(n[4:] for n in dir(cls) if n.startswith("cmd_"))

    def _need_iface(self):
        if self.iface is None:
            raise CommandError("Команда работает только в окне QGIS, а QGIS запущен без интерфейса")
        return self.iface

    # --- сведения ---

    def cmd_info(self):
        import qgis.utils

        project = QgsProject.instance()
        return {
            "qgis_version": Qgis.version(),
            "profile": QgsApplication.qgisSettingsDirPath(),
            "project_file": project.fileName(),
            "project_crs": project.crs().authid(),
            "project_modified": project.isDirty(),
            "layer_count": len(project.mapLayers()),
            "active_plugins": sorted(qgis.utils.active_plugins),
            "code_allowed": code_allowed(),
            "commands": self.names(),
        }

    def cmd_layers(self, details=False, search=None):
        """Слои в порядке дерева; search — часть имени (без учёта регистра)."""
        text = (search or "").lower()
        root = QgsProject.instance().layerTreeRoot()
        return [_layer_info(node.layer(), details) for node in root.findLayers()
                if node.layer() and text in node.layer().name().lower()]

    def cmd_features(self, layer, limit=20, expression=None):
        lyr = _layer(layer)
        if not isinstance(lyr, QgsVectorLayer):
            raise CommandError("«{}» — не векторный слой".format(lyr.name()))
        request = QgsFeatureRequest()
        if expression:
            expr = QgsExpression(expression)
            if expr.hasParserError():
                raise CommandError("Ошибка в выражении: " + expr.parserErrorString())
            request.setFilterExpression(expression)
        request.setLimit(int(limit))
        names = [f.name() for f in lyr.fields()]
        rows = []
        for feat in lyr.getFeatures(request):
            row = {"fid": feat.id()}
            row.update({n: _plain(v) for n, v in zip(names, feat.attributes())})
            geom = feat.geometry()
            wkt = "" if geom is None or geom.isNull() else geom.asWkt(3)
            row["geometry"] = wkt if len(wkt) <= 300 else wkt[:300] + "…"
            rows.append(row)
        return {"layer": lyr.name(), "total": lyr.featureCount(), "features": rows}

    def cmd_log(self, limit=50, tag=None):
        """Последние сообщения журнала QGIS (их собирает server.Bridge)."""
        from .server import LOG

        items = [m for m in LOG if not tag or m["tag"] == tag]
        return items[-int(limit):]

    def cmd_windows(self):
        return [
            {"title": w.windowTitle(), "class": type(w).__name__, "active": w is QApplication.activeWindow()}
            for w in QApplication.topLevelWidgets()
            if w.isVisible() and w.windowTitle()
        ]

    # --- проект и слои ---

    def _check_unsaved(self, force):
        if QgsProject.instance().isDirty() and not force:
            raise CommandError("В текущем проекте есть несохранённые изменения. "
                               "Сохраните его (save_project) или повторите с force=true")

    def cmd_new_project(self, force=False):
        self._check_unsaved(force)
        QgsProject.instance().clear()
        return "Создан пустой проект"

    def cmd_open_project(self, path, force=False):
        if not os.path.isfile(path):
            raise CommandError("Файл не найден: " + path)
        self._check_unsaved(force)
        if not QgsProject.instance().read(path):
            raise CommandError("QGIS не смог открыть проект: " + QgsProject.instance().error())
        return {"opened": path, "layers": len(QgsProject.instance().mapLayers())}

    def cmd_save_project(self, path=None):
        project = QgsProject.instance()
        if not path and not project.fileName():
            raise CommandError("У проекта нет файла: укажите path")
        ok = project.write(path) if path else project.write()
        if not ok:
            raise CommandError("Не удалось сохранить проект: " + project.error())
        return {"saved": project.fileName()}

    def cmd_add_layer(self, path, name=None, provider=None):
        name = name or os.path.splitext(os.path.basename(path))[0] or path
        if provider in (None, "ogr", "memory", "delimitedtext", "postgres", "wfs", "spatialite"):
            layer = QgsVectorLayer(path, name, provider or "ogr")
            if not layer.isValid() and provider is None:
                layer = QgsRasterLayer(path, name)
        else:
            layer = QgsRasterLayer(path, name, provider)
        if not layer.isValid():
            raise CommandError("QGIS не открыл источник как слой: " + path)
        QgsProject.instance().addMapLayer(layer)
        return _layer_info(layer)

    def cmd_remove_layer(self, layer):
        lyr = _layer(layer)
        name = lyr.name()
        QgsProject.instance().removeMapLayer(lyr.id())
        return "Слой «{}» убран из проекта (файл не тронут)".format(name)

    def cmd_zoom_to_layer(self, layer):
        canvas = self._need_iface().mapCanvas()
        lyr = _layer(layer)
        tr = QgsCoordinateTransform(lyr.crs(), canvas.mapSettings().destinationCrs(), QgsProject.instance())
        canvas.setExtent(tr.transformBoundingBox(lyr.extent()))
        canvas.refresh()
        return "Карта приближена к слою «{}»".format(lyr.name())

    # --- Processing ---

    def cmd_algorithms(self, search=""):
        text = (search or "").lower()
        return [
            {"id": alg.id(), "name": alg.displayName()}
            for alg in QgsApplication.processingRegistry().algorithms()
            if text in alg.id().lower() or text in alg.displayName().lower()
        ][:200]

    def cmd_algorithm_help(self, algorithm):
        alg = QgsApplication.processingRegistry().algorithmById(algorithm)
        if alg is None:
            raise CommandError("Алгоритм не найден: {}. Найдите id командой algorithms".format(algorithm))
        return {
            "id": alg.id(),
            "name": alg.displayName(),
            "help": alg.shortHelpString(),
            "parameters": [
                {
                    "name": p.name(),
                    "description": p.description(),
                    "type": p.type(),
                    "default": _plain(p.defaultValue()),
                    "optional": bool(p.flags() & Qgis.ProcessingParameterFlag.Optional),
                }
                for p in alg.parameterDefinitions()
            ],
            "outputs": [o.name() for o in alg.outputDefinitions()],
        }

    def cmd_run_algorithm(self, algorithm, parameters=None, load_results=False):
        import processing

        feedback = QgsProcessingFeedback()
        run = processing.runAndLoadResults if load_results else processing.run
        try:
            result = run(algorithm, parameters or {}, feedback=feedback)
        except Exception as e:  # noqa: BLE001 — ошибку Processing отдаём Claude текстом
            raise CommandError("Алгоритм {} не выполнен: {}\n{}".format(algorithm, e, feedback.textLog()))
        return {"results": _plain(result), "log": feedback.textLog()[-4000:]}

    # --- картинки ---

    def cmd_render_map(self, width=MAX_IMAGE, height=700, layer=None):
        project = QgsProject.instance()
        if self.iface is not None:
            settings = QgsMapSettings(self.iface.mapCanvas().mapSettings())
        else:
            settings = QgsMapSettings()
            settings.setLayers(project.layerTreeRoot().checkedLayers())
            settings.setDestinationCrs(project.crs())
        k = min(1.0, float(MAX_IMAGE) / max(int(width), int(height)))
        settings.setOutputSize(QSize(int(int(width) * k), int(int(height) * k)))
        layers = [_layer(layer)] if layer else (settings.layers() if self.iface is None else [])
        if layers:
            extent = QgsRectangle()
            for lyr in layers:
                tr = QgsCoordinateTransform(lyr.crs(), settings.destinationCrs(), project)
                extent.combineExtentWith(tr.transformBoundingBox(lyr.extent()))
            settings.setExtent(extent.buffered(max(extent.width(), extent.height()) * 0.03))
        job = QgsMapRendererParallelJob(settings)
        job.start()
        job.waitForFinished()
        path = _out_png("map_")
        job.renderedImage().save(path, "PNG")
        return {"png": path}

    def cmd_screenshot(self, window=None):
        """Снимок окна: по части заголовка, иначе активное окно, иначе главное окно QGIS."""
        target = None
        if window:
            for w in QApplication.topLevelWidgets():
                if w.isVisible() and window.lower() in w.windowTitle().lower():
                    target = w
                    break
            if target is None:
                raise CommandError("Окно «{}» не найдено; открытые окна — команда windows".format(window))
        else:
            target = QApplication.activeWindow() or (self.iface.mainWindow() if self.iface else None)
        if target is None:
            raise CommandError("Нет открытого окна для снимка")
        path = _out_png("window_")
        pix = target.grab()
        if max(pix.width(), pix.height()) > MAX_IMAGE:
            pix = pix.scaled(MAX_IMAGE, MAX_IMAGE, Qt.AspectRatioMode.KeepAspectRatio,
                             Qt.TransformationMode.SmoothTransformation)
        pix.save(path, "PNG")
        return {"png": path, "title": target.windowTitle()}

    # --- разработка модулей ---

    def cmd_reload_plugin(self, plugin):
        import qgis.utils

        if plugin not in qgis.utils.plugins:
            raise CommandError("Модуль «{}» не загружен. Загружены: {}".format(
                plugin, ", ".join(sorted(qgis.utils.plugins))))
        if plugin == "altan_mcp":
            raise CommandError("Связь с Claude не может перезагрузить сама себя")
        qgis.utils.reloadPlugin(plugin)
        return "Модуль «{}» перезагружен".format(plugin)

    def cmd_run_code(self, code):
        if not code_allowed():
            raise CommandError("Выполнение кода выключено. Включить: «Модули → Альтан-Эко → "
                               "Разрешить Claude выполнять код Python в QGIS»")
        if self.namespace is None:
            self.namespace = {"iface": self.iface}
            exec("from qgis.core import *\nfrom qgis.gui import *\nfrom qgis.PyQt.QtCore import *\n"
                 "from qgis.PyQt.QtGui import *\nfrom qgis.PyQt.QtWidgets import *", self.namespace)
        if CRASH_CHAIN.search(code):
            raise CommandError(CRASH_HINT)
        backup = _backup_project()
        self.namespace.pop("result", None)
        out = io.StringIO()
        ok = True
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                exec(compile(code, "<claude>", "exec"), self.namespace)
            except Exception:  # noqa: BLE001 — трассировка нужна Claude для исправления кода
                ok = False
                traceback.print_exc()
        answer = {"ok": ok, "output": out.getvalue()[-20000:], "result": _plain(self.namespace.get("result"))}
        if backup:
            answer["backup"] = backup
        return answer
