"""
notificaciones.py — Avisos al móvil por Telegram.

Sin dependencias extra (usa `urllib`). Se configura con dos variables de entorno,
que también se pueden poner en un fichero `.env` junto a este módulo (no se versiona):

    TELEGRAM_BOT_TOKEN=123456:ABC...    # lo da @BotFather al crear el bot
    TELEGRAM_CHAT_ID=123456789          # tu chat con el bot

Si falta alguna, los avisos se desactivan en silencio. Un fallo al avisar NUNCA
debe romper una renovación: `enviar` y `avisar` no lanzan excepciones.

Uso desde la terminal:
    python notificaciones.py             # envía un mensaje de prueba
    python notificaciones.py --chat-id   # muestra tu chat id (escribe antes algo al bot)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Optional

logger = logging.getLogger("wallapop.telegram")

BASE_DIR = Path(__file__).resolve().parent
API = "https://api.telegram.org/bot{token}/{metodo}"
LIMITE_TELEGRAM = 4000  # el máximo real es 4096 caracteres por mensaje


def _cargar_env() -> None:
    """Lee `.env` (CLAVE=valor por línea) sin pisar variables ya definidas."""
    fichero = BASE_DIR / ".env"
    if not fichero.is_file():
        return
    for linea in fichero.read_text(encoding="utf-8").splitlines():
        linea = linea.strip()
        if not linea or linea.startswith("#") or "=" not in linea:
            continue
        clave, _, valor = linea.partition("=")
        os.environ.setdefault(clave.strip(), valor.strip().strip("'\""))


_cargar_env()


def _credenciales() -> tuple[str, str]:
    return os.getenv("TELEGRAM_BOT_TOKEN", "").strip(), os.getenv("TELEGRAM_CHAT_ID", "").strip()


def configurado() -> bool:
    """True si hay token y chat id."""
    token, chat = _credenciales()
    return bool(token and chat)


def _llamar(metodo: str, datos: Optional[dict] = None, token: Optional[str] = None) -> dict:
    """Llama a la API de Telegram y devuelve el JSON. Lanza si algo falla."""
    token = token or _credenciales()[0]
    cuerpo = urllib.parse.urlencode(datos).encode() if datos else None
    with urllib.request.urlopen(API.format(token=token, metodo=metodo), data=cuerpo, timeout=10) as r:
        return json.loads(r.read())


def enviar(texto: str) -> bool:
    """
    Envía un mensaje al chat configurado (bloqueante). Devuelve True si salió bien.
    Nunca lanza: el token no se escribe en ningún log.
    """
    token, chat = _credenciales()
    if not (token and chat):
        return False
    try:
        _llamar("sendMessage", {"chat_id": chat, "text": texto[:LIMITE_TELEGRAM]}, token)
        return True
    except urllib.error.HTTPError as exc:
        logger.warning("Telegram rechazó el aviso (HTTP %s): ¿token o chat id incorrectos?", exc.code)
    except Exception as exc:  # noqa: BLE001 - sin red, DNS, timeout…
        logger.warning("No se pudo enviar el aviso a Telegram: %s", type(exc).__name__)
    return False


async def avisar(texto: str) -> bool:
    """Versión asíncrona de `enviar`: no bloquea el bucle de eventos del servidor."""
    if not configurado():
        return False
    return await asyncio.to_thread(enviar, texto)


def _cli() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if "--chat-id" in sys.argv:
        token = _credenciales()[0]
        if not token:
            print("Falta TELEGRAM_BOT_TOKEN (variable de entorno o fichero .env).")
            return 1
        try:
            mensajes = _llamar("getUpdates", token=token).get("result", [])
        except Exception as exc:  # noqa: BLE001
            print(f"No se pudo consultar Telegram: {type(exc).__name__}")
            return 1
        chats = {m["message"]["chat"]["id"]: m["message"]["chat"].get("first_name", "") for m in mensajes if "message" in m}
        if not chats:
            print("No hay mensajes: abre tu bot en Telegram, pulsa Iniciar y escríbele algo; luego repite.")
            return 1
        for chat_id, nombre in chats.items():
            print(f"TELEGRAM_CHAT_ID={chat_id}   ({nombre})")
        return 0

    if not configurado():
        print("Faltan TELEGRAM_BOT_TOKEN y/o TELEGRAM_CHAT_ID (variables de entorno o fichero .env).")
        return 1
    if enviar("✔ WallaRen: aviso de prueba. Las notificaciones funcionan."):
        print("Enviado. Mira tu Telegram.")
        return 0
    print("No se pudo enviar (revisa el token, el chat id y la conexión).")
    return 1


if __name__ == "__main__":
    sys.exit(_cli())
