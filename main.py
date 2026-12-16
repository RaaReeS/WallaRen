"""
main.py — Servidor FastAPI de la aplicación "Wallapop Renovador".

Funciones:
  * Varias cuentas de Wallapop, cada una con su perfil de Chromium, su proxy
    opcional, sus anuncios y su propia programación semanal.
  * API REST para gestionar productos (alta, listado, edición, borrado).
  * Ejecución manual de la renovación de uno o varios anuncios.
  * Una tarea programada por cuenta (cron) con APScheduler: cada cuenta salta a
    su hora (ej. 10:00, 13:00 y 15:00) sin esperar a las demás.
  * Sirve el panel web (SPA con Tailwind) en la raíz del servidor.

Arranque:
    uvicorn main:app --reload
    → http://127.0.0.1:8000
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import threading
import traceback
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlsplit, urlunsplit

from apscheduler.events import EVENT_JOB_MISSED, JobExecutionEvent
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

import bot as bot_mod
import database as db
import notificaciones

BASE_DIR = Path(__file__).resolve().parent
PERFILES_DIR = BASE_DIR / "perfiles"

# Headless opcional vía variable de entorno (por defecto SIEMPRE visible).
HEADLESS = os.getenv("WALLAPOP_HEADLESS", "0") == "1"

# Cuántas cuentas pueden renovar a la vez (cada una abre su propio Chromium).
MAX_SIMULTANEAS = max(1, int(os.getenv("WALLAREN_MAX_SIMULTANEAS", "3")))

# Margen aleatorio (± segundos) sobre la hora programada de cada cuenta.
JITTER_SEGUNDOS = max(0, int(os.getenv("WALLAREN_JITTER", "300")))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("wallapop")

# ---------------------------------------------------------------------------
# Estado en memoria de las ejecuciones (uno por cuenta; se expone en GET /api/estado)
# ---------------------------------------------------------------------------

_estados: dict[int, dict[str, Any]] = {}


def estado_de(cuenta_id: int) -> dict[str, Any]:
    """Devuelve (creándolo si hace falta) el estado de ejecución de una cuenta."""
    return _estados.setdefault(
        cuenta_id,
        {
            "en_curso": False,   # candado: una cuenta nunca corre dos tareas a la vez
            "en_cola": False,    # esperando turno por el tope de cuentas simultáneas
            "modo": None,        # "manual" | "programada" | "login" | "lectura"
            "total": 0,
            "completados": 0,
            "actual": None,
            "mensajes": [],
            "errores": [],
            "ultima_ejecucion": None,
            "cancelar_solicitado": False,   # el usuario pidió cancelar (se está parando)
            "cancelado": False,             # la última ejecución acabó cancelada
            "sesion_caducada": False,       # la última ejecución programada se saltó por sesión caducada
        },
    )


# Tope de renovaciones simultáneas entre cuentas distintas.
_semaforo = threading.BoundedSemaphore(MAX_SIMULTANEAS)

# Petición de cancelación de la renovación de cada cuenta (compartida con el
# hilo de Playwright, que corre en OTRO bucle de eventos: por eso es
# threading.Event y no asyncio.Event). La comprobación se hace solo en puntos
# seguros: el anuncio en curso TERMINA (publica copia y borra original con sus
# garantías) y no se pasa al siguiente.
_pedidos_cancelar: dict[int, threading.Event] = {}


def _pedido_de(cuenta_id: int) -> threading.Event:
    return _pedidos_cancelar.setdefault(cuenta_id, threading.Event())


# Referencias a tareas en segundo plano (evita que el recolector las cancele).
_tareas_activas: set[asyncio.Task] = set()


def crear_tarea(coro) -> asyncio.Task:
    """Lanza una tarea en segundo plano y guarda su referencia."""
    tarea = asyncio.create_task(coro)
    _tareas_activas.add(tarea)
    tarea.add_done_callback(_tareas_activas.discard)
    return tarea

# Programador de tareas (cron).
scheduler = AsyncIOScheduler(timezone="Europe/Madrid")

# Mapeo día en español -> día de APScheduler.
DIAS_SEMANA: dict[str, str] = {
    "lunes": "mon",
    "martes": "tue",
    "miércoles": "wed",
    "miercoles": "wed",
    "jueves": "thu",
    "viernes": "fri",
    "sábado": "sat",
    "sabado": "sat",
    "domingo": "sun",
}


def _log(cuenta_id: int, mensaje: str) -> None:
    """Registra un mensaje tanto en consola como en el panel web de esa cuenta."""
    estado = estado_de(cuenta_id)
    linea = f"[{datetime.now():%H:%M:%S}] {mensaje}"
    logger.info("[cuenta %s] %s", cuenta_id, mensaje)
    estado["mensajes"].append(linea)
    estado["mensajes"] = estado["mensajes"][-60:]  # nos quedamos con los últimos 60


def _logger_de(cuenta_id: int) -> Callable[[str], None]:
    """Callback de mensajes (lo recibe el bot) ligado a una cuenta."""
    return lambda mensaje: _log(cuenta_id, mensaje)


# ---------------------------------------------------------------------------
# Modelos de datos (Pydantic)
# ---------------------------------------------------------------------------

class ProductoEntrada(BaseModel):
    titulo: str = Field(..., min_length=1, description="Título del anuncio")
    descripcion: str = ""
    precio: float = Field(..., ge=0)
    categoria: str = ""
    estado: str = "Segunda mano"
    imagenes: list[str] = Field(default_factory=list, description="Rutas locales de las fotos")
    url_anuncio: str = Field("", description="URL del anuncio en Wallapop (recomendado)")
    activo: int = 1
    wallapop_id: str = Field("", description="ID del anuncio en Wallapop")
    cuenta_id: Optional[int] = Field(None, description="Cuenta a la que pertenece")


class ProductoEdicion(BaseModel):
    titulo: Optional[str] = None
    descripcion: Optional[str] = None
    precio: Optional[float] = None
    categoria: Optional[str] = None
    estado: Optional[str] = None
    imagenes: Optional[list[str]] = None
    url_anuncio: Optional[str] = None
    activo: Optional[int] = None
    wallapop_id: Optional[str] = None


class CuentaEntrada(BaseModel):
    nombre: str = Field("", description="Nombre para reconocer la cuenta en el panel")
    proxy: str = Field("", description="Opcional: http://usuario:clave@host:puerto")


class CuentaEdicion(BaseModel):
    nombre: Optional[str] = None
    proxy: Optional[str] = None


class SolicitudRenovacion(BaseModel):
    ids: list[int] = Field(..., min_length=1, description="IDs de los productos a renovar")


class SolicitudEspera(BaseModel):
    """Pausa entre anuncios elegida en el panel (clave de ESPERAS_RENOVACION)."""
    espera: str = Field(..., description='Claves: "turbo" | "rapido" | "normal" | "prudente"')


class SolicitudProgramacion(BaseModel):
    dia: str = Field(..., description="Día de la semana en español (ej. viernes)")
    hora: str = Field(..., pattern=r"^\d{2}:\d{2}$", description="Hora HH:MM (ej. 10:00)")


async def _con_bucle_propio(factory: "Callable[[], Any]"):
    """
    Ejecuta una corrutina de Playwright en un HILO con su propio bucle de eventos.

    POR QUÉ HACE FALTA (Windows + uvicorn --reload):
    En Windows, uvicorn instala `SelectorEventLoop` cuando se usa `--reload`
    (ver uvicorn/loops/asyncio.py), y ese bucle NO soporta crear subprocesos.
    Playwright necesita subprocesos para arrancar Chromium, por lo que
    `async_playwright().start()` lanzaba un `NotImplementedError` con mensaje
    vacío y "no se abría nada". Un hilo con `asyncio.run()` crea un bucle
    Proactor (la política global de Windows) y todo funciona igualmente.

    Además permite que varias cuentas renueven a la vez: cada una vive en su
    propio hilo y su propio bucle.
    """
    return await asyncio.to_thread(lambda: asyncio.run(factory()))


def _cuenta_o_404(cuenta_id: int) -> dict[str, Any]:
    cuenta = db.obtener_cuenta(cuenta_id)
    if not cuenta:
        raise HTTPException(status_code=404, detail="Cuenta no encontrada")
    return cuenta


def _reservar(cuenta_id: int, modo: str) -> dict[str, Any]:
    """Marca la cuenta como ocupada o responde 409 si ya lo estaba."""
    estado = estado_de(cuenta_id)
    if estado["en_curso"]:
        raise HTTPException(
            status_code=409, detail="Espera a que termine la ejecución actual de esta cuenta"
        )
    estado.update(
        en_curso=True, en_cola=False, modo=modo, total=0, completados=0, actual=None,
        errores=[], cancelar_solicitado=False, cancelado=False,
    )
    return estado


def _liberar(cuenta_id: int) -> None:
    estado_de(cuenta_id).update(en_curso=False, en_cola=False, modo=None, actual=None)


# ---------------------------------------------------------------------------
# Núcleo: ejecución de la renovación
# ---------------------------------------------------------------------------

async def ejecutar_renovacion(
    cuenta_id: int, productos: list[dict[str, Any]], modo: str = "manual"
) -> None:
    """
    Punto de entrada público: renueva los productos de UNA cuenta en un hilo con
    bucle propio (ver `_con_bucle_propio`).

    Cada cuenta tiene su candado: dos cuentas distintas pueden renovar a la vez
    (hasta MAX_SIMULTANEAS) pero una misma cuenta nunca se lanza dos veces.

    Args:
        cuenta_id: cuenta a la que pertenecen los productos.
        productos: lista de diccionarios de producto.
        modo:      "manual" o "programada".
    """
    estado = estado_de(cuenta_id)
    if estado["en_curso"]:
        _log(cuenta_id, "Ya hay una ejecución en curso en esta cuenta: se ignora esta petición.")
        return

    estado.update(
        en_curso=True, en_cola=True, modo=modo, total=len(productos),
        completados=0, actual=None, errores=[], cancelar_solicitado=False, cancelado=False,
        sesion_caducada=False,
    )
    _pedido_de(cuenta_id).clear()
    adquirido = False
    try:
        if not _semaforo.acquire(blocking=False):
            _log(cuenta_id, f"Ya hay {MAX_SIMULTANEAS} cuentas renovando a la vez: espero turno…")
            await asyncio.to_thread(_semaforo.acquire)
        adquirido = True
        estado["en_cola"] = False

        if _pedido_de(cuenta_id).is_set():
            estado["cancelado"] = True
            _log(cuenta_id, "✘ Renovación CANCELADA antes de empezar.")
            return
        # Se espera al envío para que no llegue después del aviso de resultado.
        await notificaciones.avisar(_mensaje_inicio(cuenta_id, modo, len(productos)))
        await _con_bucle_propio(lambda: _renovar_interna(cuenta_id, productos, modo))
    except Exception as exc:  # noqa: BLE001
        logger.error("Error inesperado renovando la cuenta %s:\n%s", cuenta_id, traceback.format_exc())
        _log(cuenta_id, f"✘ La renovación se interrumpió: {exc!r}")
        estado["errores"].append({"titulo": "-", "error": str(exc) or repr(exc)})
    finally:
        if adquirido:
            _semaforo.release()
        estado.update(en_curso=False, en_cola=False, actual=None, cancelar_solicitado=False)
        estado["ultima_ejecucion"] = datetime.now().isoformat(timespec="seconds")
        _pedido_de(cuenta_id).clear()
        # Aviso al móvil (Telegram) con el resultado; nunca debe romper la renovación.
        try:
            await notificaciones.avisar(_mensaje_resumen(cuenta_id, modo, len(productos)))
        except Exception:  # noqa: BLE001
            logger.warning("No se pudo enviar el aviso de Telegram.")


def _mensaje_inicio(cuenta_id: int, modo: str, total: int) -> str:
    """Texto del aviso al empezar una renovación."""
    cuenta = db.obtener_cuenta(cuenta_id)
    nombre = _cuenta_publica(cuenta)["nombre"] if cuenta else f"Cuenta {cuenta_id}"
    programada = " (programada)" if modo == "programada" else ""
    anuncios = "1 anuncio" if total == 1 else f"{total} anuncios"
    return f"▶ «{nombre}»{programada}: empieza la renovación de {anuncios}."


def _mensaje_resumen(cuenta_id: int, modo: str, total: int) -> str:
    """Texto del aviso al terminar una renovación (éxito, errores, cancelada o sesión caducada)."""
    estado = estado_de(cuenta_id)
    cuenta = db.obtener_cuenta(cuenta_id) or {}
    nombre = _cuenta_publica(cuenta)["nombre"] if cuenta else f"Cuenta {cuenta_id}"
    etiqueta = f"«{nombre}»" + (" (programada)" if modo == "programada" else "")
    errores = estado["errores"]
    # `completados` cuenta los anuncios procesados, también los que fallaron.
    fallidos = sum(1 for e in errores if e.get("titulo") not in (None, "-"))
    hechos = max(estado["completados"] - fallidos, 0)

    if estado.get("sesion_caducada"):
        return (f"🔑 {etiqueta}: la sesión de Wallapop ha caducado y NO se ha renovado nada.\n"
                "Entra en el panel e inicia sesión de nuevo en esa cuenta.")
    if estado["cancelado"]:
        return f"⏹ {etiqueta}: renovación cancelada ({hechos} de {total} anuncios)."
    if errores:
        primero = errores[0]
        detalle = f"{primero.get('titulo') or '-'}: {primero.get('error')}"
        return (f"⚠ {etiqueta}: terminó con {len(errores)} error(es), {hechos} de {total} anuncios renovados.\n"
                f"Primer error → {detalle}")
    return f"✔ {etiqueta}: renovados {hechos} de {total} anuncios."


# Claves del selector de pausa entre anuncios (el panel guarda la elegida).
_CLAVES_ESPERA = set(bot_mod.ESPERAS_RENOVACION)


def _espera_renovacion() -> tuple[int, int]:
    """
    Pausa (min, max) en segundos entre anuncios según el selector del panel
    (config `espera_renovacion`, valores "turbo"/"rapido"/"normal"/"prudente").
    Por defecto "rapido" = 1-2,5 min. Es común a todas las cuentas.
    """
    clave = ""
    try:
        clave = (db.obtener_config().get("espera_renovacion") or "").lower()
    except Exception:  # noqa: BLE001
        pass
    return bot_mod.ESPERAS_RENOVACION.get(clave, bot_mod.ESPERAS_RENOVACION["rapido"])


async def _renovar_interna(cuenta_id: int, productos: list[dict[str, Any]], modo: str) -> None:
    """Núcleo real de la renovación (se ejecuta en el hilo de Playwright)."""
    estado = estado_de(cuenta_id)
    pedido_cancelar = _pedido_de(cuenta_id)
    cuenta = db.obtener_cuenta(cuenta_id)
    if not cuenta:
        _log(cuenta_id, "La cuenta ya no existe: se cancela la renovación.")
        return

    _log(cuenta_id, f"Inicio de renovación ({modo}): {len(productos)} anuncio(s).")

    def al_terminar(indice: int, producto: dict[str, Any], error: Optional[str]):
        """Callback que actualiza el progreso tras cada anuncio."""
        estado["completados"] = indice
        estado["actual"] = None
        if error:
            estado["errores"].append({"titulo": producto.get("titulo"), "error": error})
        else:
            db.marcar_renovado(producto["id"])
            if producto.get("copia"):  # el anuncio nuevo tiene otro id y enlace
                db.actualizar_producto(producto["id"], producto["copia"])

    def al_empezar(indice: int, producto: dict[str, Any]):
        """Callback que indica qué anuncio se está renovando ahora mismo."""
        estado["actual"] = f"{indice}/{len(productos)} · {producto.get('titulo', '')}"
        _log(cuenta_id, f"[{indice}/{len(productos)}] Procesando: {producto.get('titulo')}")

    bot = bot_mod.BotWallapop(
        headless=HEADLESS,
        on_mensaje=_logger_de(cuenta_id),
        perfil_dir=cuenta["perfil"],
        proxy=cuenta["proxy"],
    )
    try:
        await bot.abrir()

        if not await bot.comprobar_sesion():
            if modo == "programada":
                # Sin nadie delante no se puede iniciar sesión: se aborta y se avisa.
                estado["sesion_caducada"] = True
                raise RuntimeError(
                    "La sesión de Wallapop ha caducado: inicia sesión de nuevo en esta cuenta."
                )
            # En manual dejamos la ventana abierta para el login manual.
            if not await bot.esperar_inicio_sesion():
                raise RuntimeError("No se pudo iniciar sesión en Wallapop.")

        # Renovación uno a uno con la pausa aleatoria configurada entre
        # anuncios (por defecto 1-2,5 min; selector del panel).
        # `debe_parar` (botón Cancelar) se comprueba en PUNTOS SEGUROS: el
        # anuncio en curso termina con sus garantías anti-pérdida (copia
        # publicada y verificada antes de borrar el original) y no se pasa
        # al siguiente.
        espera_min, espera_max = _espera_renovacion()
        _log(
            cuenta_id,
            f"Pausa entre anuncios configurada: {espera_min / 60:g}-{espera_max / 60:g} min.",
        )
        await bot.renovar_lote(
            productos,
            al_terminar_producto=al_terminar,
            al_empezar_producto=al_empezar,
            espera_entre_anuncios=(espera_min, espera_max),
            debe_parar=pedido_cancelar.is_set,
        )
        if pedido_cancelar.is_set():
            estado["cancelado"] = True
            _log(
                cuenta_id,
                f"✘ Renovación CANCELADA por el usuario "
                f"({estado['completados']} de {len(productos)} anuncio(s)).",
            )
        else:
            _log(cuenta_id, "Renovación del lote completada ✔")
    except Exception as exc:  # noqa: BLE001 - capturamos para informar al panel
        _log(cuenta_id, f"✘ La renovación se interrumpió: {exc}")
        estado["errores"].append({"titulo": "-", "error": str(exc)})
    finally:
        await bot.cerrar()


async def _renovar_cuenta_programada(cuenta_id: int, modo: str = "programada") -> None:
    """Utilidad usada por la tarea programada de una cuenta: renueva sus activos."""
    cuenta = db.obtener_cuenta(cuenta_id)
    if not cuenta:
        return
    # La ejecución de hoy ya ha saltado: se apunta la siguiente. El margen evita
    # volver a apuntar la de hoy cuando el retraso aleatorio la adelanta.
    _apuntar_prevista(cuenta, margen=timedelta(seconds=JITTER_SEGUNDOS + 60))
    productos = db.listar_productos(incluir_inactivos=False, cuenta_id=cuenta_id)
    if not productos:
        _log(cuenta_id, "Tarea programada: no hay productos activos, nada que renovar.")
        return
    await ejecutar_renovacion(cuenta_id, productos, modo=modo)


# ---------------------------------------------------------------------------
# Programación semanal (APScheduler): una tarea por cuenta
# ---------------------------------------------------------------------------

def _id_tarea(cuenta_id: int) -> str:
    return f"renovacion_{cuenta_id}"


# --- Ejecuciones perdidas ---------------------------------------------------
# Las tareas viven en memoria: si el servidor está apagado a la hora fijada,
# APScheduler no se entera. Por eso se guarda en la base de datos cuándo toca la
# próxima y, al arrancar, se comprueba si esa fecha ya pasó.

_avisos_pendientes: set[asyncio.Task] = set()


def _clave_prevista(cuenta_id: int) -> str:
    return f"prevista_{cuenta_id}"


def _apuntar_prevista(cuenta: dict[str, Any], margen: timedelta = timedelta()) -> None:
    """Guarda la próxima ejecución (hora exacta, sin retraso aleatorio) de una cuenta."""
    hora_num, minuto = cuenta["hora"].split(":") if cuenta.get("hora") else (None, None)
    if not cuenta.get("dia") or hora_num is None:
        return
    exacta = CronTrigger(
        day_of_week=DIAS_SEMANA[cuenta["dia"]], hour=int(hora_num), minute=int(minuto),
        timezone="Europe/Madrid",
    )
    siguiente = exacta.get_next_fire_time(None, datetime.now(exacta.timezone) + margen)
    db.guardar_config(_clave_prevista(cuenta["id"]), siguiente.isoformat())


def _prevista_perdida(cuenta_id: int) -> Optional[datetime]:
    """Fecha de la ejecución apuntada si ya pasó sin haberse lanzado; si no, None."""
    try:
        prevista = datetime.fromisoformat(db.obtener_valor(_clave_prevista(cuenta_id)) or "")
    except ValueError:
        return None
    return prevista if prevista < datetime.now(prevista.tzinfo) else None


def _avisar_perdida(cuenta_id: int, prevista: datetime) -> None:
    """Deja constancia en el panel y avisa por Telegram de una ejecución que no se hizo."""
    cuenta = db.obtener_cuenta(cuenta_id)
    if not cuenta:
        return
    nombres = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
    cuando = f"{nombres[prevista.weekday()]} {prevista:%d/%m a las %H:%M}"
    _log(cuenta_id, f"✘ La renovación programada del {cuando} NO se ejecutó.")
    texto = (f"⏰ «{_cuenta_publica(cuenta)['nombre']}»: la renovación programada del {cuando} "
             "NO se ejecutó (el servidor estaba apagado o el equipo suspendido).\n"
             "Si la quieres hacer ahora, lánzala desde el panel.")

    async def enviar() -> None:
        # Al encender el equipo la red puede tardar: se reintenta un par de veces.
        for _ in range(3):
            if await notificaciones.avisar(texto) or not notificaciones.configurado():
                return
            await asyncio.sleep(60)

    tarea = asyncio.get_running_loop().create_task(enviar())
    _avisos_pendientes.add(tarea)
    tarea.add_done_callback(_avisos_pendientes.discard)


def _al_perder_tarea(evento: JobExecutionEvent) -> None:
    """APScheduler descarta una tarea que llega más de 4 h tarde (equipo suspendido)."""
    cuenta_id = int(evento.job_id.rsplit("_", 1)[1])
    cuenta = db.obtener_cuenta(cuenta_id)
    if cuenta:
        _avisar_perdida(cuenta_id, evento.scheduled_run_time)
        _apuntar_prevista(cuenta)


def _crear_tarea(cuenta_id: int, dia: str, hora: str) -> dict[str, Any]:
    """Crea (o sustituye) el cron job semanal de una cuenta y guarda la configuración."""
    clave_dia = dia.strip().lower()
    if clave_dia not in DIAS_SEMANA:
        raise ValueError(f"Día no válido: {dia}. Usa lunes…domingo.")

    hora_num, minuto = hora.split(":")
    trigger = CronTrigger(
        day_of_week=DIAS_SEMANA[clave_dia],
        hour=int(hora_num),
        minute=int(minuto),
        timezone="Europe/Madrid",
        jitter=JITTER_SEGUNDOS or None,
    )
    scheduler.add_job(
        _renovar_cuenta_programada,
        trigger=trigger,
        id=_id_tarea(cuenta_id),
        replace_existing=True,
        kwargs={"cuenta_id": cuenta_id, "modo": "programada"},
        misfire_grace_time=4 * 3600,  # tolerancia de 4 h si el equipo estaba ocupado/suspendido
        coalesce=True,
        max_instances=1,
    )
    db.actualizar_cuenta(cuenta_id, {"dia": clave_dia, "hora": hora})
    _apuntar_prevista({"id": cuenta_id, "dia": clave_dia, "hora": hora})
    logger.info("Cuenta %s programada: %s a las %s", cuenta_id, clave_dia, hora)
    return obtener_programacion(cuenta_id)


def obtener_programacion(cuenta_id: int) -> dict[str, Any]:
    """Devuelve la programación de una cuenta (o inactiva si no hay)."""
    trabajo = scheduler.get_job(_id_tarea(cuenta_id))
    if not trabajo:
        return {"activa": False, "dia": None, "hora": None, "proxima_ejecucion": None}
    cuenta = db.obtener_cuenta(cuenta_id) or {}
    # Antes de que el scheduler arranque, el job "tentativo" no tiene
    # next_run_time todavía: usamos getattr para evitar un AttributeError.
    proxima = getattr(trabajo, "next_run_time", None)
    proxima = proxima.isoformat() if proxima else None
    return {
        "activa": True,
        "dia": cuenta.get("dia"),
        "hora": cuenta.get("hora"),
        "proxima_ejecucion": proxima,
    }


# ---------------------------------------------------------------------------
# Ciclo de vida de FastAPI
# ---------------------------------------------------------------------------

@asynccontextmanager
async def _arranque(aplicacion: FastAPI):
    db.init_db()

    # Recuperamos la programación de cada cuenta y arrancamos el planificador.
    for cuenta in db.listar_cuentas():
        if cuenta["dia"] and cuenta["hora"]:
            try:
                # Antes de reprogramar (que pisa la fecha apuntada).
                perdida = _prevista_perdida(cuenta["id"])
                if perdida:
                    _avisar_perdida(cuenta["id"], perdida)
                _crear_tarea(cuenta["id"], cuenta["dia"], cuenta["hora"])
            except Exception as exc:  # noqa: BLE001
                logger.warning("No se pudo restaurar la programación de la cuenta %s: %s", cuenta["id"], exc)
    scheduler.add_listener(_al_perder_tarea, EVENT_JOB_MISSED)
    scheduler.start()
    logger.info(
        "APScheduler iniciado. Programaciones: %s",
        {c["id"]: obtener_programacion(c["id"]) for c in db.listar_cuentas()},
    )

    yield

    if scheduler.running:
        scheduler.shutdown(wait=False)


app = FastAPI(
    title="Wallapop Renovador",
    description="API para renovar anuncios de Wallapop de forma semanal, con varias cuentas.",
    version="2.0.0",
    lifespan=_arranque,
)


# ---------------------------------------------------------------------------
# Frontend
# ---------------------------------------------------------------------------

@app.get("/", include_in_schema=False)
def panel_web() -> FileResponse:
    """Sirve el panel de control (Single Page App)."""
    return FileResponse(BASE_DIR / "templates" / "index.html")


@app.get("/health", include_in_schema=False)
def health() -> dict[str, str]:
    """Pequeño endpoint de salud del servidor."""
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Cuentas
# ---------------------------------------------------------------------------

def _enmascarar_proxy(proxy: str) -> str:
    """Oculta la contraseña del proxy para mostrarlo en el panel."""
    if not proxy:
        return ""
    partes = urlsplit(proxy if "://" in proxy else "http://" + proxy)
    if not partes.password:
        return proxy
    puerto = f":{partes.port}" if partes.port else ""
    return urlunsplit((partes.scheme, f"{partes.username}:***@{partes.hostname}{puerto}", "", "", ""))


def _cuenta_publica(cuenta: dict[str, Any]) -> dict[str, Any]:
    """Cuenta lista para enviar al panel (sin exponer la contraseña del proxy)."""
    try:
        info = json.loads(cuenta["info"]) if cuenta.get("info") else None
    except (TypeError, ValueError):
        info = None
    info = info if isinstance(info, dict) else None
    estado = estado_de(cuenta["id"])
    return {
        "id": cuenta["id"],
        "nombre": cuenta["nombre"] or (info or {}).get("nombre") or f"Cuenta {cuenta['id']}",
        "conectada": bool(info),
        "cuenta": info,
        "proxy": _enmascarar_proxy(cuenta["proxy"]),
        "n_productos": cuenta.get("n_productos", 0),
        "en_curso": estado["en_curso"],
        "en_cola": estado["en_cola"],
        "modo": estado["modo"],
        "programacion": obtener_programacion(cuenta["id"]),
    }


@app.get("/api/cuentas")
def api_listar_cuentas() -> list[dict[str, Any]]:
    """Lista las cuentas de Wallapop del panel."""
    return [_cuenta_publica(c) for c in db.listar_cuentas()]


@app.post("/api/cuentas", status_code=201)
def api_crear_cuenta(entrada: CuentaEntrada) -> dict[str, Any]:
    """Crea una cuenta (con su propio perfil de navegador, aún sin sesión)."""
    cuenta = db.crear_cuenta(entrada.nombre, entrada.proxy)
    return _cuenta_publica(db.obtener_cuenta(cuenta["id"]))


@app.put("/api/cuentas/{cuenta_id}")
def api_editar_cuenta(cuenta_id: int, cambios: CuentaEdicion) -> dict[str, Any]:
    """Cambia el nombre o el proxy de una cuenta."""
    _cuenta_o_404(cuenta_id)
    datos = {k: v for k, v in cambios.model_dump().items() if v is not None}
    if "***" in datos.get("proxy", ""):
        datos.pop("proxy")  # llegó enmascarado: se conserva el proxy guardado
    db.actualizar_cuenta(cuenta_id, datos)
    return _cuenta_publica(db.obtener_cuenta(cuenta_id))


@app.delete("/api/cuentas/{cuenta_id}")
def api_eliminar_cuenta(cuenta_id: int) -> dict[str, Any]:
    """Elimina una cuenta, sus anuncios del panel, su programación y su perfil de navegador."""
    cuenta = _cuenta_o_404(cuenta_id)
    if estado_de(cuenta_id)["en_curso"]:
        raise HTTPException(status_code=409, detail="Espera a que termine la ejecución actual de esta cuenta")

    if scheduler.get_job(_id_tarea(cuenta_id)):
        scheduler.remove_job(_id_tarea(cuenta_id))
    db.eliminar_cuenta(cuenta_id)
    db.guardar_config(_clave_prevista(cuenta_id), "")
    _estados.pop(cuenta_id, None)
    _pedidos_cancelar.pop(cuenta_id, None)

    # Solo se borran perfiles creados por el panel (perfiles/<id>); nunca el original.
    perfil = bot_mod._resolver_perfil(cuenta["perfil"])
    if perfil.parent == PERFILES_DIR and perfil.exists():
        shutil.rmtree(perfil, ignore_errors=True)
    return {"ok": True, "id": cuenta_id}


# ---------------------------------------------------------------------------
# Productos
# ---------------------------------------------------------------------------

@app.get("/api/productos")
def api_listar_productos(cuenta_id: Optional[int] = None) -> list[dict[str, Any]]:
    """Lista los productos almacenados (de una cuenta, o de todas)."""
    return db.listar_productos(cuenta_id=cuenta_id)


@app.post("/api/productos", status_code=201)
def api_crear_producto(producto: ProductoEntrada) -> dict[str, Any]:
    """Crea un producto nuevo en una cuenta."""
    datos = producto.model_dump()
    if datos["cuenta_id"] is None:
        cuentas = db.listar_cuentas()
        if len(cuentas) != 1:
            raise HTTPException(status_code=422, detail="Indica a qué cuenta pertenece el producto")
        datos["cuenta_id"] = cuentas[0]["id"]
    _cuenta_o_404(datos["cuenta_id"])
    return db.crear_producto(datos)


@app.get("/api/productos/{producto_id}")
def api_obtener_producto(producto_id: int) -> dict[str, Any]:
    """Devuelve un producto concreto."""
    producto = db.obtener_producto(producto_id)
    if not producto:
        raise HTTPException(status_code=404, detail="Producto no encontrado")
    return producto


@app.put("/api/productos/{producto_id}")
def api_actualizar_producto(producto_id: int, cambios: ProductoEdicion) -> dict[str, Any]:
    """Actualiza los campos indicados de un producto."""
    if not db.obtener_producto(producto_id):
        raise HTTPException(status_code=404, detail="Producto no encontrado")
    datos = {k: v for k, v in cambios.model_dump().items() if v is not None}
    return db.actualizar_producto(producto_id, datos)


@app.delete("/api/productos/{producto_id}")
def api_eliminar_producto(producto_id: int) -> dict[str, Any]:
    """Elimina un producto."""
    if not db.eliminar_producto(producto_id):
        raise HTTPException(status_code=404, detail="Producto no encontrado")
    return {"ok": True, "id": producto_id}


# ---------------------------------------------------------------------------
# Renovación
# ---------------------------------------------------------------------------

@app.post("/api/renovar")
async def api_renovar(solicitud: SolicitudRenovacion) -> JSONResponse:
    """Lanza la renovación manual de los productos indicados (en segundo plano)."""
    productos = [p for pid in solicitud.ids if (p := db.obtener_producto(pid))]
    if not productos:
        raise HTTPException(status_code=404, detail="Ninguno de los IDs existe")

    # Los productos se agrupan por cuenta: cada cuenta renueva en su propia tarea.
    por_cuenta: dict[int, list[dict[str, Any]]] = {}
    for p in productos:
        por_cuenta.setdefault(p["cuenta_id"], []).append(p)

    if any(estado_de(cid)["en_curso"] for cid in por_cuenta):
        raise HTTPException(status_code=409, detail="Ya hay una renovación en curso en esa cuenta")

    # Se ejecuta como tarea asíncrona para no bloquear la petición HTTP
    # (la renovación dura varios minutos por las esperas entre anuncios).
    for cuenta_id, lote in por_cuenta.items():
        crear_tarea(ejecutar_renovacion(cuenta_id, lote, modo="manual"))
    return JSONResponse({"ok": True, "lanzados": len(productos), "cuentas": len(por_cuenta)})


@app.post("/api/renovar/{producto_id}")
async def api_renovar_uno(producto_id: int) -> JSONResponse:
    """Renueva un único producto de forma manual."""
    producto = db.obtener_producto(producto_id)
    if not producto:
        raise HTTPException(status_code=404, detail="Producto no encontrado")
    if estado_de(producto["cuenta_id"])["en_curso"]:
        raise HTTPException(status_code=409, detail="Ya hay una renovación en curso en esa cuenta")

    crear_tarea(ejecutar_renovacion(producto["cuenta_id"], [producto], modo="manual"))
    return JSONResponse({"ok": True, "lanzados": 1})


@app.get("/api/espera")
async def api_espera_get() -> dict[str, Any]:
    """Pausa actual entre anuncios + claves disponibles para el selector del panel."""
    clave = ""
    try:
        clave = (db.obtener_config().get("espera_renovacion") or "").lower()
    except Exception:  # noqa: BLE001
        pass
    if clave not in bot_mod.ESPERAS_RENOVACION:
        clave = "rapido"
    opciones = {
        k: {"min": v[0] / 60, "max": v[1] / 60}
        for k, v in bot_mod.ESPERAS_RENOVACION.items()
    }
    return {"actual": clave, "opciones": opciones}


@app.post("/api/espera")
async def api_espera_set(solicitud: SolicitudEspera) -> dict[str, Any]:
    """Guarda la pausa entre anuncios elegida en el panel (común a todas las cuentas)."""
    clave = (solicitud.espera or "").lower()
    if clave not in _CLAVES_ESPERA:
        raise HTTPException(status_code=422, detail="Espera desconocida")
    db.guardar_config("espera_renovacion", clave)
    minimo, maximo = bot_mod.ESPERAS_RENOVACION[clave]
    logger.info("Pausa entre anuncios cambiada a %g-%g min.", minimo / 60, maximo / 60)
    return {"ok": True, "actual": clave}


@app.post("/api/cuentas/{cuenta_id}/renovacion/cancelar")
async def api_cancelar_renovacion(cuenta_id: int) -> dict[str, Any]:
    """
    Cancela la renovación en curso de una cuenta (botón "Cancelar" del panel).

    Cancelación por puntos seguros: el anuncio que esté procesándose AHORA se
    completa con sus garantías anti-pérdida (publica la copia y la verifica
    antes de tocar el original) y NO se pasa al siguiente; la espera larga
    entre anuncios se corta al instante. El modo login no se puede cancelar
    (depende de que el usuario introduzca sus credenciales).
    """
    _cuenta_o_404(cuenta_id)
    estado = estado_de(cuenta_id)
    if not estado["en_curso"]:
        raise HTTPException(status_code=409, detail="No hay ninguna renovación en curso")
    if estado.get("modo") in ("login", "lectura"):
        raise HTTPException(
            status_code=409,
            detail="El inicio de sesión no se puede cancelar desde el panel",
        )
    pedido = _pedido_de(cuenta_id)
    if pedido.is_set():
        return {"ok": True, "mensaje": "La cancelación ya está en marcha"}

    pedido.set()
    estado["cancelar_solicitado"] = True
    _log(
        cuenta_id,
        "⏹ Cancelación solicitada: el anuncio en curso terminará con sus "
        "garantías y NO se pasará al siguiente.",
    )
    return {"ok": True, "mensaje": "Cancelando la renovación…"}


@app.get("/api/notificaciones")
def api_notificaciones() -> dict[str, bool]:
    """Indica si los avisos de Telegram están configurados (no revela token ni chat)."""
    return {"configurado": notificaciones.configurado()}


@app.post("/api/notificaciones/probar")
async def api_probar_notificacion() -> dict[str, Any]:
    """Envía un aviso de prueba a Telegram."""
    if not notificaciones.configurado():
        raise HTTPException(status_code=409, detail="Faltan TELEGRAM_BOT_TOKEN y/o TELEGRAM_CHAT_ID (ver README)")
    if not await notificaciones.avisar("✔ WallaRen: aviso de prueba. Las notificaciones funcionan."):
        raise HTTPException(status_code=502, detail="Telegram no aceptó el mensaje: revisa el token, el chat id y la conexión")
    return {"ok": True}


@app.get("/api/estado")
def api_estado(cuenta_id: Optional[int] = None) -> dict[str, Any]:
    """
    Estado de la ejecución de una cuenta (se consulta desde el panel web) más un
    resumen de todas las cuentas para mostrar cuáles están ocupadas.
    """
    resumen = {
        cid: {"en_curso": e["en_curso"], "en_cola": e["en_cola"], "modo": e["modo"]}
        for cid, e in _estados.items()
    }
    base = estado_de(cuenta_id) if cuenta_id is not None else {}
    return {**base, "cuentas": resumen}


# ---------------------------------------------------------------------------
# Sesión de Wallapop de una cuenta
# ---------------------------------------------------------------------------

@app.post("/api/cuentas/{cuenta_id}/sesion")
async def api_iniciar_sesion(cuenta_id: int) -> JSONResponse:
    """
    Abre el navegador de la cuenta para iniciar sesión MANUALMENTE.
    Las cookies quedan guardadas en el perfil de esa cuenta (./perfiles/<id>).
    """
    cuenta = _cuenta_o_404(cuenta_id)
    _reservar(cuenta_id, "login")
    _log(cuenta_id, "Modo login: inicia sesión manualmente en la ventana de Chromium…")

    async def _leer_tras_login(bot):
        """Lee cuenta y anuncios reutilizando la ventana del login, e importa."""
        info = await bot.obtener_cuenta()
        if not info:
            return
        anuncios = await bot.obtener_mis_anuncios()
        db.actualizar_cuenta(
            cuenta_id,
            {
                "info": json.dumps(info, ensure_ascii=False),
                "anuncios": json.dumps(anuncios, ensure_ascii=False),
            },
        )
        # IMPORTACIÓN AUTOMÁTICA: el usuario no tiene que pulsar "importar".
        if anuncios:
            resultado = db.importar_anuncios(anuncios, cuenta_id)
            _log(
                cuenta_id,
                f"Importación automática: {resultado['nuevos']} nuevo(s) y "
                f"{resultado['actualizados']} ya en el panel.",
            )
        _log(cuenta_id, f"Cuenta detectada: {info.get('nombre')} · {len(anuncios)} anuncio(s).")

    async def _tarea():
        try:
            # Ejecutado en un hilo con bucle propio: imprescindible en Windows
            # con uvicorn --reload (SelectorEventLoop no crea subprocesos).
            ok = await _con_bucle_propio(
                lambda: bot_mod.modo_login(
                    headless=HEADLESS,
                    al_iniciar_sesion=_leer_tras_login,
                    perfil_dir=cuenta["perfil"],
                    proxy=cuenta["proxy"],
                )
            )
            if not ok:
                raise RuntimeError(
                    "No se pudo completar el inicio de sesión. "
                    "Mira la consola de uvicorn para ver el motivo."
                )
        except Exception as exc:  # noqa: BLE001 - cualquier fallo debe verse en el panel
            traza = traceback.format_exc()
            logger.error("Error en la tarea de inicio de sesión (cuenta %s):\n%s", cuenta_id, traza)
            _log(cuenta_id, f"✘ ERROR en modo login: {exc!r}")
            estado_de(cuenta_id)["errores"].append(
                {"titulo": "Inicio de sesión", "error": str(exc) or repr(exc)}
            )
            # Volcamos la traza al panel para poder diagnosticar sin abrir la consola.
            mensajes = estado_de(cuenta_id)["mensajes"]
            for linea in traza.strip().splitlines():
                mensajes.append("    " + linea)
            estado_de(cuenta_id)["mensajes"] = mensajes[-60:]
        finally:
            _liberar(cuenta_id)
            _log(cuenta_id, "Fin del modo login.")

    # Se guarda la referencia para que el recolector de basura no cancele la tarea.
    crear_tarea(_tarea())
    return JSONResponse({"ok": True, "mensaje": "Ventana de login abierta"})


@app.post("/api/cuentas/{cuenta_id}/refrescar")
async def api_refrescar_cuenta(cuenta_id: int) -> dict[str, Any]:
    """
    Vuelve a leer la cuenta y sus anuncios reales desde Wallapop y los importa.

    Es la única vía por la que el panel abre el navegador para consultar la
    cuenta, y siempre como acción EXPLÍCITA del usuario. Reserva la cuenta
    mientras dura: un mismo perfil de Chromium no puede abrirse dos veces.
    """
    cuenta = _cuenta_o_404(cuenta_id)
    _reservar(cuenta_id, "lectura")
    try:
        lectura = await _con_bucle_propio(
            lambda: bot_mod.importar_anuncios(
                headless=HEADLESS, perfil_dir=cuenta["perfil"], proxy=cuenta["proxy"]
            )
        )
        info = lectura.get("cuenta")
        anuncios = lectura.get("anuncios", [])
        if not info:
            raise HTTPException(status_code=401, detail=lectura.get("error") or "Sesión no iniciada")

        db.actualizar_cuenta(
            cuenta_id,
            {
                "info": json.dumps(info, ensure_ascii=False),
                "anuncios": json.dumps(anuncios, ensure_ascii=False),
            },
        )
        # IMPORTACIÓN AUTOMÁTICA: los repetidos no se duplican ni se pierde nada.
        if anuncios:
            resultado = db.importar_anuncios(anuncios, cuenta_id)
            _log(
                cuenta_id,
                f"Importación automática: {resultado['nuevos']} nuevo(s) y "
                f"{resultado['actualizados']} ya en el panel.",
            )
        _log(cuenta_id, f"Cuenta actualizada: {info.get('nombre')} · {len(anuncios)} anuncio(s).")
        return {"ok": True, "cuenta": info, "anuncios": anuncios}
    finally:
        _liberar(cuenta_id)


@app.post("/api/cuentas/{cuenta_id}/cerrar-sesion")
async def api_cerrar_sesion(cuenta_id: int) -> dict[str, Any]:
    """
    Cierra la sesión de Wallapop de la cuenta y borra sus cookies.

    Los anuncios de ESA cuenta se quitan del panel; las demás cuentas no se
    tocan. Después se puede volver a iniciar sesión (con la misma u otra cuenta
    de Wallapop) en este mismo hueco.
    """
    cuenta = _cuenta_o_404(cuenta_id)
    _reservar(cuenta_id, "login")

    borrados = db.eliminar_todos_productos(cuenta_id)
    db.actualizar_cuenta(cuenta_id, {"info": "", "anuncios": "[]"})
    _log(cuenta_id, f"Cerrando la sesión de Wallapop… Anuncios del panel borrados ({borrados}).")

    async def _tarea():
        try:
            ok = await _con_bucle_propio(
                lambda: bot_mod.cerrar_sesion_y_limpiar(
                    headless=HEADLESS, perfil_dir=cuenta["perfil"], proxy=cuenta["proxy"]
                )
            )
            if ok:
                _log(cuenta_id, "✔ Sesión cerrada. Ya puedes iniciar sesión de nuevo.")
            else:
                _log(cuenta_id, "⚠ No pude confirmar el cierre de sesión en la web (cookies borradas igualmente).")
        except Exception as exc:  # noqa: BLE001
            logger.error("Error cerrando sesión:\n%s", traceback.format_exc())
            _log(cuenta_id, f"✘ ERROR cerrando sesión: {exc!r}")
            estado_de(cuenta_id)["errores"].append({"titulo": "Cerrar sesión", "error": str(exc)})
        finally:
            # Redundancia de seguridad: garantizamos que quede todo limpio.
            db.eliminar_todos_productos(cuenta_id)
            db.actualizar_cuenta(cuenta_id, {"info": "", "anuncios": "[]"})
            _liberar(cuenta_id)

    crear_tarea(_tarea())
    return {"ok": True, "mensaje": "Cerrando sesión de Wallapop…"}


# ---------------------------------------------------------------------------
# Programación semanal de una cuenta
# ---------------------------------------------------------------------------

@app.get("/api/cuentas/{cuenta_id}/programacion")
def api_get_programacion(cuenta_id: int) -> dict[str, Any]:
    """Consulta la tarea programada de una cuenta."""
    _cuenta_o_404(cuenta_id)
    return obtener_programacion(cuenta_id)


@app.post("/api/cuentas/{cuenta_id}/programacion")
def api_programar(cuenta_id: int, solicitud: SolicitudProgramacion) -> dict[str, Any]:
    """Configura la renovación automática semanal de una cuenta (día y hora)."""
    _cuenta_o_404(cuenta_id)
    try:
        return _crear_tarea(cuenta_id, solicitud.dia, solicitud.hora)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.delete("/api/cuentas/{cuenta_id}/programacion")
def api_desprogramar(cuenta_id: int) -> dict[str, Any]:
    """Elimina la tarea programada de una cuenta."""
    _cuenta_o_404(cuenta_id)
    if scheduler.get_job(_id_tarea(cuenta_id)):
        scheduler.remove_job(_id_tarea(cuenta_id))
    db.actualizar_cuenta(cuenta_id, {"dia": "", "hora": ""})
    db.guardar_config(_clave_prevista(cuenta_id), "")
    _log(cuenta_id, "Tarea programada eliminada.")
    return obtener_programacion(cuenta_id)


@app.get("/api/dias")
def api_dias() -> list[str]:
    """Días disponibles para la programación."""
    return ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
