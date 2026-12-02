# /// script
# requires-python = ">=3.10"
# dependencies = ["mcp>=1.3,<2"]
# ///
"""MCP-сервер для Claude: передаёт команды модулю «Связь с Claude» в открытом QGIS.

QGIS этот файл не загружает. Запускает его Claude:
    uv run --script <папка модуля>/mcp_server.py
Порт — переменная ALTAN_QGIS_PORT (по умолчанию 9876, как в модуле).
"""

import json
import os
import socket

from mcp.server.fastmcp import FastMCP, Image

PORT = int(os.environ.get("ALTAN_QGIS_PORT", "9876"))
TOKEN_FILE = os.environ.get("ALTAN_QGIS_TOKEN_FILE") or os.path.join(os.path.expanduser("~"), ".altan_mcp", "token")
TIMEOUT = 600  # долгие алгоритмы Processing

mcp = FastMCP(
    "qgis",
    instructions="Работа в открытом окне QGIS пользователя. Начинай с info. "
    "Пути — абсолютные. Проект пользователя не перезаписывай без его просьбы.",
)


def call(cmd, **params):
    try:
        with open(TOKEN_FILE, encoding="ascii") as f:
            token = f.read().strip()
    except OSError:
        raise RuntimeError("Нет ключа доступа: включите «Связь с Claude» в QGIS хотя бы раз — модуль создаст ключ")
    try:
        with socket.create_connection(("127.0.0.1", PORT), timeout=5) as sock:
            sock.settimeout(TIMEOUT)
            sock.sendall(json.dumps({"cmd": cmd, "token": token, "params": params}, ensure_ascii=False).encode("utf-8") + b"\n")
            data = b""
            while not data.endswith(b"\n"):
                chunk = sock.recv(1 << 16)
                if not chunk:
                    break
                data += chunk
    except ConnectionRefusedError:
        raise RuntimeError("QGIS не отвечает: откройте QGIS и включите «Модули → Альтан-Эко → Связь с Claude»")
    except socket.timeout:
        raise RuntimeError("QGIS не ответил за отведённое время (команда {})".format(cmd))
    if not data:
        raise RuntimeError("QGIS закрыл соединение без ответа")
    answer = json.loads(data.decode("utf-8"))
    if not answer.get("ok"):
        raise RuntimeError(answer.get("error", "неизвестная ошибка"))
    return answer["result"]


@mcp.tool()
def info() -> dict:
    """Версия QGIS, профиль, файл и СК проекта, включённые модули, разрешено ли выполнять код."""
    return call("info")


@mcp.tool()
def layers(details: bool = False, search: str = "") -> list:
    """Слои проекта в порядке дерева: id, имя, видимость, СК, геометрия, число объектов.
    details — ещё источник, провайдер и поля (длинно: в большом проекте лучше вместе с search).
    search — часть имени слоя."""
    return call("layers", details=details, search=search or None)


@mcp.tool()
def features(layer: str, limit: int = 20, expression: str = "") -> dict:
    """Объекты векторного слоя (id или имя слоя): атрибуты и геометрия WKT. expression — фильтр QGIS."""
    return call("features", layer=layer, limit=limit, expression=expression or None)


@mcp.tool()
def log(limit: int = 50, tag: str = "") -> list:
    """Последние сообщения журнала QGIS (ошибки Python модулей — тег «Python error»)."""
    return call("log", limit=limit, tag=tag or None)


@mcp.tool()
def windows() -> list:
    """Открытые окна QGIS: заголовок, класс, активно ли."""
    return call("windows")


@mcp.tool()
def new_project(force: bool = False) -> str:
    """Новый пустой проект. Если есть несохранённые изменения — ошибка, пока не передан force."""
    return call("new_project", force=force)


@mcp.tool()
def open_project(path: str, force: bool = False) -> dict:
    """Открыть проект .qgz/.qgs. Несохранённые изменения текущего — только с force."""
    return call("open_project", path=path, force=force)


@mcp.tool()
def save_project(path: str = "") -> dict:
    """Сохранить проект в его файл или в path."""
    return call("save_project", path=path or None)


@mcp.tool()
def add_layer(path: str, name: str = "", provider: str = "") -> dict:
    """Добавить слой из файла или URI. provider пустой — сам выберет ogr или gdal; иначе wms, memory, delimitedtext…"""
    return call("add_layer", path=path, name=name or None, provider=provider or None)


@mcp.tool()
def remove_layer(layer: str) -> str:
    """Убрать слой из проекта (файл не удаляется)."""
    return call("remove_layer", layer=layer)


@mcp.tool()
def zoom_to_layer(layer: str) -> str:
    """Приблизить карту к слою."""
    return call("zoom_to_layer", layer=layer)


@mcp.tool()
def algorithms(search: str = "") -> list:
    """Алгоритмы Processing, в id или названии которых есть search (до 200)."""
    return call("algorithms", search=search)


@mcp.tool()
def algorithm_help(algorithm: str) -> dict:
    """Параметры и выходы алгоритма Processing по id (например native:buffer)."""
    return call("algorithm_help", algorithm=algorithm)


@mcp.tool()
def run_algorithm(algorithm: str, parameters: dict, load_results: bool = False) -> dict:
    """Запустить алгоритм Processing. Временный результат — 'TEMPORARY_OUTPUT'; load_results — добавить в проект."""
    return call("run_algorithm", algorithm=algorithm, parameters=parameters, load_results=load_results)


@mcp.tool()
def render_map(width: int = 1000, height: int = 700, layer: str = "") -> Image:
    """Картинка карты: как на экране QGIS или по охвату слоя layer. Длинная сторона — не больше 1000 пикселей."""
    return Image(path=call("render_map", width=width, height=height, layer=layer or None)["png"])


@mcp.tool()
def screenshot(window: str = "") -> Image:
    """Снимок окна QGIS по части заголовка (пусто — активное окно), до 1000 пикселей. Для проверки окон модулей."""
    return Image(path=call("screenshot", window=window or None)["png"])


@mcp.tool()
def reload_plugin(plugin: str) -> str:
    """Перезагрузить включённый модуль QGIS после правки его кода (id = имя папки модуля)."""
    return call("reload_plugin", plugin=plugin)


@mcp.tool()
def run_code(code: str) -> dict:
    """Выполнить код PyQGIS в QGIS (если пользователь разрешил в меню). Доступны iface и qgis.core.
    Вывод print возвращается; значение переменной result — тоже. Переменные сохраняются между вызовами.
    Несохранённый проект перед выполнением копируется в .qgz (путь — в поле backup ответа).
    Нельзя .style(…).textFormat() (роняет QGIS 4): s = QgsLegendStyle(leg.style(st)), затем s.textFormat()."""
    return call("run_code", code=code)


if __name__ == "__main__":
    mcp.run()
