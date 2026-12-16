"""
database.py — Capa de persistencia en SQLite.

Módulo pequeño y autónomo que centraliza TODA la lectura/escritura de datos:
  * Tabla "productos": anuncios que queremos renovar semanalmente.
  * Tabla "config": pares clave/valor (para guardar la programación del cron).

Se usa `sqlite3` de la biblioteca estándar: cero dependencias extra y suficiente
para una aplicación local de un solo usuario. El acceso se protege con un
candado de hilo porque FastAPI puede atender peticiones concurrentes.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Optional

# Ruta del fichero de base de datos (junto al código fuente).
DB_PATH = Path(__file__).resolve().parent / "productos.db"

# Candado para evitar escrituras concurrentes sobre el mismo fichero.
_bloqueo = threading.Lock()

# Columnas editables de un producto (sirve para validar/limpiar los datos).
CAMPOS_PRODUCTO = (
    "titulo",
    "descripcion",
    "precio",
    "categoria",
    "estado",
    "imagenes",      # lista de rutas locales -> se guarda como JSON
    "url_anuncio",   # URL directa del anuncio en Wallapop (facilita la renovación)
    "activo",        # 1 = se incluye en la renovación programada
    "reservado",     # 1 = reservado en Wallapop (según la última lectura)
    "wallapop_id",   # id del anuncio en Wallapop (permite importar sin duplicar)
    "cuenta_id",     # cuenta de Wallapop a la que pertenece el anuncio
)

# Columnas editables de una cuenta.
CAMPOS_CUENTA = ("nombre", "proxy", "dia", "hora", "info", "anuncios")

# Perfil de Chromium de la cuenta creada antes de existir el multicuenta.
PERFIL_LEGADO = "perfil_wallapop"

# Columnas que se pueden modificar desde la edición manual (la importación
# usa las mismas, pero nunca debe pisar datos que el usuario ya tenía).
CAMPOS_WALLAPOP = ("titulo", "descripcion", "imagenes", "url_anuncio", "wallapop_id")


# ---------------------------------------------------------------------------
# Conexión e inicialización
# ---------------------------------------------------------------------------

def _conexion() -> sqlite3.Connection:
    """Abre una conexión con las filas accesibles por nombre de columna."""
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db() -> None:
    """Crea las tablas si no existen. Llamar al arrancar la aplicación."""
    with _bloqueo, _conexion() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS productos (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                titulo      TEXT    NOT NULL,
                descripcion TEXT    NOT NULL DEFAULT '',
                precio      REAL    NOT NULL DEFAULT 0,
                categoria   TEXT    NOT NULL DEFAULT '',
                estado      TEXT    NOT NULL DEFAULT 'Segunda mano',
                imagenes    TEXT    NOT NULL DEFAULT '[]',
                url_anuncio TEXT    NOT NULL DEFAULT '',
                activo      INTEGER NOT NULL DEFAULT 1,
                wallapop_id TEXT    NOT NULL DEFAULT '',
                fecha_ultima_renovacion TEXT,
                creado_en   TEXT    NOT NULL DEFAULT (datetime('now', 'localtime'))
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS config (
                clave TEXT PRIMARY KEY,
                valor TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS cuentas (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                nombre    TEXT NOT NULL DEFAULT '',
                perfil    TEXT NOT NULL DEFAULT '',   -- carpeta del perfil de Chromium
                proxy     TEXT NOT NULL DEFAULT '',   -- opcional: http://usuario:clave@host:puerto
                dia       TEXT NOT NULL DEFAULT '',   -- programación semanal (vacío = sin programar)
                hora      TEXT NOT NULL DEFAULT '',
                info      TEXT NOT NULL DEFAULT '',   -- JSON con la cuenta leída de Wallapop
                anuncios  TEXT NOT NULL DEFAULT '[]', -- JSON con la última lectura de anuncios
                creado_en TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            )
            """
        )
        # Migración: bases de datos creadas antes de existir "wallapop_id".
        columnas = {fila["name"] for fila in conn.execute("PRAGMA table_info(productos)")}
        if "wallapop_id" not in columnas:
            conn.execute(
                "ALTER TABLE productos ADD COLUMN wallapop_id TEXT NOT NULL DEFAULT ''"
            )
        # Migración al multicuenta: cada producto pertenece a una cuenta.
        if "cuenta_id" not in columnas:
            conn.execute("ALTER TABLE productos ADD COLUMN cuenta_id INTEGER")
        if "reservado" not in columnas:
            conn.execute(
                "ALTER TABLE productos ADD COLUMN reservado INTEGER NOT NULL DEFAULT 0"
            )
        _migrar_cuenta_unica(conn)


def _migrar_cuenta_unica(conn: sqlite3.Connection) -> None:
    """
    Convierte los datos de la versión de una sola cuenta (config + perfil
    `perfil_wallapop`) en la primera cuenta, conservando su sesión y su
    programación, y asigna a esa cuenta los productos que no tenían ninguna.
    """
    if conn.execute("SELECT COUNT(*) FROM cuentas").fetchone()[0] == 0:
        config = {f["clave"]: f["valor"] for f in conn.execute("SELECT clave, valor FROM config")}
        hay_productos = conn.execute("SELECT COUNT(*) FROM productos").fetchone()[0] > 0
        if hay_productos or config.get("cuenta_wallapop"):
            try:
                nombre = json.loads(config.get("cuenta_wallapop") or "{}").get("nombre")
            except (TypeError, ValueError, AttributeError):
                nombre = None
            conn.execute(
                "INSERT INTO cuentas (nombre, perfil, dia, hora, info, anuncios) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    nombre or "Cuenta 1",
                    PERFIL_LEGADO,
                    config.get("dia_renovacion", ""),
                    config.get("hora_renovacion", ""),
                    config.get("cuenta_wallapop", ""),
                    config.get("anuncios_wallapop") or "[]",
                ),
            )
    primera = conn.execute("SELECT MIN(id) FROM cuentas").fetchone()[0]
    if primera is not None:
        conn.execute("UPDATE productos SET cuenta_id = ? WHERE cuenta_id IS NULL", (primera,))


# ---------------------------------------------------------------------------
# Conversión de filas
# ---------------------------------------------------------------------------

def _fila_a_producto(fila: sqlite3.Row) -> dict[str, Any]:
    """Convierte una fila de SQLite en un diccionario Python normal."""
    datos = dict(fila)
    # El campo "imagenes" se guarda como JSON en texto: lo reconvertimos a lista.
    try:
        datos["imagenes"] = json.loads(datos.get("imagenes") or "[]")
    except (TypeError, ValueError):
        datos["imagenes"] = []
    return datos


# ---------------------------------------------------------------------------
# CRUD de productos
# ---------------------------------------------------------------------------

def listar_productos(
    incluir_inactivos: bool = True, cuenta_id: Optional[int] = None
) -> list[dict[str, Any]]:
    """Devuelve los productos (de una cuenta, o de todas) del más reciente al más antiguo."""
    condiciones: list[str] = []
    parametros: list[Any] = []
    if not incluir_inactivos:
        condiciones.append("activo = 1")
    if cuenta_id is not None:
        condiciones.append("cuenta_id = ?")
        parametros.append(cuenta_id)
    sql = "SELECT * FROM productos"
    if condiciones:
        sql += " WHERE " + " AND ".join(condiciones)
    sql += " ORDER BY id DESC"
    with _conexion() as conn:
        filas = conn.execute(sql, parametros).fetchall()
    return [_fila_a_producto(f) for f in filas]


def obtener_producto(producto_id: int) -> Optional[dict[str, Any]]:
    """Devuelve un producto por su id, o None si no existe."""
    with _conexion() as conn:
        fila = conn.execute("SELECT * FROM productos WHERE id = ?", (producto_id,)).fetchone()
    return _fila_a_producto(fila) if fila else None


def crear_producto(datos: dict[str, Any]) -> dict[str, Any]:
    """Inserta un producto nuevo y lo devuelve con su id asignado."""
    valores = _limpiar(datos)
    valores["imagenes"] = json.dumps(valores.get("imagenes") or [], ensure_ascii=False)

    columnas = ", ".join(valores.keys())
    interrogantes = ", ".join("?" for _ in valores)
    with _bloqueo, _conexion() as conn:
        cursor = conn.execute(
            f"INSERT INTO productos ({columnas}) VALUES ({interrogantes})",
            tuple(valores.values()),
        )
        nuevo_id = cursor.lastrowid
    return obtener_producto(nuevo_id)


def actualizar_producto(producto_id: int, datos: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Actualiza los campos indicados. Devuelve el producto ya actualizado."""
    valores = _limpiar(datos)
    if "imagenes" in valores:
        valores["imagenes"] = json.dumps(valores.get("imagenes") or [], ensure_ascii=False)
    if not valores:
        return obtener_producto(producto_id)

    asignaciones = ", ".join(f"{campo} = ?" for campo in valores)
    with _bloqueo, _conexion() as conn:
        conn.execute(
            f"UPDATE productos SET {asignaciones} WHERE id = ?",
            (*valores.values(), producto_id),
        )
    return obtener_producto(producto_id)


def eliminar_producto(producto_id: int) -> bool:
    """Borra un producto. Devuelve True si se borró alguna fila."""
    with _bloqueo, _conexion() as conn:
        cursor = conn.execute("DELETE FROM productos WHERE id = ?", (producto_id,))
        return cursor.rowcount > 0


def eliminar_todos_productos(cuenta_id: Optional[int] = None) -> int:
    """Borra los productos de una cuenta (o todos). Se usa al cerrar sesión."""
    with _bloqueo, _conexion() as conn:
        if cuenta_id is None:
            cursor = conn.execute("DELETE FROM productos")
        else:
            cursor = conn.execute("DELETE FROM productos WHERE cuenta_id = ?", (cuenta_id,))
        return cursor.rowcount


def marcar_renovado(producto_id: int) -> None:
    """Registra la fecha/hora de la última renovación exitosa."""
    with _bloqueo, _conexion() as conn:
        conn.execute(
            "UPDATE productos SET fecha_ultima_renovacion = datetime('now', 'localtime') WHERE id = ?",
            (producto_id,),
        )


# ---------------------------------------------------------------------------
# Importación de la cuenta de Wallapop
# ---------------------------------------------------------------------------

def obtener_por_wallapop_id(
    wallapop_id: str, cuenta_id: Optional[int] = None
) -> Optional[dict[str, Any]]:
    """Busca un producto por su id de anuncio de Wallapop (dentro de una cuenta si se indica)."""
    if not wallapop_id:
        return None
    sql = "SELECT * FROM productos WHERE wallapop_id = ?"
    parametros: list[Any] = [str(wallapop_id)]
    if cuenta_id is not None:
        sql += " AND cuenta_id = ?"
        parametros.append(cuenta_id)
    with _conexion() as conn:
        fila = conn.execute(sql, parametros).fetchone()
    return _fila_a_producto(fila) if fila else None


def importar_anuncios(
    anuncios: list[dict[str, Any]], cuenta_id: Optional[int] = None
) -> dict[str, int]:
    """
    Sincroniza los anuncios de Wallapop con la base de datos local.

    Reglas:
      * Si el anuncio ya existe (mismo wallapop_id) NO se duplica: solo se
        actualiza su ficha (título, imágenes, URL…) y se marca como disponible.
      * Si un producto de la cuenta tiene un wallapop_id que ya no está
        publicado (borrado, vendido…), se pausa. No se elimina.
      * Si no existe, se crea uno nuevo.
      * Los datos que gestiona el usuario (precio, estado, categoría, activo)
        de un producto ya existente NO se sobrescriben, para no perder ajustes.

    Returns:
        {"nuevos": n, "actualizados": m, "total": t}
    """
    nuevos = 0
    actualizados = 0

    for anuncio in anuncios:
        wallapop_id = str(anuncio.get("wallapop_id") or "").strip()
        if not wallapop_id:
            continue

        existente = obtener_por_wallapop_id(wallapop_id, cuenta_id)
        if existente:
            cambios = {
                campo: anuncio[campo]
                for campo in CAMPOS_WALLAPOP
                if campo in anuncio and anuncio[campo] not in (None, "")
            }
            # Refrescamos la disponibilidad: si vuelve a estar publicado, se
            # reactiva; si caducó, se pausa (el usuario puede reactivarlo a mano).
            cambios["activo"] = 1 if not anuncio.get("expirado") else 0
            cambios["reservado"] = anuncio.get("reservado", 0)
            actualizar_producto(existente["id"], cambios)
            actualizados += 1
        else:
            datos = dict(anuncio)
            datos.setdefault("estado", "Segunda mano")
            if cuenta_id is not None:
                datos["cuenta_id"] = cuenta_id
            crear_producto(datos)
            nuevos += 1

    publicados = {str(a.get("wallapop_id") or "").strip() for a in anuncios} - {""}
    if cuenta_id is not None and publicados:
        for producto in listar_productos(cuenta_id=cuenta_id):
            antiguo = producto.get("wallapop_id")
            if antiguo and antiguo not in publicados and producto.get("activo"):
                actualizar_producto(producto["id"], {"activo": 0})

    return {"nuevos": nuevos, "actualizados": actualizados, "total": len(anuncios)}


def _limpiar(datos: dict[str, Any]) -> dict[str, Any]:
    """Conserva únicamente los campos válidos y con tipo correcto."""
    salida: dict[str, Any] = {}
    for campo in CAMPOS_PRODUCTO:
        if campo not in datos:
            continue
        valor = datos[campo]
        if campo == "precio":
            try:
                valor = float(valor)
            except (TypeError, ValueError):
                continue
        elif campo == "cuenta_id":
            try:
                valor = int(valor)
            except (TypeError, ValueError):
                continue
        elif campo in ("activo", "reservado"):
            valor = 1 if valor in (1, True, "1", "true", "on") else 0
        elif campo in ("imagenes",) and isinstance(valor, str):
            # Permite enviar las imágenes como texto separado por comas o saltos.
            valor = [v.strip() for v in valor.replace("\r", "\n").split("\n") if v.strip()] \
                if ("\n" in valor) else [v.strip() for v in valor.split(",") if v.strip()]
        elif valor is None:
            valor = ""
        salida[campo] = valor
    return salida


# ---------------------------------------------------------------------------
# Cuentas de Wallapop
# ---------------------------------------------------------------------------

def listar_cuentas() -> list[dict[str, Any]]:
    """Devuelve todas las cuentas, con su número de anuncios."""
    with _conexion() as conn:
        filas = conn.execute(
            """
            SELECT c.*, (SELECT COUNT(*) FROM productos p WHERE p.cuenta_id = c.id) AS n_productos
            FROM cuentas c ORDER BY c.id
            """
        ).fetchall()
    return [dict(f) for f in filas]


def obtener_cuenta(cuenta_id: int) -> Optional[dict[str, Any]]:
    """Devuelve una cuenta por su id, o None si no existe."""
    with _conexion() as conn:
        fila = conn.execute("SELECT * FROM cuentas WHERE id = ?", (cuenta_id,)).fetchone()
    return dict(fila) if fila else None


def crear_cuenta(nombre: str, proxy: str = "") -> dict[str, Any]:
    """Crea una cuenta nueva con su propia carpeta de perfil (perfiles/<id>)."""
    with _bloqueo, _conexion() as conn:
        cursor = conn.execute(
            "INSERT INTO cuentas (nombre, proxy) VALUES (?, ?)", (nombre.strip(), proxy.strip())
        )
        nuevo_id = cursor.lastrowid
        conn.execute("UPDATE cuentas SET perfil = ? WHERE id = ?", (f"perfiles/{nuevo_id}", nuevo_id))
    return obtener_cuenta(nuevo_id)


def actualizar_cuenta(cuenta_id: int, datos: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Actualiza los campos indicados de una cuenta."""
    valores = {c: ("" if v is None else str(v)) for c, v in datos.items() if c in CAMPOS_CUENTA}
    if valores:
        asignaciones = ", ".join(f"{campo} = ?" for campo in valores)
        with _bloqueo, _conexion() as conn:
            conn.execute(
                f"UPDATE cuentas SET {asignaciones} WHERE id = ?", (*valores.values(), cuenta_id)
            )
    return obtener_cuenta(cuenta_id)


def eliminar_cuenta(cuenta_id: int) -> bool:
    """Borra una cuenta y todos sus productos. Devuelve True si existía."""
    with _bloqueo, _conexion() as conn:
        conn.execute("DELETE FROM productos WHERE cuenta_id = ?", (cuenta_id,))
        return conn.execute("DELETE FROM cuentas WHERE id = ?", (cuenta_id,)).rowcount > 0


# ---------------------------------------------------------------------------
# Configuración general (clave/valor)
# ---------------------------------------------------------------------------

def guardar_config(clave: str, valor: Any) -> None:
    """Guarda (o sobrescribe) un valor de configuración."""
    with _bloqueo, _conexion() as conn:
        conn.execute(
            "INSERT INTO config (clave, valor) VALUES (?, ?) "
            "ON CONFLICT(clave) DO UPDATE SET valor = excluded.valor",
            (clave, str(valor)),
        )


def obtener_config() -> dict[str, str]:
    """Devuelve toda la configuración como diccionario {clave: valor}."""
    with _conexion() as conn:
        filas = conn.execute("SELECT clave, valor FROM config").fetchall()
    return {f["clave"]: f["valor"] for f in filas}


def obtener_valor(clave: str, por_defecto: Any = None) -> Any:
    """Devuelve un valor concreto de la configuración."""
    return obtener_config().get(clave, por_defecto)
