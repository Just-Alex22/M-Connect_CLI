#!/usr/bin/env python3
# -*- coding: utf-8 -*-

# M-Connect CLI
# Copyright (C) 2026 Appleton S.A. & Co.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/gpl-3.0.en.html>.


import sys
import time
import os
import platform
import threading
import asyncio
import json
import shutil
import textwrap
import re
import subprocess
import atexit
import ssl

from dbus_next.aio import MessageBus
from identity import build_client_ssl_context, fingerprint_from_der, local_fingerprint, identity_info, IDENTITY_DIR
from trust import is_trusted, trusted_addresses, list_trusted, get_trusted_fingerprint, has_trusted_certificate, TRUST_PATH
from prompt_toolkit import PromptSession
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.history import FileHistory, InMemoryHistory
from prompt_toolkit.lexers import Lexer
from prompt_toolkit.shortcuts import CompleteStyle
from prompt_toolkit.styles import Style

ENGINE_BUS_NAME = "com.appleton.MConnect"
ENGINE_OBJECT_PATH = "/com/appleton/MConnect/Engine"
ENGINE_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "engine.py")
ENGINE_LOG_PATH = os.path.expanduser("~/.mconnect_engine.log")
HISTORY_PATH = os.path.expanduser("~/.mconnect_history")
DISCOVERY_PORT = 17160
EXEC_PORT = 17161
PHONE_DEVICE_PORT = 17162
MAN_INDENT = 7

engine_process = None


class Palette:
    RESET = "\033[0m"
    BOLD = "\033[1m"

    TITLE = "\033[38;2;198;160;246m"
    TEXT = "\033[38;2;202;211;245m"
    MUTED = "\033[38;2;110;115;141m"
    ACCENT = "\033[38;2;125;196;228m"
    LINK = "\033[38;2;138;173;244m"
    SUCCESS = "\033[38;2;166;218;149m"
    ERROR = "\033[38;2;237;135;150m"
    WARNING = "\033[38;2;238;212;159m"


PROMPT_STYLE = Style.from_dict({
    "prompt-title": "bold #c6a0f6",
    "prompt-arrow": "#7dc4e4",
    "command-valid": "#a6da95",
})


def colorize(text, color):
    return f"{color}{text}{Palette.RESET}"


def clear_screen():
    os.system('cls' if os.name == 'nt' else 'clear')


def _spinner_thread(message):
    stop_event = threading.Event()

    def spin():
        chars = ['-', '/', '|', '\\']
        i = 0
        label = colorize(message, Palette.WARNING)
        while not stop_event.is_set():
            char = chars[i % len(chars)]
            sys.stdout.write(f"\r{label} {char}")
            sys.stdout.flush()
            time.sleep(0.1)
            i += 1
        sys.stdout.write(f"\r{' ' * (len(message) + 2)}\r")
        sys.stdout.flush()

    thread = threading.Thread(target=spin)
    thread.start()
    return stop_event, thread


async def with_spinner(message, coro, min_duration=0.6):
    stop_event, thread = _spinner_thread(message)
    start_time = time.time()

    try:
        return await coro
    finally:
        elapsed = time.time() - start_time
        if elapsed < min_duration:
            await asyncio.sleep(min_duration - elapsed)
        stop_event.set()
        thread.join()


class EngineUnavailable(Exception):
    pass


class ExitRequested(Exception):
    pass


class EngineClient:
    def __init__(self):
        self._bus = None
        self._interface = None

    async def _connect(self):
        self._bus = await MessageBus().connect()
        introspection = await self._bus.introspect(ENGINE_BUS_NAME, ENGINE_OBJECT_PATH)
        obj = self._bus.get_proxy_object(ENGINE_BUS_NAME, ENGINE_OBJECT_PATH, introspection)
        self._interface = obj.get_interface(ENGINE_BUS_NAME)

    async def _call(self, method_name, *args):
        last_error = None
        for attempt in range(2):
            try:
                if self._interface is None:
                    await self._connect()
                return await getattr(self._interface, method_name)(*args)
            except Exception as e:
                last_error = e
                self._bus = None
                self._interface = None
        raise EngineUnavailable(str(last_error)) from last_error

    async def discover(self):
        return await self._call("call_discover")

    async def device_get(self, address, category, field, extra=""):
        raw = await self._call("call_device_get", address, category, field, extra)
        return json.loads(raw)

    async def device_set(self, address, category, value):
        raw = await self._call("call_device_set", address, category, value)
        return json.loads(raw)

    async def device_file(self, address, local_path, subdir=""):
        raw = await self._call("call_device_file", address, local_path, subdir)
        return json.loads(raw)

    async def get_fingerprint(self, address, port):
        raw = await self._call("call_get_fingerprint", address, port)
        return json.loads(raw)

    async def get_trusted_fingerprint(self, address):
        raw = await self._call("call_get_trusted_fingerprint", address)
        return json.loads(raw).get("fingerprint")

    async def trust_device(self, address, fingerprint):
        raw = await self._call("call_trust_device", address, fingerprint)
        return json.loads(raw)

    async def pair_device(self, address):
        raw = await self._call("call_pair_device", address)
        return json.loads(raw)

    async def unpair_device(self, address):
        raw = await self._call("call_unpair_device", address)
        return json.loads(raw)

    async def ping_device(self, address):
        raw = await self._call("call_ping_device", address)
        return json.loads(raw)

    async def get_status(self):
        raw = await self._call("call_get_status")
        return json.loads(raw)

def stop_engine():
    global engine_process
    if engine_process and engine_process.poll() is None:
        engine_process.terminate()
        try:
            engine_process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            engine_process.kill()


async def ensure_engine(client):
    global engine_process

    try:
        await client.discover()
        return True
    except EngineUnavailable:
        pass

    if not os.path.exists(ENGINE_SCRIPT):
        print(colorize(f"No se encontró engine.py en {ENGINE_SCRIPT}, inicialo manualmente", Palette.ERROR))
        return False

    log_file = open(ENGINE_LOG_PATH, "a")
    engine_process = subprocess.Popen(
        [sys.executable, ENGINE_SCRIPT],
        stdout=log_file,
        stderr=log_file,
    )
    atexit.register(stop_engine)

    for _ in range(20):
        try:
            await client.discover()
            return True
        except EngineUnavailable:
            pass
        if engine_process.poll() is not None:
            print(colorize(f"engine.py se cerró antes de tiempo, revisá {ENGINE_LOG_PATH}", Palette.ERROR))
            return False
        await asyncio.sleep(0.25)

    print(colorize(f"engine.py no arrancó a tiempo, revisá {ENGINE_LOG_PATH}", Palette.ERROR))
    return False


async def confirm_fingerprint(ip, fingerprint):
    print(colorize(f"Dispositivo nuevo en {ip}.", Palette.WARNING))
    print(colorize(f"Fingerprint: {fingerprint}", Palette.TITLE))
    print(colorize("Confirmá en el otro dispositivo que este fingerprint coincide antes de aceptar.", Palette.MUTED))

    loop = asyncio.get_event_loop()
    answer = await loop.run_in_executor(None, input, "¿Confiar en este dispositivo? [s/N] ")
    return answer.strip().lower() in ("s", "si", "sí", "y", "yes")


def get_python_version():
    return platform.python_version()


def print_splash():
    clear_screen()
    print(colorize("\nM-Connect CLI v0.0-demo", Palette.BOLD + Palette.TITLE))
    print(colorize("Copyright (C) 2025-2026 Appleton S.A. & Co.\n", Palette.MUTED))
    print(colorize("Código fuente: ", Palette.MUTED) + colorize("https://github.com/Just-Alex22/M-Connect_CLI", Palette.LINK))
    print(colorize("Documentación: ", Palette.MUTED) + colorize("https://github.com/Just-Alex22/M-Connect_CLI/wiki\n", Palette.LINK))
    print(colorize("Este programa es software libre: usted puede redistribuirlo y/o modificarlo bajo los términos de la \nLicencia Pública General de GNU publicada por la Free Software Foundation, ya sea la versión 3 de \nla Licencia, o (a su elección) cualquier versión posterior...\n", Palette.MUTED))
    print(colorize("M-Connect se distribuye SIN NINGUNA GARANTÍA, en la medida permitida por la ley aplicable.\n\n", Palette.MUTED))


STATE_COLORS = {
    "disponible": Palette.SUCCESS,
    "no disponible": Palette.ERROR,
    "conectado": Palette.SUCCESS,
}


def colorize_cell(header, value):
    if header.upper() == "ESTADO":
        color = STATE_COLORS.get(value.lower(), Palette.WARNING)
        return colorize(value, color)
    return colorize(value, Palette.TEXT)


def print_table(headers, rows):
    widths = [len(header) for header in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    header_line = "  ".join(
        colorize(header.ljust(widths[i]), Palette.BOLD + Palette.ACCENT)
        for i, header in enumerate(headers)
    )
    print(header_line)

    for row in rows:
        cells = []
        for i, cell in enumerate(row):
            colored = colorize_cell(headers[i], cell) + " " * (widths[i] - len(cell))
            cells.append(colored)
        print("  ".join(cells))

CATEGORY_TO_WIRE = {
    "bateria": "battery",
    "volumen": "volume",
    "multimedia": "multimedia",
    "dispositivo": "device",
    "almacenamiento": "storage",
    "notificaciones": "notifications",
    "encontrar": "find",
}

MULTIMEDIA_VALUE_TO_WIRE = {
    "reproducir": "play",
    "pausar": "pause",
    "siguiente": "next",
    "anterior": "previous",
}

DEVICE_GET_FIELDS = {
    "bateria": {
        "porcentaje-actual": "Nivel de carga de la batería, en porcentaje.",
    },
    "volumen": {
        "porcentaje-actual": "Nivel de volumen multimedia, en porcentaje.",
    },
    "multimedia": {
        "reproduciendo-actual": "Título, artista, estado y fuente del reproductor activo.",
    },
    "dispositivo": {
        "informacion": "Modelo, fabricante y versión de Android.",
    },
    "almacenamiento": {
        "espacio-libre": "Espacio libre en el almacenamiento interno del dispositivo, en MB.",
    },
    "notificaciones": {
        "actual": "Las notificaciones que se muestran actualmente en el celular.",
    },
}

DEVICE_SET_VALUES = {
    "volumen": {
        "usage": "<0-100>",
        "choices": [],
        "description": "Ajusta el volumen multimedia, en porcentaje.",
    },
    "multimedia": {
        "usage": "reproducir|pausar|siguiente|anterior",
        "choices": ["reproducir", "pausar", "siguiente", "anterior"],
        "description": "Controla el reproductor multimedia activo.",
    },
    "encontrar": {
        "usage": "sonar",
        "choices": ["sonar"],
        "description": "Hace sonar el dispositivo al volumen máximo de alarma y vibra 10 segundos.",
    },
}

COMMAND_DOCS = {
    "ayuda": {
        "synopsis": ["ayuda [comando]"],
        "summary": "muestra el manual, o la página de un comando",
        "description": [
            "Sin argumentos, imprime la lista de comandos disponibles. Si se da un nombre de comando, imprime su sinopsis, descripción y ejemplos de uso.",
            "Presioná TAB en cualquier momento para completar nombres de comandos y argumentos, y usá las flechas ARRIBA y ABAJO para navegar comandos anteriores.",
        ],
        "sections": [],
        "examples": [
            ("ayuda obtener-dispositivo", "Muestra la página de manual de obtener-dispositivo."),
        ],
    },
    "descubrir": {
        "synopsis": ["descubrir"],
        "summary": "lista los dispositivos que se anuncian en la red",
        "description": [
            "Le pregunta al engine de M-Connect qué dispositivos escuchó en la red local. Un dispositivo desaparece de la lista unos segundos después de dejar de anunciarse.",
            "El engine (engine.py) arranca automáticamente cuando se inicia la CLI.",
        ],
        "sections": [],
        "examples": [
            ("descubrir", "Imprime una tabla con el nombre y la dirección de cada dispositivo encontrado."),
        ],
    },
    "conectar": {
        "synopsis": ["conectar <ip>"],
        "summary": "selecciona y verifica el dispositivo con el que hablan los comandos siguientes",
        "description": [
            f"Se conecta por TLS al puerto {PHONE_DEVICE_PORT} de <ip> (donde escucha la app M-Connect) y, la primera vez, muestra el fingerprint del dispositivo para que lo confirmes. Después completa el emparejamiento mutuo: el dispositivo pide su propia confirmación con el fingerprint de este PC.",
            "Recién entonces lo guarda como dispositivo activo. Su dirección se muestra en el prompt y la usan obtener-dispositivo y ajustar-dispositivo hasta que se seleccione otro. Si el dispositivo ya estaba emparejado, solo se verifica y se conecta.",
            "Después de correr descubrir, TAB completa las direcciones encontradas.",
        ],
        "sections": [],
        "examples": [
            ("conectar 192.168.1.57", "Conecta al dispositivo en 192.168.1.57."),
        ],
    },
        "desvincular": {
        "synopsis": ["desvincular <ip>"],
        "summary": "elimina el emparejamiento con un dispositivo",
        "description": [
            "Le avisa al dispositivo para que deje de confiar en este PC y luego borra su fingerprint del almacén de confianza local. Si el dispositivo no responde, el emparejamiento se elimina igual de este lado y se avisa de que el otro sigue confiando hasta que se desvincule desde allí.",
            "Para volver a usarlo hay que emparejarlo de nuevo con conectar. Si <ip> es el dispositivo activo, deja de estarlo. Después de correr desvincular, TAB completa las direcciones emparejadas.",
        ],
        "sections": [],
        "examples": [
            ("desvincular 192.168.1.57", "Elimina el emparejamiento con el dispositivo en 192.168.1.57."),
        ],
    },
    "status": {
        "synopsis": ["status <tema>", "status dispositivo <ip>"],
        "summary": "muestra el estado y datos de depuración",
        "description": [
            "Imprime información de estado y de depuración de este PC, del engine, de la red y de los dispositivos. Los temas engine y dispositivos consultan al engine por D-Bus; emparejados, identidad y red leen el sistema local, así que funcionan aunque el engine esté caído. El tema dispositivo hace una comprobación completa de un dispositivo concreto.",
            "Después de correr status, TAB completa los temas.",
        ],
        "sections": [
            (
                "TEMAS",
                [
                    ("engine", "Información del engine, estado actual (puertos, dispositivos, tiempo activo) y datos de depuración."),
                    ("red", "Interfaces, ruta por defecto y puertos locales, con un aviso si hay una VPN que pueda romper el descubrimiento."),
                    ("emparejados", "Dispositivos emparejados: dirección, fingerprint y si hay certificado guardado."),
                    ("dispositivos", "Dispositivos que el engine tiene descubiertos ahora mismo y si están emparejados."),
                    ("dispositivo <ip>", "Comprueba un dispositivo: si es alcanzable por TLS, su fingerprint, el emparejamiento en este PC y si el dispositivo confía en este PC."),
                    ("identidad", "Identidad de este PC: id, fingerprint, vigencia del certificado y permisos de la clave."),
                    ("todo", "Muestra engine, red, emparejados, dispositivos e identidad, uno detrás de otro."),
                ],
            ),
        ],
        "examples": [
            ("status engine", "Muestra el estado y los datos de depuración del engine."),
            ("status dispositivo 192.168.1.57", "Diagnostica el emparejamiento con el dispositivo en 192.168.1.57."),
            ("status todo", "Muestra todos los temas que no necesitan argumentos."),
        ],
    },
    "obtener-dispositivo": {
        "synopsis": ["obtener-dispositivo <categoria> <campo>"],
        "summary": "lee un valor del dispositivo conectado",
        "description": [
            "Consulta al dispositivo conectado e imprime cada valor que reporte. La app M-Connect tiene que estar abierta en el dispositivo.",
            "La categoría multimedia también requiere que la app tenga el permiso de Acceso a Notificaciones concedido en el dispositivo.",
        ],
        "sections": [
            (
                "CATEGORÍAS",
                [
                    (f"{category} {field}", description)
                    for category, fields in DEVICE_GET_FIELDS.items()
                    for field, description in fields.items()
                ],
            ),
        ],
        "examples": [
            ("obtener-dispositivo bateria porcentaje-actual", "Imprime el nivel de batería."),
            ("obtener-dispositivo multimedia reproduciendo-actual", "Imprime qué se está reproduciendo en el dispositivo."),
        ],
    },
    "ajustar-dispositivo": {
        "synopsis": ["ajustar-dispositivo <categoria> <valor>"],
        "summary": "cambia un ajuste en el dispositivo conectado",
        "description": [
            "Envía un cambio al celular conectado. La app M-Connect tiene que estar abierta en el dispositivo.",
            "La categoría multimedia también requiere que la app tenga el permiso de Acceso a Notificaciones concedido en el dispositivo.",
        ],
        "sections": [
            (
                "CATEGORÍAS",
                [
                    (f"{category} {spec['usage']}", spec["description"])
                    for category, spec in DEVICE_SET_VALUES.items()
                ],
            ),
        ],
        "examples": [
            ("ajustar-dispositivo volumen 40", "Pone el volumen multimedia en 40%."),
            ("ajustar-dispositivo multimedia pausar", "Pausa el reproductor multimedia activo."),
        ],
    },
    "vigilar-dispositivo": {
        "synopsis": ["vigilar-dispositivo notificaciones"],
        "summary": "muestra eventos en vivo del dispositivo conectado",
        "description": [
            "Abre una conexión directa al celular e imprime cada notificación nueva a medida que llega, hasta que se presiona Ctrl+C.",
            "Requiere que la app tenga el permiso de Acceso a Notificaciones concedido en el dispositivo.",
        ],
        "sections": [],
        "examples": [
            ("vigilar-dispositivo notificaciones", "Imprime cada notificación nueva a medida que llega."),
        ],
    },
    "enviar-archivo": {
        "synopsis": ["enviar-archivo <ruta-local> [subcarpeta]"],
        "summary": "envía un archivo de esta PC al dispositivo conectado",
        "description": [
            "Lee <ruta-local> en esta PC y lo guarda en el celular bajo Download/M-Connect, o Download/M-Connect/<subcarpeta> si se indica.",
            "Requiere Android 10 o superior en el dispositivo.",
        ],
        "sections": [],
        "examples": [
            ("enviar-archivo ~/Imagenes/foto.jpg", "Guarda foto.jpg en Download/M-Connect en el dispositivo."),
            ("enviar-archivo ~/informe.pdf trabajo", "Lo guarda en Download/M-Connect/trabajo en su lugar."),
        ],
    },
    "limpiar": {
        "synopsis": ["limpiar"],
        "summary": "limpia la pantalla de la terminal",
        "description": ["Limpia la pantalla y deja el prompt arriba de todo."],
        "sections": [],
        "examples": [],
    },
    "salir": {
        "synopsis": ["salir"],
        "summary": "cierra M-Connect",
        "description": ["Cierra la shell de M-Connect. Presionar Ctrl+C tiene el mismo efecto."],
        "sections": [],
        "examples": [],
    },
}

COMMANDS = list(COMMAND_DOCS.keys())


def terminal_width():
    return max(48, min(shutil.get_terminal_size((80, 24)).columns, 100))


def man_header(name):
    width = terminal_width()
    edge = f"{name.upper()}(1)"
    middle = "Manual de M-Connect".center(max(width - 2 * len(edge), 0))
    return colorize(edge + middle + edge, Palette.MUTED)


def print_heading(text):
    print()
    print(colorize(text, Palette.BOLD + Palette.ACCENT))


def print_paragraph(text):
    width = terminal_width() - MAN_INDENT
    for line in textwrap.wrap(text, width):
        print(" " * MAN_INDENT + colorize(line, Palette.TEXT))
    print()


def print_rows(rows):
    left_width = max(len(left) for left, _ in rows)
    right_width = max(terminal_width() - MAN_INDENT - left_width - 3, 20)
    for left, right in rows:
        wrapped = textwrap.wrap(right, right_width) or [""]
        print(
            " " * MAN_INDENT
            + colorize(left.ljust(left_width), Palette.TITLE)
            + "   "
            + colorize(wrapped[0], Palette.TEXT)
        )
        for continuation in wrapped[1:]:
            print(" " * (MAN_INDENT + left_width + 3) + colorize(continuation, Palette.TEXT))


def print_overview():
    print()
    print(man_header("m-connect"))
    print_heading("SINOPSIS")
    print(" " * MAN_INDENT + colorize("<comando> [argumentos]", Palette.TITLE))
    print_heading("COMANDOS")
    print_rows([(doc["synopsis"][0], doc["summary"]) for doc in COMMAND_DOCS.values()])
    print()
    print(colorize("Escribí 'ayuda <comando>' para ver la página de manual de un comando.", Palette.MUTED))


def print_command_page(name):
    doc = COMMAND_DOCS[name]
    print()
    print(man_header(name))
    print_heading("SINOPSIS")
    for line in doc["synopsis"]:
        print(" " * MAN_INDENT + colorize(line, Palette.TITLE))
    print_heading("DESCRIPCIÓN")
    for paragraph in doc["description"]:
        print_paragraph(paragraph)
    for title, rows in doc["sections"]:
        print_heading(title)
        print_rows(rows)
    if doc["examples"]:
        print_heading("EJEMPLOS")
        print_rows(doc["examples"])
    print()


def print_usage(name):
    synopsis = COMMAND_DOCS[name]["synopsis"][0]
    print(colorize("Uso: ", Palette.MUTED) + colorize(synopsis, Palette.TEXT))
    print(colorize(f"Escribe 'ayuda {name}' para más detalles.", Palette.MUTED))


def print_engine_unavailable(error):
    print(colorize(f"No se pudo contactar al engine: {error}", Palette.ERROR))
    print(colorize("¿Está corriendo engine.py?", Palette.MUTED))


def require_connection(state):
    address = state.get("connected_address")
    if not address:
        print(colorize("No estás conectado. Usa 'conectar <ip>' primero.", Palette.ERROR))
    return address


async def handle_help(args, state):
    if not args:
        print_overview()
        return

    name = args[0].lower()
    if name not in COMMAND_DOCS:
        print(colorize(f"No hay entrada de manual para {args[0]}", Palette.ERROR))
        return

    print_command_page(name)


async def handle_discover(args, state):
    try:
        devices = await with_spinner("Descubriendo dispositivos...", state["engine"].discover())
    except EngineUnavailable as e:
        print_engine_unavailable(e)
        return

    state["known_addresses"] = [address for _, address in devices]

    if not devices:
        print(colorize("No se encontraron dispositivos", Palette.MUTED))
        return

    headers = ["NOMBRE", "DIRECCIÓN", "ESTADO"]
    rows = [[name, address, "disponible"] for name, address in devices]
    print_table(headers, rows)

async def complete_pairing(ip, state):
    print(colorize(f"Fingerprint de este PC: {local_fingerprint()}", Palette.TITLE))
    print(colorize("Si el dispositivo pide confirmación, verifica que ese fingerprint coincida y acepta.", Palette.MUTED))

    try:
        result = await with_spinner("Esperando al dispositivo...", state["engine"].pair_device(ip))
    except EngineUnavailable as e:
        print_engine_unavailable(e)
        return None

    if not result.get("ok"):
        print(colorize(f"El dispositivo no confió en este PC: {result.get('error', 'error desconocido')}", Palette.ERROR))
        print(colorize("El emparejamiento quedó incompleto. Ejecuta conectar de nuevo para reintentar.", Palette.MUTED))
        return None

    return result.get("status", "paired")


async def handle_connect(args, state):
    if len(args) != 1:
        print_usage("conectar")
        return

    ip = args[0]

    try:
        result = await with_spinner(
            f"Conectando a {ip}...", state["engine"].get_fingerprint(ip, PHONE_DEVICE_PORT)
        )
    except EngineUnavailable as e:
        print_engine_unavailable(e)
        return

    if not result.get("ok"):
        print(colorize(
            f"No se pudo contactar a {ip} en el puerto {PHONE_DEVICE_PORT}: {result.get('error', 'error desconocido')}",
            Palette.ERROR,
        ))
        return

    fingerprint = result["fingerprint"]
    trusted_fingerprint = await state["engine"].get_trusted_fingerprint(ip)

    if trusted_fingerprint == fingerprint:
        completed = await state["engine"].trust_device(ip, fingerprint)
        if not completed.get("ok"):
            print(colorize(
                f"No se pudo guardar el certificado de {ip}: {completed.get('error', 'error desconocido')}",
                Palette.ERROR,
            ))
            return
        status = await complete_pairing(ip, state)
        if status is None:
            return
        state["connected_address"] = ip
        if status == "paired":
            print(colorize(f"Emparejado y conectado a {ip}", Palette.SUCCESS))
        else:
            print(colorize(f"Conectado a {ip}", Palette.SUCCESS))
        return

    if trusted_fingerprint is not None:
        print(colorize(f"¡ATENCIÓN! El fingerprint de {ip} cambió desde el último emparejamiento.", Palette.ERROR))
        print(colorize(f"Fingerprint anterior: {trusted_fingerprint}", Palette.MUTED))
        print(colorize(f"Fingerprint actual:   {fingerprint}", Palette.ERROR))
        print(colorize("Esto puede significar un ataque, o simplemente que reinstalaste la app en el dispositivo.", Palette.MUTED))

    confirmed = await confirm_fingerprint(ip, fingerprint)
    if not confirmed:
        print(colorize("Emparejamiento cancelado.", Palette.MUTED))
        return

    paired = await state["engine"].trust_device(ip, fingerprint)
    if not paired.get("ok"):
        print(colorize(
            f"No se pudo emparejar con {ip}: {paired.get('error', 'error desconocido')}",
            Palette.ERROR,
        ))
        return
    status = await complete_pairing(ip, state)
    if status is None:
        return
    state["connected_address"] = ip
    print(colorize(f"Emparejado y conectado a {ip}", Palette.SUCCESS))


async def handle_unpair(args, state):
    if len(args) != 1:
        print_usage("desvincular")
        return

    ip = args[0]

    try:
        result = await with_spinner(f"Desvinculando {ip}...", state["engine"].unpair_device(ip))
    except EngineUnavailable as e:
        print_engine_unavailable(e)
        return

    if not result.get("ok"):
        print(colorize(f"No se pudo desvincular {ip}: {result.get('error', 'error desconocido')}", Palette.ERROR))
        return

    if state.get("connected_address") == ip:
        state["connected_address"] = None

    print(colorize(f"{ip} desvinculado.", Palette.SUCCESS))
    if not result.get("notified"):
        print(colorize(f"No se pudo avisar al dispositivo: {result.get('error', 'error desconocido')}", Palette.WARNING))
        print(colorize("Este PC ya no confía en él, pero él seguirá confiando en este PC hasta que lo desvincules desde allí.", Palette.MUTED))

def format_duration(total_seconds):
    hours, remainder = divmod(int(total_seconds), 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours} h {minutes} min {seconds} s"
    if minutes:
        return f"{minutes} min {seconds} s"
    return f"{seconds} s"


def print_status_section(title, rows):
    print(colorize(title, Palette.TITLE))
    width = max(len(label) for label, _ in rows)
    for label, value in rows:
        print(f"  {colorize(label.ljust(width), Palette.MUTED)}  {value}")


def listening_label(listening):
    if listening:
        return colorize("[escuchando]", Palette.SUCCESS)
    return colorize("[caído]", Palette.ERROR)


def read_log_tail(path, lines=5):
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, size - 4096))
            chunk = f.read().decode("utf-8", errors="replace")
    except OSError:
        return None, 0
    return chunk.splitlines()[-lines:], size


async def fetch_engine_status(state):
    try:
        return await state["engine"].get_status()
    except EngineUnavailable as e:
        print_engine_unavailable(e)
        return None


async def status_engine(args, state):
    if args:
        print_usage("status")
        return

    status = await fetch_engine_status(state)
    if status is None:
        return

    discovery = status["discovery"]
    exec_server = status["exec"]
    print_status_section("Engine", [
        ("Dispositivo local", f"{status['device_name']} ({status['device_id']})"),
        ("Bus D-Bus", status["dbus_name"]),
        ("PID", str(status["pid"])),
        ("Activo hace", format_duration(status["uptime_seconds"])),
        ("Descubrimiento", f"UDP {discovery['port']} {listening_label(discovery['listening'])}"),
        ("Servidor exec", f"TCP {exec_server['port']} {listening_label(exec_server['listening'])}"),
        ("Puerto de dispositivos", f"TCP {status['device_port']}"),
        ("Dispositivos", f"{len(status['devices'])} descubiertos, {status['paired_count']} emparejados"),
        ("Dispositivo activo", state.get("connected_address") or "ninguno"),
    ])
    print()

    debug = status["debug"]
    timeouts = debug["timeouts"]
    log_lines, log_size = read_log_tail(ENGINE_LOG_PATH)
    if log_lines is None:
        log_info = f"{ENGINE_LOG_PATH} (no existe)"
    else:
        log_info = f"{ENGINE_LOG_PATH} ({log_size} bytes)"
    print_status_section("Depuración", [
        ("Python", debug["python"]),
        ("Sistema", debug["platform"]),
        ("dbus-next", debug["dbus_next"]),
        ("cryptography", debug["cryptography"]),
        ("Certificados pendientes", f"{status['pending_certificates']} (caducan a los {timeouts['pending_certificate_ttl']} s)"),
        ("Anuncio de presencia", f"cada {timeouts['announce_interval']} s, expira a los {timeouts['device_timeout']} s sin señal"),
        ("Esperas", f"emparejar {timeouts['pair_response']} s, desvincular {timeouts['unpair']} s"),
        ("Identidad", IDENTITY_DIR),
        ("Almacén de confianza", TRUST_PATH),
        ("Log del engine", log_info),
    ])
    if log_lines:
        print(colorize("  Últimas líneas del log", Palette.MUTED))
        for line in log_lines:
            print(f"    {line}")


async def status_paired(args, state):
    if args:
        print_usage("status")
        return

    entries = list_trusted()
    if not entries:
        print(colorize("No hay dispositivos emparejados.", Palette.MUTED))
        return

    active = state.get("connected_address")
    print(colorize("Dispositivos emparejados", Palette.TITLE))
    for entry in entries:
        marker = f" {colorize('[activo]', Palette.SUCCESS)}" if entry["address"] == active else ""
        if entry["has_certificate"]:
            certificate = "guardado"
        else:
            certificate = "falta (ejecuta conectar de nuevo para completarlo)"
        print(f"  {entry['address']}{marker}")
        print(f"    {colorize('Fingerprint', Palette.MUTED)}  {entry['fingerprint']}")
        print(f"    {colorize('Certificado', Palette.MUTED)}  {certificate}")


async def status_devices(args, state):
    if args:
        print_usage("status")
        return

    status = await fetch_engine_status(state)
    if status is None:
        return

    devices = status["devices"]
    if not devices:
        print(colorize("El engine no tiene dispositivos descubiertos en este momento.", Palette.MUTED))
        print(colorize("Si esperabas ver alguno, revisa que esté en la misma red y que no haya una VPN activa.", Palette.MUTED))
        return

    paired = set(trusted_addresses())
    print(colorize("Dispositivos descubiertos", Palette.TITLE))
    for device in devices:
        if device["address"] in paired:
            label = colorize("[emparejado]", Palette.SUCCESS)
        else:
            label = colorize("[sin emparejar]", Palette.MUTED)
        print(f"  {device['name']}  {device['address']}  visto hace {device['seen_seconds_ago']} s  {label}")


async def status_identity(args, state):
    if args:
        print_usage("status")
        return

    info = identity_info()
    print_status_section("Identidad de este PC", [
        ("ID del dispositivo", info["device_id"]),
        ("Fingerprint", info["fingerprint"]),
        ("Sujeto", info["subject"]),
        ("Vigencia", f"{info['valid_from']} a {info['valid_until']}"),
        ("Certificado", info["cert_path"]),
        ("Clave privada", f"{info['key_path']} (permisos {info['key_mode']:03o})"),
    ])
    if info["key_mode"] & 0o077:
        print(colorize("La clave privada es legible por otros usuarios; restringe los permisos con chmod 600.", Palette.WARNING))


VPN_INTERFACE_PREFIXES = ("tun", "tap", "wg", "ppp", "proton", "ipv6leakintrf", "nordlynx", "tailscale", "zt", "utun")


def looks_like_vpn(name):
    return name.startswith(VPN_INTERFACE_PREFIXES)


def run_ip(arguments):
    try:
        result = subprocess.run(["ip", *arguments], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return result.stdout


def read_interfaces(sys_dir="/sys/class/net"):
    try:
        names = sorted(os.listdir(sys_dir))
    except OSError:
        return []
    interfaces = []
    for name in names:
        try:
            with open(os.path.join(sys_dir, name, "operstate")) as f:
                operstate = f.read().strip()
        except OSError:
            operstate = "unknown"
        interfaces.append({"name": name, "state": operstate})
    return interfaces


def read_addresses(output):
    addresses = {}
    for line in (output or "").splitlines():
        match = re.match(r"^\d+:\s+(\S+)\s+inet\s+(\S+)", line)
        if match:
            addresses.setdefault(match.group(1), []).append(match.group(2))
    return addresses


def read_default_route(output):
    routes = []
    for line in (output or "").splitlines():
        device = re.search(r"\bdev\s+(\S+)", line)
        if not device:
            continue
        via = re.search(r"\bvia\s+(\S+)", line)
        metric = re.search(r"\bmetric\s+(\d+)", line)
        routes.append({
            "device": device.group(1),
            "via": via.group(1) if via else None,
            "metric": int(metric.group(1)) if metric else 0,
        })
    return min(routes, key=lambda route: route["metric"]) if routes else None


def listening_ports(protocol, proc_dir="/proc/net"):
    ports = set()
    for suffix in ("", "6"):
        try:
            with open(os.path.join(proc_dir, f"{protocol}{suffix}")) as f:
                next(f)
                for line in f:
                    fields = line.split()
                    if protocol == "tcp" and fields[3] != "0A":
                        continue
                    ports.add(int(fields[1].split(":")[1], 16))
        except (OSError, StopIteration, IndexError, ValueError):
            continue
    return ports


async def status_network(args, state):
    if args:
        print_usage("status")
        return

    addresses = read_addresses(run_ip(["-o", "-4", "addr", "show"]))
    route = read_default_route(run_ip(["-o", "route", "show", "default"]))
    interfaces = read_interfaces()
    udp_ports = listening_ports("udp")
    tcp_ports = listening_ports("tcp")

    if route is None:
        route_text = colorize("no hay ruta por defecto", Palette.WARNING)
    else:
        via = f" vía {route['via']}" if route["via"] else ""
        route_text = f"{route['device']}{via}"

    def port_label(is_open):
        if is_open:
            return colorize("[abierto]", Palette.SUCCESS)
        return colorize("[cerrado]", Palette.ERROR)

    print_status_section("Red", [
        ("Ruta por defecto", route_text),
        ("Broadcast de descubrimiento", "255.255.255.255 (sale por la ruta por defecto)"),
        ("Descubrimiento", f"UDP {DISCOVERY_PORT} {port_label(DISCOVERY_PORT in udp_ports)}"),
        ("Servidor exec", f"TCP {EXEC_PORT} {port_label(EXEC_PORT in tcp_ports)}"),
    ])

    rows = []
    for interface in interfaces:
        name = interface["name"]
        ips = ", ".join(addresses.get(name, [])) or "sin IPv4"
        note = colorize("  [parece VPN]", Palette.WARNING) if looks_like_vpn(name) else ""
        rows.append((name, f"{interface['state']:<8} {ips}{note}"))
    if rows:
        print()
        print_status_section("Interfaces", rows)

    vpn_active = [
        interface["name"] for interface in interfaces
        if looks_like_vpn(interface["name"]) and interface["state"] in ("up", "unknown") and addresses.get(interface["name"])
    ]
    if route is not None and looks_like_vpn(route["device"]):
        print()
        print(colorize(
            f"La ruta por defecto sale por {route['device']}, que parece una VPN. El descubrimiento usa broadcast y no suele atravesar una VPN: desactívala o excluye la red local.",
            Palette.WARNING,
        ))
    elif vpn_active:
        print()
        print(colorize(
            f"Hay interfaces que parecen VPN activas ({', '.join(vpn_active)}), aunque la ruta por defecto no pasa por ellas.",
            Palette.MUTED,
        ))


async def status_device(args, state):
    if len(args) != 1:
        print_usage("status")
        return

    ip = args[0]
    started = time.monotonic()
    try:
        result = await state["engine"].get_fingerprint(ip, PHONE_DEVICE_PORT)
    except EngineUnavailable as e:
        print_engine_unavailable(e)
        return
    elapsed_ms = int((time.monotonic() - started) * 1000)

    title = f"Dispositivo {ip}"
    if not result.get("ok"):
        print_status_section(title, [
            ("Alcanzable", colorize(f"no ({result.get('error', 'error desconocido')})", Palette.ERROR)),
        ])
        print(colorize("Revisa que la app esté abierta en el dispositivo, que ambos estén en la misma red y que no haya una VPN activa (status red).", Palette.MUTED))
        return

    presented = result["fingerprint"]
    trusted = get_trusted_fingerprint(ip)
    has_certificate = has_trusted_certificate(ip)
    same_identity = trusted == presented

    if trusted is None:
        pairing = colorize("no emparejado en este PC", Palette.WARNING)
    elif same_identity:
        pairing = colorize("emparejado, la huella coincide", Palette.SUCCESS)
    else:
        pairing = colorize(f"la huella cambió (emparejada: {trusted})", Palette.ERROR)

    device_trusts = None
    device_trust_text = colorize("sin comprobar", Palette.MUTED)
    if same_identity:
        try:
            ping = await state["engine"].ping_device(ip)
        except EngineUnavailable as e:
            print_engine_unavailable(e)
            return
        if ping.get("ok"):
            device_trusts = True
            device_trust_text = colorize("sí", Palette.SUCCESS)
        elif ping.get("type") == "auth_result":
            device_trusts = False
            device_trust_text = colorize("no, el dispositivo no reconoce a este PC", Palette.ERROR)
        else:
            device_trust_text = colorize(f"no se pudo comprobar ({ping.get('error', 'error desconocido')})", Palette.WARNING)

    print_status_section(title, [
        ("Alcanzable", f"sí, TLS en el puerto {PHONE_DEVICE_PORT} ({elapsed_ms} ms)"),
        ("Fingerprint presentado", presented),
        ("Emparejamiento en este PC", pairing),
        ("Certificado guardado", "sí" if has_certificate else "no"),
        ("El dispositivo confía en este PC", device_trust_text),
    ])
    print()

    if trusted is None:
        print(colorize(f"Ejecuta conectar {ip} para emparejarlo.", Palette.WARNING))
    elif not same_identity:
        print(colorize(f"El dispositivo cambió de identidad. Ejecuta desvincular {ip} y luego conectar {ip}.", Palette.WARNING))
    elif device_trusts is False:
        print(colorize(f"Ejecuta conectar {ip} para repetir el emparejamiento.", Palette.WARNING))
    elif not has_certificate:
        print(colorize(f"Falta el certificado guardado. Ejecuta conectar {ip} para completarlo.", Palette.WARNING))
    elif device_trusts:
        print(colorize("Todo en orden: el dispositivo está listo para usarse.", Palette.SUCCESS))


async def status_all(args, state):
    if args:
        print_usage("status")
        return

    topics = ("engine", "red", "emparejados", "dispositivos", "identidad")
    for index, topic in enumerate(topics):
        if index:
            print()
        await STATUS_HANDLERS[topic]([], state)


STATUS_HANDLERS = {
    "engine": status_engine,
    "red": status_network,
    "emparejados": status_paired,
    "dispositivos": status_devices,
    "dispositivo": status_device,
    "identidad": status_identity,
    "todo": status_all,
}

STATUS_TOPICS = list(STATUS_HANDLERS.keys())

async def handle_status(args, state):
    if not args or args[0] not in STATUS_HANDLERS:
        print_usage("status")
        return

    await STATUS_HANDLERS[args[0]](args[1:], state)

async def handle_clear(args, state):
    clear_screen()


async def handle_exit(args, state):
    print("Saliendo...")
    raise ExitRequested()


async def handle_device_get(args, state):
    if len(args) != 2:
        print_usage("obtener-dispositivo")
        return

    category, field = args
    if category not in DEVICE_GET_FIELDS:
        available = ", ".join(DEVICE_GET_FIELDS)
        print(colorize(f"Categoría desconocida '{category}'. Disponibles: {available}", Palette.ERROR))
        return

    if field not in DEVICE_GET_FIELDS[category]:
        available = ", ".join(DEVICE_GET_FIELDS[category])
        print(colorize(f"Campo desconocido '{field}' para {category}. Disponibles: {available}", Palette.ERROR))
        return

    address = require_connection(state)
    if not address:
        return

    wire_category = CATEGORY_TO_WIRE[category]

    try:
        result = await with_spinner(
            f"Consultando {category}...", state["engine"].device_get(address, wire_category, field)
        )
    except EngineUnavailable as e:
        print_engine_unavailable(e)
        return

    if not result.get("ok"):
        print(colorize(result.get("error", "error desconocido"), Palette.ERROR))
        return

    for key, value in result.items():
        if key in ("type", "ok"):
            continue

        if key == "notifications" and isinstance(value, list):
            if not value:
                print(colorize("notificaciones: ninguna", Palette.ACCENT))
                continue
            print(colorize("notificaciones:", Palette.ACCENT))
            for item in value:
                source = item.get("source", "?")
                title = item.get("title", "")
                text = item.get("text", "")
                print(colorize(f"  [{source}] ", Palette.ACCENT) + colorize(title, Palette.TITLE))
                if text:
                    print(colorize(f"    {text}", Palette.TEXT))
            continue

        print(colorize(f"{key}: ", Palette.ACCENT) + colorize(str(value), Palette.TEXT))


def is_valid_set_value(category, value):
    spec = DEVICE_SET_VALUES[category]
    if spec["choices"]:
        return value in spec["choices"]
    if category == "volumen":
        return value.isdigit() and 0 <= int(value) <= 100
    return True


async def handle_device_set(args, state):
    if len(args) < 2:
        print_usage("ajustar-dispositivo")
        return

    category = args[0]
    value = " ".join(args[1:])

    if category not in DEVICE_SET_VALUES:
        available = ", ".join(DEVICE_SET_VALUES)
        print(colorize(f"Categoría desconocida '{category}'. Disponibles: {available}", Palette.ERROR))
        return

    if not is_valid_set_value(category, value):
        expected = DEVICE_SET_VALUES[category]["usage"]
        print(colorize(f"Valor inválido '{value}' para {category}. Esperado: {expected}", Palette.ERROR))
        return

    address = require_connection(state)
    if not address:
        return

    wire_category = CATEGORY_TO_WIRE[category]
    wire_value = MULTIMEDIA_VALUE_TO_WIRE.get(value, value) if category == "multimedia" else value

    try:
        result = await with_spinner(
            f"Ajustando {category}...", state["engine"].device_set(address, wire_category, wire_value)
        )
    except EngineUnavailable as e:
        print_engine_unavailable(e)
        return

    if result.get("ok"):
        print(colorize("Listo", Palette.SUCCESS))
    else:
        print(colorize(result.get("error", "error desconocido"), Palette.ERROR))


async def watch_notifications(address):
    try:
        reader, writer = await asyncio.open_connection(
            address, PHONE_DEVICE_PORT, ssl=build_client_ssl_context()
        )
    except (OSError, ssl.SSLError) as e:
        print(colorize(f"No se pudo conectar: {e}", Palette.ERROR))
        return

    ssl_object = writer.get_extra_info("ssl_object")
    der_cert = ssl_object.getpeercert(binary_form=True)
    fingerprint = fingerprint_from_der(der_cert)

    if not is_trusted(address, fingerprint):
        writer.close()
        await writer.wait_closed()
        print(colorize(
            f"{address} no está emparejado (fingerprint {fingerprint}). Usá 'conectar' primero.",
            Palette.ERROR,
        ))
        return

    request = {"type": "watch", "category": "notifications"}
    writer.write((json.dumps(request) + "\n").encode("utf-8"))
    await writer.drain()

    try:
        while True:
            line = await reader.readline()
            if not line:
                print(colorize("El dispositivo cerró la conexión.", Palette.MUTED))
                return

            event = json.loads(line.decode("utf-8").strip())

            if not event.get("ok", True):
                print(colorize(event.get("error", "error desconocido"), Palette.ERROR))
                return

            source = event.get("source", "?")
            title = event.get("title", "")
            text = event.get("text", "")
            print(colorize(f"[{source}] ", Palette.ACCENT) + colorize(title, Palette.TITLE))
            if text:
                print(colorize(f"  {text}", Palette.TEXT))
    finally:
        writer.close()


async def handle_device_watch(args, state):
    if len(args) != 1 or args[0] != "notificaciones":
        print_usage("vigilar-dispositivo")
        return

    address = require_connection(state)
    if not address:
        return

    print(colorize("Mirando notificaciones. Presiona Ctrl+C para detener.", Palette.MUTED))
    try:
        await watch_notifications(address)
    except (OSError, ConnectionError) as e:
        print(colorize(f"No se pudo observar: {e}", Palette.ERROR))
    except KeyboardInterrupt:
        print(colorize("\nSe detuvo la observación.", Palette.MUTED))


async def handle_file_send(args, state):
    if len(args) not in (1, 2):
        print_usage("enviar-archivo")
        return

    local_path = os.path.expanduser(args[0])
    subdir = args[1] if len(args) == 2 else ""

    if not os.path.isfile(local_path):
        print(colorize(f"No existe el archivo: {local_path}", Palette.ERROR))
        return

    address = require_connection(state)
    if not address:
        return

    try:
        result = await with_spinner(
            f"Enviando {os.path.basename(local_path)}...",
            state["engine"].device_file(address, local_path, subdir),
        )
    except EngineUnavailable as e:
        print_engine_unavailable(e)
        return

    if result.get("ok"):
        print(colorize("Listo", Palette.SUCCESS))
    else:
        print(colorize(result.get("error", "error desconocido"), Palette.ERROR))


HANDLERS = {
    "ayuda": handle_help,
    "descubrir": handle_discover,
    "conectar": handle_connect,
    "obtener-dispositivo": handle_device_get,
    "ajustar-dispositivo": handle_device_set,
    "vigilar-dispositivo": handle_device_watch,
    "enviar-archivo": handle_file_send,
    "limpiar": handle_clear,
    "salir": handle_exit,
    "desvincular": handle_unpair,
    "status": handle_status,
}


class CommandLexer(Lexer):
    def lex_document(self, document):
        def get_line(lineno):
            line = document.lines[lineno]
            stripped = line.lstrip()
            if lineno != 0 or not stripped:
                return [("", line)]

            leading = line[: len(line) - len(stripped)]
            first, separator, rest = stripped.partition(" ")
            style = "class:command-valid" if first.lower() in COMMANDS else ""
            return [("", leading), (style, first), ("", separator + rest)]

        return get_line


class CommandCompleter(Completer):
    def __init__(self, state):
        self.state = state

    def argument_candidates(self, command, completed):
        position = len(completed)

        if command == "ayuda" and position == 0:
            return COMMANDS

        if command == "conectar" and position == 0:
            return self.state.get("known_addresses", [])

        if command == "obtener-dispositivo":
            if position == 0:
                return list(DEVICE_GET_FIELDS)
            if position == 1:
                return list(DEVICE_GET_FIELDS.get(completed[0], {}))

        if command == "ajustar-dispositivo":
            if position == 0:
                return list(DEVICE_SET_VALUES)
            if position == 1:
                return DEVICE_SET_VALUES.get(completed[0], {}).get("choices", [])

        if command == "vigilar-dispositivo" and position == 0:
            return ["notificaciones"]

        if command == "desvincular" and position == 0:
            return trusted_addresses()

        if command == "status" and position == 0:
            return STATUS_TOPICS

        if command == "status" and position == 1 and completed[0] == "dispositivo":
            return list(dict.fromkeys(trusted_addresses() + self.state.get("known_addresses", [])))

        return []

    def get_completions(self, document, complete_event):
        text = document.text_before_cursor
        words = text.split()
        starting_new_word = text == "" or text[-1].isspace()

        if starting_new_word:
            completed, prefix = words, ""
        else:
            completed, prefix = words[:-1], words[-1]

        if not completed:
            candidates = COMMANDS
        else:
            candidates = self.argument_candidates(completed[0].lower(), completed[1:])

        for candidate in candidates:
            if candidate.lower().startswith(prefix.lower()):
                yield Completion(candidate, start_position=-len(prefix))


def history_backend():
    home = os.path.dirname(HISTORY_PATH)
    if os.access(home, os.W_OK):
        return FileHistory(HISTORY_PATH)
    return InMemoryHistory()


def create_session(state, history=None):
    return PromptSession(
        history=history if history is not None else history_backend(),
        completer=CommandCompleter(state),
        lexer=CommandLexer(),
        style=PROMPT_STYLE,
        complete_style=CompleteStyle.READLINE_LIKE,
        complete_while_typing=False,
    )


def prompt_fragments(state, version):
    connected = state["connected_address"]
    suffix = f" [{connected}]" if connected else ""
    return [
        ("class:prompt-title", f"M-Connect vía \U0001F40D {version}{suffix}"),
        ("", "\n"),
        ("class:prompt-arrow", "❯ "),
    ]


async def run_repl(session, state, version):
    while True:
        try:
            line = (await session.prompt_async(lambda: prompt_fragments(state, version))).strip()
        except (EOFError, KeyboardInterrupt):
            print("\nSaliendo...")
            break

        if not line:
            continue

        parts = line.split()
        command, args = parts[0].lower(), parts[1:]

        handler = HANDLERS.get(command)
        if handler is None:
            print(colorize(f"Comando desconocido: {command} (usa 'ayuda')", Palette.ERROR))
            continue

        try:
            await handler(args, state)
        except ExitRequested:
            break


async def async_main():
    client = EngineClient()
    ok = await with_spinner("Inicializando..", ensure_engine(client), min_duration=0.3)

    print_splash()
    await asyncio.sleep(3.0)

    if not ok:
        print(colorize(
            "Continuando sin el engine, los comandos que lo necesiten van a fallar hasta que esté disponible.",
            Palette.MUTED,
        ))

    state = {"connected_address": None, "known_addresses": [], "engine": client}
    session = create_session(state)
    await run_repl(session, state, get_python_version())


def main():
    asyncio.run(async_main())


if __name__ == "__main__":
    main()