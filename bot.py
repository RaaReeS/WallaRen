"""
bot.py — Módulo de automatización con Playwright (API asíncrona).

Responsabilidades:
  * Abrir Chromium con un PERFIL PERSISTENTE para conservar las cookies de
    Wallapop entre ejecuciones (no hay que hacer login cada vez).
  * Medidas anti-detección básicas: flags de arranque, ocultación de
    navigator.webdriver, pausas aleatorias y escritura carácter a carácter.
  * Renovar un anuncio (por URL directa o localizándolo por su título) y
    renovar un lote respetando una pausa aleatoria entre anuncios
    (configurable desde el panel; por defecto 1-2,5 min).

NOTA IMPORTANTE:
    Wallapop cambia su HTML de vez en cuando. TODOS los selectores y URLs
    están centralizados en el diccionario SELECTORES y en las constantes de
    este archivo para que puedas ajustarlos fácilmente si la web cambia.
    Se recomienda ejecutar con ventana visible (headless=False) para depurar.
"""

from __future__ import annotations

import asyncio
import base64
import json
import random
import re
import tempfile
import time
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from playwright.async_api import (
    BrowserContext,
    Locator,
    Page,
    Playwright,
    TimeoutError as TiempoExplayError,
    async_playwright,
)

# ---------------------------------------------------------------------------
# Configuración general
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
PERFIL_DIR = BASE_DIR / "perfil_wallapop"      # perfil por defecto (cuenta original)


def _resolver_perfil(perfil: Optional[Path | str]) -> Path:
    """Convierte la carpeta de perfil de una cuenta en una ruta absoluta."""
    if not perfil:
        return PERFIL_DIR
    ruta = Path(perfil)
    return ruta if ruta.is_absolute() else BASE_DIR / ruta


def _parsear_proxy(proxy: str) -> Optional[dict[str, str]]:
    """
    Convierte `http://usuario:clave@host:puerto` al formato de Playwright
    ({"server", "username", "password"}). Devuelve None si no hay proxy.
    """
    proxy = (proxy or "").strip()
    if not proxy:
        return None
    if "://" not in proxy:
        proxy = "http://" + proxy
    partes = urllib.parse.urlsplit(proxy)
    if not partes.hostname:
        return None
    servidor = f"{partes.scheme}://{partes.hostname}" + (f":{partes.port}" if partes.port else "")
    resultado = {"server": servidor}
    if partes.username:
        resultado["username"] = urllib.parse.unquote(partes.username)
        resultado["password"] = urllib.parse.unquote(partes.password or "")
    return resultado

# Cabecera "navegador real" para no delatar un UA por defecto de Chromium.
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

# Páginas de Wallapop usadas por el bot (ajústalas si la web cambia).
# IMPORTANTE (oct-2026): la antigua URL "/mi-cuenta" YA NO EXISTE y devuelve
# "Esta página no existe en Wallapop". Las rutas actuales son:
URL_INICIO = "https://es.wallapop.com/"
URL_LOGIN = "https://es.wallapop.com/login"               # redirige a /auth/onboarding
URL_PERFIL = "https://es.wallapop.com/app/you"            # "mi cuenta" actual (protegida)
URL_MIS_ANUNCIOS = "https://es.wallapop.com/app/catalog/published"
URL_AJUSTES = "https://es.wallapop.com/app/profile/info"  # perfil + "Cerrar sesión"

# API interna de Wallapop (descubierta capturando la red de /app/catalog/published).
# Son las mismas llamadas que hace la propia web; funcionan si la sesión está
# iniciada (reutilizan las cookies + cabeceras del contexto de Playwright).
API_USUARIO = "https://api.wallapop.com/api/v3/users/me/"
API_MIS_ANUNCIOS = "https://api.wallapop.com/api/v3/user/items"
API_ITEM = "https://api.wallapop.com/api/v3/items"          # GET/DELETE /items/{id}
API_ITEMS = "https://api.wallapop.com/api/v3/items"         # POST /items (publicar)
API_STEPS = "https://api.wallapop.com/api/v3/steps"
API_CATEGORIAS = "https://api.wallapop.com/api/v3/categories"

# Página del asistente de publicación (subida de un anuncio desde cero).
URL_PUBLICAR = "https://es.wallapop.com/app/catalog/upload"

# Categoría hoja y configuración de envío por defecto (se descubren o se usan
# como respaldo si la API no las devuelve).
COST_CONFIGURATION_ID_DEFECTO = "814429d6-7844-471d-97af-196cd4020f26"

# -- Diccionario de categorías (API en inglés → desplegable del asistente en ES) --
# La API interna (`GET /categories`, `taxonomy` de los anuncios) devuelve los
# nombres en INGLÉS, pero el desplegable del asistente los muestra en ESPAÑOL y
# ordenados de otra forma. Este diccionario traduce cada nivel para poder bajar
# por el desplegable.
#   CLAVE  = nombre en inglés tal cual lo devuelve la API.
#   VALOR  = texto EXACTO de la opción en el desplegable.
# Es AMPLIABLE: si aparece una categoría nueva, añade aquí su traducción.
CATEGORIAS_ES: dict[str, str] = {
    # Nivel 1 (raíces)
    "Technology & electronics": "Tecnología y electrónica",
    "Construction": "Construcción y reformas",
    "Agriculture & industrial": "Industria y agricultura",
    "Appliances": "Electrodomésticos",
    "Home & garden": "Hogar y jardín",
    "Motors & accessories": "Motor y accesorios",
    "Motorbike": "Motos",
    "Car & van spare parts": "Recambios de coches y furgonetas",
    "Vehicle bodies": "Carrocerías",
    "Fashion & accessories": "Moda y accesorios",
    "Sports & leisure": "Deporte y ocio",
    "Bikes": "Bicicletas",
    "Movies, books & music": "Cine, libros y música",
    "Baby & child": "Niños y bebés",
    "Collectibles & Art": "Coleccionismo",
    "Other": "Otros",
    "Cars": "Coches",
    "Real Estate": "Inmobiliaria",
    "Jobs": "Empleo",
    "Services": "Servicios",
    # Tecnología y electrónica
    "Image: TVs & projectors": "Imagen: televisores y proyectores",
    "TVs": "TV",
    "Projectors": "Proyectores",
    "TV & projector accessories": "Accesorios de televisores y proyectores",
    "Other image items": "Otros artículos de imagen",
    "Sound: headphones & speakers": "Sonido: auriculares y altavoces",
    "Headphones": "Auriculares",
    "Speakers": "Altavoces",
    "Home theater & soundbars": "Home cinema y barras de sonido",
    "Sound devices": "Dispositivos de sonido",
    "Record players": "Tocadiscos",
    "DJ & professional audio": "DJ y audio profesional",
    "Other sound devices": "Otros dispositivos de sonido",
    "Photography: cameras & drones": "Fotografía: cámaras y drones",
    "Phones: mobiles & smartwatches": "Telefonía: móviles y smartwatches",
    "Computing: computers & tablets": "Informática: ordenadores y tablets",
    "Gaming: consoles & video games": "Gaming: consolas y videojuegos",
    # Gaming
    "Consoles & accessories": "Consolas y accesorios",
    "Consoles": "Consolas",
    "Accessories & spare parts for consoles": "Accesorios y recambios de consolas",
    "Gaming PCs & streaming": "PC gaming y streaming",
    "Gaming laptops": "Portátiles gaming",
    "Gaming desktops": "Ordenadores sobremesa gaming",
    "Gaming monitors": "Monitores gaming",
    "Gaming mice": "Ratones gaming",
    "Gaming keyboards": "Teclados gaming",
    "Gaming chairs": "Sillas gaming",
    "Gaming tables": "Mesas gaming",
    "Gaming mouse pads": "Alfombrillas gaming",
    "PC controllers": "Mandos para PC",
    "PC steering wheels": "Volantes para PC",
    "Gaming Speakers": "Altavoces gaming",
    "PC gaming microphones": "Microfonos para PC gamer",
    "Gaming headsets": "Auriculares gaming",
    "PC games": "Juegos para PC",
    "PC gaming accessories": "Accesorios de PC gaming",
    "Video games & more": "Videojuegos y más",
    "Other gaming items": "Otros artículos de gaming",
    # Construcción
    "Balconies": "Balcones",
    "Electricity & home lighting": "Electricidad e Iluminación",
    "Ladder & scaffoldings": "Escaleras y andamios",
    "Hardware": "Ferretería",
    "Tools & machinery": "Herramientas y maquinaria",
    "Wood & other materials": "Madera y otros materiales",
    "Flooring & paving": "Pavimentos y revestimientos",
    "Paints & varnishes": "Pinturas y barnices",
    "Doors & windows": "Puertas y ventanas",
    # Industria y agricultura
    "Agriculture & farming": "Agricultura",
    "Industry": "Industria",
    "Industrial equipment": "Equipamiento industrial",
    "Industrial inputs": "Insumos industriales",
    "Tools": "Herramientas",
    "Spare parts for machinery": "Repuestos de maquinaria",
    "Spare parts for tools": "Repuestos de herramientas",
    # Electrodomésticos
    "Kitchen appliances": "Electrodomésticos de cocina",
    "Laundry & ironing": "Lavandería y plancha",
    "Replacement parts": "Piezas y recambios",
    "Small appliances": "Pequeños electrodomésticos",
    "Vitroceramic hobs": "Vitrocerámica",
    "Others": "Otros",
}

# -- Diccionario de estado/condición (valor de la API → texto del desplegable) --
# La API devuelve `condition.value` en inglés; el desplegable "Estado*" del
# asistente lo muestra en español. También AMPLIABLE.
CONDICIONES_ES: dict[str, str] = {
    "new": "Nuevo",
    "unopened": "Sin abrir",
    "in_box": "En su caja",
    "as_good_as_new": "Como nuevo",
    "good": "En buen estado",
    "fair": "En condiciones aceptables",
    "acceptable": "En condiciones aceptables",
    "used": "En buen estado",
    "for_parts": "Lo ha dado todo",
    "has_given_it_all": "Lo ha dado todo",
}

# -- Marca: adivinación por el título cuando la API no la guarda (brand.value
#    None). El asistente autocompleta la marca en algunas categorías, pero en
#    otras (p. ej. "Componentes y piezas de ordenador") el campo Marca* es
#    obligatorio y vacío: hay que elegir algo para poder publicar.
MARCAS_CONOCIDAS: dict[str, str] = {
    "TP-LINK": "TP-Link", "TPLINK": "TP-Link", "TP LINK": "TP-Link",
    "SAMSUNG": "Samsung", "GALAXY": "Samsung", "APPLE": "Apple",
    "IPHONE": "Apple", "IPAD": "Apple", "MACBOOK": "Apple", "AIRPODS": "Apple",
    "XIAOMI": "Xiaomi", "REDMI": "Xiaomi", "POCO": "Xiaomi",
    "HUAWEI": "Huawei", "HONOR": "Honor", "MOTOROLA": "Motorola",
    "GOOGLE": "Google", "ONEPLUS": "OnePlus", "OPPO": "OPPO",
    "NOKIA": "Nokia", "ALCATEL": "Alcatel", "LG": "LG", "SONY": "Sony",
    "PLAYSTATION": "Sony", "PS4": "Sony", "PS5": "Sony", "XBOX": "Microsoft",
    "MICROSOFT": "Microsoft", "SURFACE": "Microsoft", "NINTENDO": "Nintendo",
    "HP": "HP", "HEWLETT": "HP", "DELL": "Dell", "LENOVO": "Lenovo",
    "ASUS": "ASUS", "ACER": "Acer", "MSI": "MSI", "TOSHIBA": "Toshiba",
    "EPSON": "Epson", "CANON": "Canon", "NIKON": "Nikon", "LOGITECH": "Logitech",
    "RAZER": "Razer", "PHILIPS": "Philips", "BRAUN": "Braun", "BOSCH": "Bosch",
    "SIEMENS": "Siemens", "DYSON": "Dyson", "KARCHER": "Kärcher", "DJI": "DJI",
    "LEGO": "LEGO", "MERCEDES": "Mercedes-Benz", "BMW": "BMW", "SEAT": "SEAT",
    "VOLKSWAGEN": "Volkswagen", "AUDI": "Audi", "FORD": "Ford", "RENAULT": "Renault",
    "PEUGEOT": "Peugeot", "CITROEN": "Citroën", "OPEL": "Opel", "FIAT": "Fiat",
}

# Marca genérica si el título no da pistas y el campo Marca* es obligatorio.
MARCA_GENERICA = "Otro"

# -- Color: el desplegable multiselección «Color*» del listing (p. ej. Relojes,
#    bolsos, ropa…) usa nombres ES cuyos ids internos son las claves de aquí.
#    La API guarda el color de un anuncio como `type_attributes.color.value`
#    con una LISTA separada por comas en inglés (p. ej. "black,silver").
COLORES_ES: dict[str, str] = {
    "black": "Negro", "brown": "Marrón", "beige": "Beige", "gray": "Gris",
    "white": "Blanco", "blue": "Azul", "teal": "Verde azulado",
    "turquoise": "Turquesa", "green": "Verde", "olive_green": "Verde oliva",
    "yellow": "Amarillo", "orange": "Naranja", "red": "Rojo", "pink": "Rosa",
    "purple": "Morado", "gold": "Dorado", "silver": "Plateado",
    "multicolor": "Multicolor", "other": "Otro",
}

# Texto que Wallapop muestra en la pantalla de autenticación.
TEXTO_LOGIN = "inicia sesión o regístrate"

# Pausa entre anuncio y anuncio, en segundos (se sortea un valor al azar entre
# ambos extremos para que el ritmo no sea de robot). Configurable desde el
# panel ("Espera entre anuncios"); por defecto RÁPIDO: 1 a 2,5 minutos.
ESPERAS_RENOVACION: dict[str, tuple[int, int]] = {
    "turbo": (30, 60),      # máximo 1 min (riesgo de bloqueo de Wallapop)
    "rapido": (60, 150),    # 1 - 2,5 min  ← por defecto
    "normal": (120, 240),   # 2 - 4 min
    "prudente": (180, 480), # 3 - 8 min (ritmo antiguo)
}
ESPERA_ENTRE_ANUNCIOS = ESPERAS_RENOVACION["rapido"]

# Cuántas veces se reintenta publicar un anuncio si el ORDEN de las fotos no
# sale correcto (Wallapop sube cada foto en paralelo y a veces intercambia la
# 1ª y la 2ª; se verifica tras publicar y, si falla, se borra y se repite).
INTENTOS_ORDEN_FOTOS = 4

# Selectores/estrategias. Cada elemento es una LISTA de candidatos: se intenta
# el primero, si no está visible se prueba el siguiente, etc.
SELECTORES: dict[str, list[str]] = {
    # Indicador de que la sesión está iniciada (menú de usuario en la cabecera) .
    "sesion_iniciada": [
        'a[href*="/app/you"]',
        '[data-testid="header-user-menu"]',
        'a[href*="/perfil/"]',
        'img[alt*="perfil" i]',
    ],
    # Campos/elementos propios de la página de login (/auth/onboarding).
    "formulario_login": [
        'input[type="password"]',
        'input[type="email"]',
        'input[name="email"]',
        'input[placeholder*="correo" i]',
        'text=Inicia sesión o regístrate',
    ],
    # Tarjeta de anuncio en "Tu Catálogo" (/app/catalog/published).
    # La web actual usa componentes Angular con estas clases estables:
    #   .CatalogItem__content                → la tarjeta
    #   .CatalogItem__content--expired       → tarjeta caducada
    #   .info-title                          → título del anuncio
    "tarjeta_anuncio": [
        '.CatalogItem__content:has-text("{titulo}")',
        '[class*="CatalogItem"]:has-text("{titulo}")',
        'li:has-text("{titulo}")',
    ],
    # Botón "Editar" (icono) dentro de la tarjeta de un anuncio ACTIVO.
    "boton_editar": [
        'button.btn-edit',
        '.CatalogItem__content:has-text("{titulo}") button.btn-edit',
    ],
    # Botón "Reactivar" dentro de la tarjeta de un anuncio CADUCADO.
    "boton_reactivar": [
        'button.btn-reactivate',
        '.CatalogItem__content:has-text("{titulo}") button.btn-reactivate',
    ],
    # Botón "Actualizar" del editor (/app/catalog/edit/{id}).
    # Es un web component <walla-button>; el texto vive en su shadow DOM, por lo
    # que se localiza por su data-testid (fiable) y no por texto.
    "boton_guardar": [
        '[data-testid="continue-action-button"]',
        'tsl-footer-actions walla-button:last-of-type',
    ],
}

# Selectores del menú de cuenta y del botón de cerrar sesión.
SEL_CUENTA_MENU: list[str] = [
    'button[data-testid="header-user-menu"]',
    '[data-testid="header-user-menu"]',
    'button[aria-label*="cuenta" i]',
    'button[aria-label*="perfil" i]',
    'a[href*="/app/you"]',
    'a[href*="/app/profile"]',
    'a[href*="/app/catalog/published"]',
    'header button:has-text("Buzón")',
    'header img[alt*="perfil" i]',
]

SEL_CERRAR_SESION: list[str] = [
    'button:has-text("Cerrar sesión")',
    'a:has-text("Cerrar sesión")',
    '[data-testid*="logout" i]',
    '[data-testid*="signout" i]',
    'text=Cerrar sesión',
    'text=Cerrar Sesión',
]


# ---------------------------------------------------------------------------
# Utilidades de humanización
# ---------------------------------------------------------------------------

async def esperar_aleatorio(minimo: float = 1.0, maximo: float = 3.0) -> float:
    """
    Pausa orgánica e impredecible entre dos interacciones.

    El valor se elige uniformemente en [minimo, maximo], de modo que no se
    repite un patrón de tiempos que un robot podría detectar.

    Returns:
        float: los segundos realmente esperados (por si quieres registrarlos).
    """
    segundos = random.uniform(minimo, maximo)
    await asyncio.sleep(segundos)
    return segundos


async def escribir_progresivo(
    pagina: Page,
    localizador: Locator,
    texto: str,
    retraso_min: float = 0.045,
    retraso_max: float = 0.20,
    vaciar: bool = True,
) -> None:
    """
    Escribe texto carácter a carácter con retardo variable (como una persona).

    Args:
        pagina:       página activa de Playwright.
        localizador:  campo de formulario (input/textarea) a rellenar.
        texto:        contenido a escribir.
        retraso_min:  retardo mínimo en segundos entre teclas.
        retraso_max:  retardo máximo en segundos entre teclas.
        vaciar:       si True, limpia el campo antes de escribir.
    """
    if vaciar:
        await localizador.fill("")
    await localizador.click()
    await esperar_aleatorio(0.25, 0.6)
    for caracter in texto:
        await pagina.keyboard.type(caracter)
        # Pausa variable entre teclas: evita el ritmo mecánico de `fill()`.
        await esperar_aleatorio(retraso_min, retraso_max)
    await esperar_aleatorio(0.3, 0.9)


async def _clic_candidatos(
    pagina: Page,
    candidatos: Iterable[str],
    tiempo_espera: int = 1500,
) -> Optional[Locator]:
    """
    Prueba varios selectores hasta encontrar un elemento visible y hacer clic.

    Returns:
        El localizador con el que se hizo clic, o None si ninguno funcionó.
    """
    for selector in candidatos:
        try:
            localizador = pagina.locator(selector).first
            if await localizador.count() == 0:
                continue
            if not await localizador.is_visible(timeout=tiempo_espera):
                continue
            await localizador.scroll_into_view_if_needed(timeout=tiempo_espera)
            await esperar_aleatorio(0.4, 1.1)
            await localizador.click(timeout=tiempo_espera)
            return localizador
        except (TiempoExplayError, Exception):  # noqa: BLE001 - seguimos con el siguiente
            continue
    return None


# ---------------------------------------------------------------------------
# Bot principal
# ---------------------------------------------------------------------------

class BotWallapop:
    """Encapsula el navegador y las operaciones de renovación de anuncios."""

    def __init__(
        self,
        headless: bool = False,
        on_mensaje: Optional[Callable[[str], None]] = None,
        perfil_dir: Optional[Path | str] = None,
        proxy: str = "",
    ):
        self.headless = headless
        # Cada cuenta de Wallapop usa su propio perfil de Chromium (cookies) y,
        # opcionalmente, su propio proxy. Sin indicarlo, se usa el perfil original.
        self.perfil_dir = _resolver_perfil(perfil_dir)
        self.proxy = proxy
        self._pw: Optional[Playwright] = None
        self.contexto: Optional[BrowserContext] = None
        self.pagina: Optional[Page] = None
        # Caché del árbol de categorías (id -> nombre en español). Se descarga
        # una sola vez por navegador: GET /api/v3/categories.
        self.mapa_categorias: Optional[dict[str, str]] = None
        # Callback opcional para enviar mensajes de progreso a la API.
        self._on_mensaje = on_mensaje or (lambda _m: None)

    # -- Ciclo de vida ------------------------------------------------------

    async def abrir(self) -> None:
        """Arranca Chromium con perfil persistente y anti-detección."""
        self.perfil_dir.mkdir(parents=True, exist_ok=True)

        opciones_proxy = {}
        configuracion_proxy = _parsear_proxy(self.proxy)
        if configuracion_proxy:
            opciones_proxy["proxy"] = configuracion_proxy

        self._pw = await async_playwright().start()
        self.contexto = await self._pw.chromium.launch_persistent_context(
            user_data_dir=str(self.perfil_dir),
            headless=self.headless,
            **opciones_proxy,
            viewport={"width": 1366, "height": 900},
            locale="es-ES",
            timezone_id="Europe/Madrid",
            user_agent=USER_AGENT,
            args=[
                # Desactiva la flag "AutomationControlled" de Blink/Chromium.
                "--disable-blink-features=AutomationControlled",
                "--disable-dev-shm-usage",
                "--no-first-run",
                "--start-maximized",
            ],
        )

        # Oculta las pistas típicas de navegador automatizado.
        await self.contexto.add_init_script(
            """
            Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
            Object.defineProperty(navigator, 'languages', {get: () => ['es-ES', 'es', 'en']});
            Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
            window.chrome = window.chrome || {runtime: {}};
            """
        )

        # Reutiliza la pestaña ya abierta o crea una nueva.
        self.pagina = self.contexto.pages[0] if self.contexto.pages else await self.contexto.new_page()
        await self.pagina.goto(URL_INICIO, wait_until="domcontentloaded")
        self._log(f"Navegador abierto con perfil en: {self.perfil_dir.name}")

    async def cerrar(self) -> None:
        """Cierra el navegador y libera los recursos de Playwright."""
        try:
            if self.contexto:
                await self.contexto.close()
        finally:
            self.contexto = None
            self.pagina = None
            if self._pw:
                await self._pw.stop()
                self._pw = None
        self._log("Navegador cerrado.")

    def _log(self, mensaje: str) -> None:
        registro = f"[{datetime.now():%H:%M:%S}] {mensaje}"
        print(registro, flush=True)
        self._on_mensaje(registro)

    # -- Sesión -------------------------------------------------------------

    async def _pagina_muestra_login(self) -> bool:
        """
        Comprueba, en la página ACTUAL (sin navegar), si se está mostrando la
        pantalla de autenticación de Wallapop.

        Se evalúan dos cosas:
          1. La URL (…/auth/onboarding o …/login, que es adónde redirige
             Wallapop a cualquier página protegida sin sesión).
          2. El texto "Inicia sesión o regístrate" y los campos de correo/
             contraseña, por si el login se muestra en el mismo documento.

        NOTA: NO se miran cookies: Wallapop crea cookies anónimas
        (device_id, trackingUserId…) al visitar la portada y no implican sesión.
        """
        assert self.pagina
        url = self.pagina.url.lower()
        if "/auth/" in url or "/login" in url:
            return True

        try:
            for selector in SELECTORES["formulario_login"]:
                localizador = self.pagina.locator(selector).first
                if await localizador.count() > 0 and await localizador.is_visible(timeout=1000):
                    return True
            cuerpo = (await self.pagina.inner_text("body", timeout=5000)).lower()
        except TiempoExplayError:
            # Página aún cargando: por seguridad, asumimos que pide login.
            return True
        return TEXTO_LOGIN in cuerpo

    async def comprobar_sesion(self) -> bool:
        """
        Devuelve True SOLO si hay sesión autenticada de Wallapop.

        Método: visitar una página protegida (/app/you = "mi cuenta").
          * Con sesión  → la página se carga normally.
          * Sin sesión   → Wallapop redirige a /auth/onboarding (falso positivo
                           imposible: las cookies anónimas no sirven aquí).
        """
        assert self.pagina
        try:
            await self.pagina.goto(URL_PERFIL, wait_until="domcontentloaded", timeout=45_000)
        except TiempoExplayError:
            self._log("No pude abrir /app/you para comprobar la sesión.")
            return False

        # Damos tiempo a que la aplicación realice la redirección de auth.
        await esperar_aleatorio(3.0, 5.0)

        # Reintentos breves: el redirect puede llegar con un poco de retardo.
        for _ in range(4):
            if not self.pagina.url.rstrip("/").endswith("/app/you"):
                break
            if "/auth/" in self.pagina.url.lower():
                break
            await asyncio.sleep(1.5)

        sin_sesion = await self._pagina_muestra_login()
        if sin_sesion:
            self._log("Sesión NO iniciada (Wallapop redirige al login).")
        else:
            self._log("Sesión iniciada ✔")
        return not sin_sesion

    async def esperar_inicio_sesion(self, tiempo_limite: int = 600) -> bool:
        """
        Deja la ventana visible para que el USUARIO inicie sesión a mano la
        primera vez. Las cookies quedarán guardadas en el perfil local.

        Se abre la página de login oficial (/login) y se vigilan los cambios
        de forma NO intrusiva (sin navegar fuera de la página del usuario).

        Args:
            tiempo_limite: segundos máximos de espera (por defecto 10 min).

        Returns:
            True si se detectó el login, False si se agotó el tiempo.
        """
        assert self.pagina
        # Si ya nos encontramos en el login, no es necesario navegar.
        if not await self._pagina_muestra_login():
            await self.pagina.goto(URL_LOGIN, wait_until="domcontentloaded", timeout=45_000)
        await esperar_aleatorio(1.5, 3.0)

        self._log("⚠ Inicia sesión en Wallapop MANUALMENTE en la ventana abierta.")
        self._log(f"   Página: {self.pagina.url}")
        self._log("   (Solo la primera vez; después se reutilizarán las cookies.)")

        inicio = time.time()
        ultimo_aviso = 0.0
        while time.time() - inicio < tiempo_limite:
            transcurrido = time.time() - inicio

            # Aviso periódico para que el usuario sepa que seguimos esperando.
            if transcurrido - ultimo_aviso >= 30:
                ultimo_aviso = transcurrido
                self._log(f"   …esperando el inicio de sesión ({int(transcurrido)} s)")

            # ¿Se dejó de mostrar la pantalla de autenticación?
            if not await self._pagina_muestra_login():
                # Confirmación FUERTE: no basta con que no se vea el formulario
                # (durante el login el usuario navega y la ventana puede parecer
                # "logueada" sin estarlo). Solo damos por bueno el login si la
                # API responde con una cuenta real.
                if await self._sesion_confirmada_por_api():
                    self._log("✔ Sesión iniciada correctamente. Cookies guardadas en el perfil.")
                    await esperar_aleatorio(2.0, 4.0)
                    return True

            await asyncio.sleep(5)

        self._log("✘ Tiempo agotado sin completar el inicio de sesión.")
        return False

    async def _sesion_confirmada_por_api(self, intentos: int = 3) -> bool:
        """
        Comprueba si la sesión es real consultando la API de cuenta.

        Es el único indicador fiable: la pantalla puede no mostrar el formulario
        por mil motivos, pero `users/me/` solo responde con datos si hay sesión.
        """
        for intento in range(intentos):
            cuenta = await self.obtener_cuenta()
            if cuenta:
                return True
            await asyncio.sleep(1.5)
        return False

    # -- Cuenta y anuncios --------------------------------------------------

    async def _token_acceso(self) -> str:
        """Valor actual de la cookie `accessToken` ("" si no hay)."""
        if not self.contexto:
            return ""
        cookies = await self.contexto.cookies()
        return next((c["value"] for c in cookies if c["name"] == "accessToken"), "")

    @staticmethod
    def _segundos_de_token(token: str) -> float:
        """Segundos que le quedan al token (JWT); 0 si no se puede leer."""
        try:
            carga = token.split(".")[1]
            carga += "=" * (-len(carga) % 4)
            return float(json.loads(base64.urlsafe_b64decode(carga))["exp"]) - time.time()
        except Exception:  # noqa: BLE001
            return 0.0

    async def _renovar_token(self) -> bool:
        """
        Fuerza a la web a emitir un token nuevo.

        El token dura solo 5 MINUTOS y la renovación de un anuncio (con
        reintentos y esperas) puede tardar más: pasado ese tiempo la API
        respondía 401 («sesión caducada») aunque la sesión estuviera bien.
        Cargar una página de Wallapop lo renueva en unos segundos. Se hace en
        una pestaña APARTE para no tocar la que esté publicando.
        """
        if not self.contexto:
            return False
        anterior = await self._token_acceso()
        pestana = await self.contexto.new_page()
        try:
            await pestana.goto(URL_PERFIL, wait_until="domcontentloaded", timeout=45_000)
            for _ in range(10):
                await asyncio.sleep(1.0)
                if await self._token_acceso() not in ("", anterior):
                    return True
            return False
        except Exception:  # noqa: BLE001 - se sigue con el token que haya
            return False
        finally:
            await pestana.close()

    async def _cabeceras_api(self, forzar: bool = False) -> dict[str, str]:
        """
        Cabeceras necesarias para llamar a la API interna de Wallapop.

        La web guarda el token de sesión en la cookie "accessToken" y lo envía
        como `Authorization: Bearer …`. Sin esta cabecera la API responde 401.
        Si al token le quedan menos de 45 s (o `forzar`), se renueva antes.
        """
        cabeceras = {"Accept": "application/json"}
        if self.contexto:
            token = await self._token_acceso()
            if forzar or (token and self._segundos_de_token(token) < 45):
                if await self._renovar_token():
                    token = await self._token_acceso()
            if token:
                cabeceras["Authorization"] = f"Bearer {token}"
        return cabeceras

    async def obtener_cuenta(self) -> Optional[dict[str, Any]]:
        """
        Devuelve los datos de la cuenta de Wallapop con la que se ha iniciado
        sesión (nombre, slug, email…) o None si no hay sesión.

        Usa la API interna que emplea la propia web (api/v3/users/me/).
        """
        assert self.contexto
        try:
            respuesta = await self.contexto.request.get(
                API_USUARIO,
                headers=await self._cabeceras_api(),
                timeout=20_000,
            )
        except Exception as exc:  # noqa: BLE001
            self._log(f"No pude consultar la cuenta: {exc}")
            return None

        if respuesta.status != 200:
            self._log(f"La API de cuenta respondió {respuesta.status}.")
            return None

        try:
            datos = await respuesta.json()
        except Exception:  # noqa: BLE001
            return None

        # Normalizamos los campos que nos interesan para el panel.
        return {
            "id": datos.get("id"),
            "nombre": datos.get("micro_name") or datos.get("first_name") or "",
            "slug": datos.get("web_slug") or "",
            "email": datos.get("email") or "",
            "ciudad": (datos.get("location") or {}).get("city") or "",
            "url_perfil": (
                f"https://es.wallapop.com/user/{datos['web_slug']}"
                if datos.get("web_slug") else ""
            ),
        }

    async def obtener_mis_anuncios(self) -> list[dict[str, Any]]:
        """
        Descarga los anuncios publicados en la cuenta con la sesión activa.

        Returns:
            Lista de dicts con las claves usadas por la base de datos
            (titulo, precio, imagenes, url_anuncio, categoria, activo) más
            "wallapop_id" y "descripcion".

        Raises:
            RuntimeError: si la sesión no está iniciada o la API responde con
                          un error (así el panel puede avisar al usuario).
        """
        assert self.contexto
        self._log("Descargando tus anuncios de Wallapop…")

        cabeceras = await self._cabeceras_api()
        anuncios: list[dict[str, Any]] = []
        vistos: set[str] = set()
        # IMPORTANTE (oct-2026): la API pagina con CURSOR, como hace la propia
        # web al hacer scroll: devuelve los primeros 40 y en "meta.next" un
        # cursor base64 que hay que reenviar en "?since=<cursor>". Los
        # parámetros "page"/"offset" NO hacen nada (siempre repiten los mismos
        # 40). Seguimos el cursor hasta que no haya novedades o se agote.
        cursor: str = ""
        for pagina in range(1, 21):  # 20 páginas de 40 = 800 anuncios, de sobra
            try:
                respuesta = await self.contexto.request.get(
                    (
                        API_MIS_ANUNCIOS
                        if not cursor
                        else f"{API_MIS_ANUNCIOS}?since={cursor}"
                    ),
                    headers=cabeceras,
                    timeout=30_000,
                )
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError(f"Error consultando tus anuncios: {exc}") from exc

            # El 401/403 puede ser un capricho puntual (mopc tras muchas
            # llamadas seguidas): un único reintento con pausa antes de dar
            # la sesión por caducada.
            reintento_401 = 1 if respuesta.status in (401, 403) else 0
            intentos_llamada = 1 + reintento_401
            for intento_llam in range(intentos_llamada):
                if intento_llam:
                    await asyncio.sleep(6.0)
                    cabeceras = await self._cabeceras_api(forzar=True)  # token nuevo
                    try:
                        respuesta = await self.contexto.request.get(
                            (
                                API_MIS_ANUNCIOS
                                if not cursor
                                else f"{API_MIS_ANUNCIOS}?since={cursor}"
                            ),
                            headers=cabeceras,
                            timeout=30_000,
                        )
                    except Exception as exc:  # noqa: BLE001
                        raise RuntimeError(f"Error consultando tus anuncios: {exc}") from exc
                if respuesta.status not in (401, 403):
                    break
            if respuesta.status in (401, 403):
                raise RuntimeError(
                    "Wallapop ha rechazado la petición (sesión caducada?). "
                    "Vuelve a iniciar sesión e inténtalo de nuevo."
                )
            if respuesta.status != 200:
                raise RuntimeError(
                    f"La API de anuncios respondió con el código {respuesta.status}."
                )

            try:
                cuerpo = await respuesta.json()
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError("La API devolvió una respuesta ilegible.") from exc

            # La respuesta puede venir como {"data": [...]} o directamente [...].
            elementos = cuerpo.get("data") if isinstance(cuerpo, dict) else cuerpo
            if not isinstance(elementos, list) or not elementos:
                break

            nuevos = 0
            for item in elementos:
                identificador = str(item.get("id") or "")
                if not identificador or identificador in vistos:
                    continue
                vistos.add(identificador)
                nuevos += 1
                anuncios.append(self._normalizar_anuncio(item))

            # El cursor para la siguiente vuelta está en meta.next.
            meta = cuerpo.get("meta") or {} if isinstance(cuerpo, dict) else {}
            siguiente = str((meta.get("next") or "") or "")
            if nuevos == 0 or not siguiente:
                break  # última página (o la API repetiría la misma)
            cursor = urllib.parse.quote(siguiente)
            await esperar_aleatorio(0.4, 1.2)

        self._log(f"Encontrados {len(anuncios)} anuncio(s) en tu cuenta.")
        return anuncios

    @staticmethod
    def _normalizar_anuncio(item: dict[str, Any]) -> dict[str, Any]:
        """Convierte un elemento de la API en un producto de nuestra BD."""
        imagenes = [
            (img.get("urls") or {}).get("big") or (img.get("urls") or {}).get("medium")
            for img in (item.get("images") or [])
        ]
        precio = (item.get("price") or {}).get("amount") or 0.0
        slug = item.get("slug") or item.get("id") or ""
        expirado = bool((item.get("expired") or {}).get("flag"))
        return {
            "titulo": (item.get("title") or "").strip() or "(sin título)",
            "descripcion": item.get("description") or "",
            "precio": float(precio),
            "categoria": str(item.get("category_id") or ""),
            "imagenes": [u for u in imagenes if u],
            "url_anuncio": f"https://es.wallapop.com/item/{slug}" if slug else "",
            "activo": 0 if expirado else 1,
            "reservado": int(BotWallapop._esta_reservado(item)),
            # Metadatos propios (se ignoran al guardar en la tabla "productos").
            "wallapop_id": str(item.get("id") or ""),
            "expirado": expirado,
        }

    async def _ids_recientes(self, intentos: int = 3) -> list[str]:
        """
        Ids de los anuncios de la PRIMERA página de la cuenta (los +recientes).

        UNA sola llamada a la API (nada de cursor): sirve para detectar la copia
        recién publicada, que siempre entra entre los 40 más nuevos. Se usa en
        vez de `obtener_mis_anuncios()` en cada verificación de publicación:
        esa re-descarga TODA la paginación (varias peticiones) y es una de las
        razones por las que cada renovación tardaba más de la cuenta.

        Returns:
            Lista de ids (strings). [] si no se consiguió la página, para que el
            llamador caiga al método de paginación completa (más lento, seguro).
        """
        assert self.contexto
        try:
            cabeceras = await self._cabeceras_api()
        except Exception:  # noqa: BLE001
            return []
        for _ in range(intentos):
            try:
                respuesta = await self.contexto.request.get(
                    API_MIS_ANUNCIOS, headers=cabeceras, timeout=30_000
                )
            except Exception:  # noqa: BLE001
                return []
            if respuesta.status != 200:
                await asyncio.sleep(2.0)
                continue
            try:
                cuerpo = await respuesta.json()
            except Exception:  # noqa: BLE001
                return []
            elementos = cuerpo.get("data") if isinstance(cuerpo, dict) else cuerpo
            if not isinstance(elementos, list):
                return []
            return [str(e.get("id") or "") for e in elementos if e.get("id")]
        return []

    async def cerrar_sesion(self) -> bool:
        """
        Cierra la sesión de Wallapop (logout real) y borra las cookies locales,
        de modo que el siguiente "Iniciar sesión" pueda entrar con OTRA cuenta.

        Returns:
            True si se completó el cierre de sesión.
        """
        assert self.pagina and self.contexto
        self._log("Cerrando sesión de Wallapop…")

        # 1) Intento "limpio": botón "Cerrar sesión" en los ajustes de perfil.
        try:
            await self.pagina.goto(URL_AJUSTES, wait_until="domcontentloaded", timeout=45_000)
            await esperar_aleatorio(2.5, 4.5)
            # El menú de cuenta de la cabecera también suele contener la opción.
            if await _clic_candidatos(self.pagina, SEL_CERRAR_SESION, 2500) is None:
                await _clic_candidatos(self.pagina, SEL_CUENTA_MENU, 2500)
                await esperar_aleatorio(0.8, 1.6)
                await _clic_candidatos(self.pagina, SEL_CERRAR_SESION, 2500)
            await esperar_aleatorio(2.0, 4.0)
        except Exception as exc:  # noqa: BLE001
            self._log(f"No pude usar el botón de cerrar sesión ({exc}); limpiaré cookies.")

        # 2) Limpieza de cookies como red de seguridad: garantiza que la próxima
        #    ejecución no reutilice la sesión anterior.
        try:
            await self.contexto.clear_cookies()
        except Exception:  # noqa: BLE001
            pass

        # 3) Verificamos que ya NO hay sesión.
        sin_sesion = True
        try:
            sin_sesion = await self.comprobar_sesion() is False
        except Exception:  # noqa: BLE001
            pass

        if sin_sesion:
            self._log("✔ Sesión cerrada. Ya puedes iniciar sesión con otra cuenta.")
        else:
            self._log("⚠ No pude confirmar el cierre de sesión en Wallapop.")
        return sin_sesion

    # -- Navegación ---------------------------------------------------------
    async def _ir_a(self, url: str) -> None:
        """Navega con una pausa humana antes y después."""
        assert self.pagina
        await esperar_aleatorio(1.5, 3.5)
        await self.pagina.goto(url, wait_until="domcontentloaded", timeout=45_000)
        await esperar_aleatorio(2.0, 4.5)
        await self._scroll_suave()

    async def _scroll_suave(self) -> None:
        """Desplazamiento progresivo para imitar la lectura de una persona."""
        assert self.pagina
        altura = await self.pagina.evaluate("document.body.scrollHeight")
        posicion = 0
        while posicion < altura:
            posicion += random.randint(250, 550)
            await self.pagina.evaluate(f"window.scrollTo(0, {posicion})")
            await esperar_aleatorio(0.25, 0.7)

    # -- Datos del anuncio vía API -----------------------------------------

    async def obtener_anuncio_completo(self, wallapop_id: str) -> dict[str, Any]:
        """
        Descarga el anuncio COMPLETO desde la API interna (GET /items/{id}).

        Devuelve el JSON tal cual (título, descripción, precio, taxonomy,
        type_attributes, location, shipping e imágenes en orden).
        """
        assert self.contexto
        respuesta = await self.contexto.request.get(
            f"{API_ITEM}/{wallapop_id}",
            headers=await self._cabeceras_api(),
            timeout=30_000,
        )
        if respuesta.status != 200:
            raise RuntimeError(
                f"No pude leer el anuncio {wallapop_id} (código {respuesta.status})."
            )
        return await respuesta.json()

    @staticmethod
    def _urls_fotos(item: dict[str, Any]) -> list[str]:
        """Extrae las URLs de las fotos del anuncio EN ORDEN."""
        urls: list[str] = []
        for img in item.get("images") or []:
            u = (img.get("urls") or {}).get("big") or (img.get("urls") or {}).get("medium")
            if u:
                urls.append(u)
        return urls

    def _descargar_fotos(self, urls: list[str]) -> list[str]:
        """
        Re-descarga las fotos desde la CDN a ficheros temporales (mismo orden).

        Se descargan EN PARALELO con un pequeño pool de hilos (4): la CDN
        tarda ~1-2 s por foto en serie y las renovaciones con muchas fotos
        ganan decenas de segundos por anuncio. El ORDEN se conserva: cada
        foto va a su propio fichero numerado NN.jpg.

        Returns:
            Rutas locales de las fotos, en el mismo orden que `urls`.
        """
        directorio = Path(tempfile.mkdtemp(prefix="wallaren_fotos_"))

        def _una(indice_url: tuple[int, str]) -> str:
            i, url = indice_url
            destino = directorio / f"{i:02d}.jpg"
            peticion = urllib.request.Request(
                url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://es.wallapop.com/"}
            )
            with urllib.request.urlopen(peticion, timeout=30) as respuesta, open(destino, "wb") as fh:
                fh.write(respuesta.read())
            return str(destino)

        if not urls:
            return []
        # ThreadPoolExecutor.map respeta el orden de la lista ⇒ orden garantizado.
        with ThreadPoolExecutor(max_workers=min(4, len(urls))) as pool:
            return list(pool.map(_una, enumerate(urls)))

    async def _firma_foto_url(self, url: str) -> Optional[str]:
        """
        Calcula una FIRMA visual de una foto remota (para comparar contenidos).

        Se hace en el propio navegador con un canvas: descarga la imagen, la
        reduce a 16x16 y devuelve la LUMINANCIA media de cada celda (256 valores
        de 0 a 255) codificada como base64. Se usa luminancia (no umbral
        blanco/negro) porque los umbrales degeneran en firmas idénticas con
        fotos claras y hacían la comparación poco fiable.

        Así se pueden comparar dos fotos distintas (misma foto re-codificada por
        Wallapop) sin depender de que los bytes sean idénticos.

        Returns:
            La firma (256 bytes en base64) o None si no se pudo leer la foto.
        """
        assert self.pagina
        try:
            return await self.pagina.evaluate(
                """
                async (url) => {
                  const img = new Image();
                  img.crossOrigin = 'anonymous';
                  img.src = url;
                  try { await img.decode(); } catch (e) { return null; }
                  const w = 16, h = 16;
                  const c = document.createElement('canvas');
                  c.width = w; c.height = h;
                  const ctx = c.getContext('2d');
                  ctx.drawImage(img, 0, 0, w, h);
                  let datos;
                  try { datos = ctx.getImageData(0, 0, w, h).data; }
                  catch (e) { return null; }
                  const bytes = new Uint8Array(w * h);
                  for (let i = 0; i < datos.length; i += 4) {
                    bytes[i / 4] = Math.round((datos[i] + datos[i+1] + datos[i+2]) / 3);
                  }
                  let bin = '';
                  for (const b of bytes) bin += String.fromCharCode(b);
                  return btoa(bin);
                }
                """,
                url,
            )
        except Exception:  # noqa: BLE001 - si falla, no hay firma
            return None

    @staticmethod
    def _distancia_firmas(a: str, b: str) -> float:
        """
        Diferencia media por celda entre dos firmas (0 = idénticas).

        Ambas firmas son 256 bytes en base64 con la luminancia media de cada
        celda; se devuelve la diferencia absoluta media (0-255).
        """
        import base64

        try:
            da = base64.b64decode(a)
            db = base64.b64decode(b)
        except Exception:  # noqa: BLE001
            return 255.0
        if len(da) != len(db) or not da:
            return 255.0
        return sum(abs(x - y) for x, y in zip(da, db)) / len(da)

    async def _orden_fotos_coincide(
        self, item_original: dict[str, Any], id_nuevo: str
    ) -> tuple[bool, list[int]]:
        """
        Comprueba si el anuncio recién publicado conserva el ORDEN de las fotos.

        Compara, foto a foto, la firma visual de cada imagen original con la de
        la nueva (por parecido, no por bytes), y devuelve si el orden coincide
        y, si no, la posición que ocupa cada foto original en el nuevo anuncio.

        Returns:
            (coincide, posiciones) — `posiciones[i]` = índice que ocupa en el
            anuncio nuevo la foto i del original (o -1 si no se encontró).
        """
        try:
            nuevo = await self.obtener_anuncio_completo(id_nuevo)
        except Exception:  # noqa: BLE001
            return (False, [])
        urls_orig = self._urls_fotos(item_original)
        urls_nuevo = self._urls_fotos(nuevo)
        if len(urls_orig) != len(urls_nuevo):
            return (False, [])

        firmas_orig = [await self._firma_foto_url(u) for u in urls_orig]
        firmas_nuevo = [await self._firma_foto_url(u) for u in urls_nuevo]
        # Recién publicado, la CDN puede tardar en servir las fotos nuevas; si
        # alguna no se pudo leer se reintenta unas cuantas veces ANTES de
        # concluir, para no dar un falso negativo (que provocaría borrar y
        # resubir sin necesidad).
        for _ in range(6):
            if all(f is not None for f in firmas_orig) and all(
                f is not None for f in firmas_nuevo
            ):
                break
            await asyncio.sleep(2.0)
            firmas_orig = [await self._firma_foto_url(u) for u in urls_orig]
            firmas_nuevo = [await self._firma_foto_url(u) for u in urls_nuevo]
        if any(f is None for f in firmas_orig) or any(f is None for f in firmas_nuevo):
            # Sin poder leer alguna foto NO se puede verificar: se considera
            # NO coincidente para forzar un reintento/relectura (nunca dar por
            # bueno un orden que no se ha podido comprobar).
            return (False, [])

        posiciones: list[int] = []
        for f in firmas_orig:
            distancias = [self._distancia_firmas(f, g) for g in firmas_nuevo]
            i = len(posiciones)
            mejor = min(range(len(distancias)), key=lambda k: distancias[k])
            # Con fotos REPETIDAS en el anuncio hay empate: si la de su misma
            # posición es igual de parecida, está en su sitio.
            posiciones.append(i if distancias[i] <= distancias[mejor] + 1.0 else mejor)

        coincide = posiciones == list(range(len(urls_orig)))
        return (coincide, posiciones)

    async def borrar_anuncio_api(self, wallapop_id: str) -> bool:
        """
        Borra un anuncio por su id usando la API interna (DELETE /items/{id}).

        Returns:
            True si Wallapop confirmó el borrado (204).
        """
        assert self.contexto
        respuesta = await self.contexto.request.delete(
            f"{API_ITEM}/{wallapop_id}",
            headers=await self._cabeceras_api(),
            timeout=30_000,
        )
        if respuesta.status not in (200, 204):
            raise RuntimeError(
                f"No pude borrar el anuncio {wallapop_id} (código {respuesta.status})."
            )
        return True

    async def reordenar_fotos_api(
        self, wallapop_id: str, item_objetivo: dict[str, Any]
    ) -> bool:
        """
        Deja las fotos del anuncio `wallapop_id` en el MISMO orden que
        `item_objetivo`, usando la API interna (sin borrar ni resubir).

        Wallapop sube todas las fotos en una sola petición al pulsar Continuar y
        a veces intercambia la 1ª y la 2ª. Este método reproduce lo que hace el
        editor al guardar: un PUT /items/{id} con la lista `pictures` en el orden
        deseado. Los datos (título, descripción, precio, categoría, estado,
        marca, ubicación y envío) se envían idénticos, así que el anuncio no
        cambia salvo el orden de las fotos.

        Returns:
            True si el anuncio quedó con el orden correcto.
        """
        assert self.contexto
        # Se usa el mismo endpoint que el editor (GET /items/{id}/edit), que
        # incluye `shipping.cost_configuration_id`, necesario para el PUT.
        respuesta_get = await self.contexto.request.get(
            f"{API_ITEM}/{wallapop_id}/edit",
            headers=await self._cabeceras_api(),
            timeout=30_000,
        )
        if respuesta_get.status != 200:
            return False
        actual = await respuesta_get.json()
        imgs = actual.get("images") or []
        objetivo_imgs = item_objetivo.get("images") or []
        if len(imgs) != len(objetivo_imgs) or not imgs:
            return False

        # Emparejar cada foto actual con su foto del objetivo por firma visual.
        urls_act = self._urls_fotos(actual)
        urls_obj = self._urls_fotos(item_objetivo)
        firmas_act = [await self._firma_foto_url(u) for u in urls_act]
        firmas_obj = [await self._firma_foto_url(u) for u in urls_obj]
        if any(f is None for f in firmas_act) or any(f is None for f in firmas_obj):
            return False
        # Para cada foto del objetivo, la posición de la foto actual equivalente.
        usados: set[int] = set()
        indices: list[int] = []
        for fo in firmas_obj:
            distancias = [
                (self._distancia_firmas(fo, fa), k) for k, fa in enumerate(firmas_act)
            ]
            distancias.sort()
            elegido = next((k for _, k in distancias if k not in usados), None)
            if elegido is None:
                return False
            usados.add(elegido)
            indices.append(elegido)

        # Lista `pictures` en el orden objetivo.
        pictures = [
            {"id": imgs[k].get("id"), "order": i} for i, k in enumerate(indices)
        ]

        ta = actual.get("type_attributes") or {}
        taxonomy = actual.get("taxonomy") or []
        loc = actual.get("location") or {}
        envio = actual.get("shipping") or {}
        precio = ((actual.get("price") or {}).get("cash") or {}).get("amount") or 0
        peso = float((ta.get("up_to_kg") or {}).get("value", 2) or 2)
        cuerpo: dict[str, Any] = {
            "attributes": {
                "brand": (ta.get("brand") or {}).get("value"),
                "title": (actual.get("title") or {}).get("original", ""),
                "description": (actual.get("description") or {}).get("original", ""),
                "condition": (ta.get("condition") or {}).get("value"),
                # Wallapop espera enteros aquí (30, no 30.0).
                "price_amount": int(precio) if float(precio).is_integer() else precio,
            },
            "category_leaf_id": str(taxonomy[-1].get("id")) if taxonomy else None,
            "apply_discount": False,
            "location": {
                "latitude": loc.get("latitude"),
                "longitude": loc.get("longitude"),
                "approximated": loc.get("approximated", True),
            },
            "delivery": {
                "allowed_by_user": envio.get("user_allows_shipping", True),
                "max_weight_kg": int(peso) if peso.is_integer() else peso,
                "cost_configuration_id": envio.get("cost_configuration_id"),
            },
            "pictures": pictures,
        }

        respuesta = await self.contexto.request.put(
            f"{API_ITEM}/{wallapop_id}",
            headers={
                **await self._cabeceras_api(),
                "Accept": "application/vnd.upload-v2+json",
                "Content-Type": "application/json",
                "deviceos": "0",
                "x-deviceos": "0",
            },
            data=json.dumps(cuerpo),
            timeout=30_000,
        )
        if respuesta.status not in (200, 204):
            self._log(f"  ⚠ reordenar por API respondió {respuesta.status}")
            return False

        # Verificar que el orden quedó bien.
        await esperar_aleatorio(2.0, 4.0)
        coincide, _ = await self._orden_fotos_coincide(item_objetivo, wallapop_id)
        return coincide

    # -- Publicación en el asistente (navegador) ----------------------------

    async def _paso_actual(self) -> str:
        """
        Devuelve el id del paso ACTIVO del asistente (p.ej. 'step-category').

        El asistente (Angular) va añadiendo los pasos al DOM y NUNCA quita los
        anteriores, así que el activo es el ÚLTIMO visible en orden de documento.
        Se ignoran los pasos transitorios de carga ('step-loading').
        """
        assert self.pagina
        return await self.pagina.evaluate(
            """
            () => {
              const pasos = [...document.querySelectorAll('[id^="step-"]')]
                .filter(e => !/loading/i.test(e.id))
                .filter(e => e.offsetParent !== null);
              if (!pasos.length) {
                const todos = [...document.querySelectorAll('[id^="step-"]')]
                  .filter(e => !/loading/i.test(e.id));
                return todos.length ? todos[todos.length-1].id : '';
              }
              return pasos[pasos.length-1].id;
            }
            """
        )

    async def _paso_accionable(self) -> str:
        """
        Id del ÚLTIMO paso visible que ya tiene un botón de continuar.

        No siempre coincide con `_paso_actual`: p.ej. tras elegir la categoría, el
        asistente crea `step-listing` (con su botón) mientras `step-category` sigue
        presente sin botón. El botón a pulsar es el del paso accionable.
        """
        assert self.pagina
        return await self.pagina.evaluate(
            """
            () => {
              const pasos = [...document.querySelectorAll('[id^="step-"]')]
                .filter(e => !/loading/i.test(e.id))
                .filter(e => e.offsetParent !== null)
                .filter(e => e.querySelector('[data-testid="continue-button"], [data-testid="continue-action-button"]'));
              return pasos.length ? pasos[pasos.length-1].id : '';
            }
            """
        )

    async def _esperar_paso(self, paso: str, segundos: int = 90) -> bool:
        """
        Espera hasta que el asistente esté en el paso indicado ('title', 'photo',
        'category' o 'listing'). Devuelve True si se alcanzó.

        Se considera alcanzado si el paso es el ACTIVO o si ya tiene un botón de
        continuar (algunos pasos, p.ej. «category», no lo tienen nunca porque el
        asistente avanza solo).
        """
        assert self.pagina
        objetivo = f"step-{paso}"
        for _ in range(segundos):
            if await self._paso_actual() == objetivo or await self._paso_accionable() == objetivo:
                await esperar_aleatorio(1.0, 2.0)
                return True
            await asyncio.sleep(1)
        self._log(f"  ⚠ no llegué al paso «{paso}» (estoy en «{await self._paso_actual()}»)")
        return False

    async def _continuar(self) -> bool:
        """
        Pulsa el botón «Continuar»/«Publicar» del ÚLTIMO paso accionable.

        El asistente tiene TODOS los pasos en el DOM, así que el botón debe
        clicarse DENTRO del último paso que realmente lo tenga (p.ej. tras elegir
        la categoría, el asistente avanza solo a «listing» sin que «category»
        llegue a tener botón). Se usa un clic REAL de Playwright (el clic por
        JavaScript NO dispara el manejador de Angular) y se espera a que el botón
        deje de estar deshabilitado.
        """
        assert self.pagina
        # Esperar a que exista un paso accionable (puede tardar tras un avance).
        paso = ""
        for _ in range(30):
            paso = await self._paso_accionable()
            if paso:
                break
            await asyncio.sleep(1)
        if not paso:
            self._log("  ⚠ no hay ningún paso con botón de continuar")
            return False
        boton = self.pagina.locator(
            f'#{paso} [data-testid="continue-button"], '
            f'#{paso} [data-testid="continue-action-button"]'
        ).first
        try:
            # Esperar a que el botón esté habilitado (el asistente lo bloquea
            # hasta que el paso es válido) y clicarlo de verdad.
            for _ in range(30):
                if await boton.count() and await boton.is_enabled():
                    break
                await asyncio.sleep(1)
            await boton.click(timeout=10_000)
            return True
        except Exception as exc:  # noqa: BLE001
            self._log(f"  ⚠ no pude pulsar continuar en «{paso}»: {exc}")
            return False

    async def _esperar_opciones(self, intentos: int = 12) -> list[str]:
        """Espera a que aparezcan opciones visibles de un desplegable y las devuelve."""
        assert self.pagina
        for _ in range(intentos):
            opciones = await self.pagina.evaluate(
                """
                () => [...document.querySelectorAll('[role=option]')]
                    .filter(e => e.offsetParent !== null)
                    .map(e => e.getAttribute('aria-label') || e.innerText || '')
                    .map(t => t.trim()).filter(Boolean)
                """
            )
            if opciones:
                return opciones
            await asyncio.sleep(0.5)
        return []

    async def _contar_fotos_asistente(self) -> int:
        """Nº de fotos ya presentes en el paso «photo» del asistente."""
        assert self.pagina
        return await self.pagina.evaluate(
            """
            () => {
              const pasos = [...document.querySelectorAll('[id^="step-"]')];
              const paso = pasos.find(e => e.id === 'step-photo') || pasos[pasos.length-1];
              if (!paso) return 0;
              return paso.querySelectorAll('.DropAreaPreview__preview-image').length;
            }
            """
        )

    async def _subir_fotos_ordenadas(self, fotos_locales: list[str]) -> None:
        """
        Sube las fotos al asistente UNA A UNA, en orden estricto.

        Wallapop sube cada foto en una petición separada y EN PARALELO, así que
        si se envían todas juntas la 1ª y la 2ª pueden intercambiarse. Se sube
        cada foto, se espera a que aparezca su miniatura y solo entonces se pasa
        a la siguiente. Además se insertan en el MISMO input, que va acumulando.
        """
        assert self.pagina
        entrada = self.pagina.locator('input[type="file"]').first
        total_enviadas = 0
        for i, ruta in enumerate(fotos_locales):
            await entrada.set_input_files(ruta)
            # Esperar a que el nº de miniaturas aumente (foto registrada).
            for _ in range(40):
                n = await self._contar_fotos_asistente()
                if n > total_enviadas:
                    total_enviadas = n
                    break
                await asyncio.sleep(0.5)
            await esperar_aleatorio(0.8, 1.6)
        self._log(f"  subidas {total_enviadas} foto(s) en orden")

    async def publicar_por_asistente(
        self,
        item: dict[str, Any],
        fotos_locales: list[str],
    ) -> Optional[str]:
        """
        Publica un anuncio desde cero usando el asistente web de Wallapop,
        rellenando los MISMOS datos y subiendo las fotos EN ORDEN.

        Args:
            item:          JSON completo del anuncio original (API /items/{id}).
            fotos_locales: rutas locales de las fotos, en el orden original.

        Returns:
            El id del anuncio nuevo, o None si no se pudo confirmar.
        """
        assert self.pagina
        ta = item.get("type_attributes") or {}
        titulo = (item.get("title") or {}).get("original", "").strip()
        descripcion = (item.get("description") or {}).get("original", "")
        precio = ((item.get("price") or {}).get("cash") or {}).get("amount") or 0
        marca = (ta.get("brand") or {}).get("value")
        estado_txt = (ta.get("condition") or {}).get("text") or ""

        self._log(f"Publicando en el asistente: {titulo}")

        # Ids existentes ANTES de publicar, para identificar el anuncio nuevo y
        # NO confundirlo con el original. La lista completa solo si la primera
        # página falla (caso rarísimo, cuenta con >40 y payload enlíado).
        ids_antes = set(await self._ids_recientes())
        if not ids_antes:
            ids_antes = {
                a.get("wallapop_id") for a in await self.obtener_mis_anuncios()
            }
        # El original NUNCA puede pasar por la copia nueva (en cuentas de más de
        # 40 anuncios no sale en la primera página y se confundía con ella).
        if item.get("id"):
            ids_antes.add(str(item["id"]))

        # 1) Abrir el asistente y elegir el tipo de anuncio.
        await self._ir_a(URL_PUBLICAR)
        await esperar_aleatorio(3.0, 5.0)
        await _clic_candidatos(
            self.pagina,
            ['text="Algo que ya no necesito"', 'button:has-text("Algo que ya no necesito")'],
            8_000,
        )
        await esperar_aleatorio(3.0, 5.0)

        # 2) Paso "title": resumen = título del anuncio.
        await self._esperar_paso("title")
        campo_resumen = self.pagina.locator("#summary").first
        await escribir_progresivo(self.pagina, campo_resumen, titulo)
        await esperar_aleatorio(2.0, 3.0)
        await self._continuar()
        await self._esperar_paso("photo")

        # 3) Paso "photo": subir TODAS las fotos EN ORDEN, de una en una.
        #    Wallapop sube cada foto en una petición aparte y EN PARALELO; si se
        #    sueltan todas de golpe, la 1ª y la 2ª compiten y a veces salen
        #    intercambiadas. Subirlas de una en una y esperar a que cada una
        #    aparezca en el asistente hace que el orden sea estable.
        if fotos_locales:
            await self._subir_fotos_ordenadas(fotos_locales)
            await esperar_aleatorio(2.0, 4.0)
        await self._continuar()
        await self._esperar_paso("category")

        # 4) Paso "category": abrir el desplegable y bajar nivel a nivel usando
        #    los nombres traducidos al español (diccionario CATEGORIAS_ES).
        await _clic_candidatos(self.pagina, ['text="Categoría y subcategoría"'], 8_000)
        await esperar_aleatorio(1.5, 2.5)
        for nombre_nivel in await self._camino_categoria(item):
            await self._elegir_opcion_por_texto(nombre_nivel)
        # Anuncio cuya categoría es solo la RAÍZ (sin subcategoría): el asistente
        # no avanza y ofrece la opción «Sólo seleccionar "<categoría>"».
        solo = self.pagina.get_by_role("option", name=re.compile(r"^S[óo]lo seleccionar", re.I))
        if await solo.count() and await solo.last.is_visible():
            self._log("  categoría sin subcategoría: elijo «Sólo seleccionar…»")
            await solo.last.click()
            await esperar_aleatorio(1.5, 2.5)
        # Al elegir la hoja, el asistente AVANZA SOLO al paso «listing» (no hay
        # botón «Continuar» en «category»). Cerramos el desplegable y esperamos a
        # que el paso «listing» esté listo (título + estado); NO se pulsa ningún
        # botón aquí para no publicar antes de rellenar los datos.
        await self.pagina.keyboard.press("Escape")
        await esperar_aleatorio(1.0, 2.0)
        await self._esperar_paso("listing")

        # 5) Paso "listing": título, descripción, precio, marca, estado, envío.
        await self._rellenar_listing(item)

        # 6) Publicar y confirmar la URL /app/catalog/published.
        await self._continuar()
        await esperar_aleatorio(8.0, 14.0)

        try:
            await self.pagina.wait_for_url("**/app/catalog/published**", timeout=20_000)
        except TiempoExplayError:
            pass

        # El anuncio nuevo es el que NO estaba antes. Releo unas cuantas veces
        # porque el catálogo puede tardar unos segundos en mostrar la copia.
        # Solo la PRIMERA página (los recientes): 1 llamada en vez de re-paginar
        # toda la cuenta en cada reintento. Si en 6 intentos nada, queda el
        # rescate de título (que sí re-pagina completo una vez).
        for _ in range(6):
            for nuevo in await self._ids_recientes():
                if nuevo and nuevo not in ids_antes and await self._tiene_titulo(nuevo, titulo):
                    return nuevo
            await asyncio.sleep(3.0)

        # ÚLTIMO recurso: el anuncio más reciente con el mismo título, PERO
        # excluyendo TODO lo que ya existía antes de publicar. Devolver el id
        # del ORIGINAL provocaba que `renovar_anuncio` lo borrara creyendo que
        # era la copia nueva = pérdida total del anuncio (caso Mercedes E350).
        return await self._ultimo_anuncio_por_titulo(titulo, excluir=ids_antes)

    async def _tiene_titulo(self, wallapop_id: str, titulo: str) -> bool:
        """
        ¿El anuncio se titula así? Un id que no estaba en la primera página NO
        basta para darlo por copia nueva: si se vende o borra otro anuncio, uno
        antiguo sube a esa página, y el flujo podía borrarlo o borrar el original.
        """
        try:
            item = await self.obtener_anuncio_completo(wallapop_id)
        except Exception:  # noqa: BLE001
            return False
        return (item.get("title") or {}).get("original", "").strip() == titulo

    async def _arbol_categorias(self) -> dict[str, str]:
        """
        Mapa id -> nombre en ESPAÑOL de TODAS las categorías y subcategorías,
        descargado EN VIVO de la API interna (GET /categories).

        La API devuelve EXACTAMENTE los nombres que muestra el desplegable del
        asistente de publicación, así que mapear por id de la `taxonomy` del
        anuncio evita mantener traducciones a mano (CATEGORIAS_ES queda como
        simple respaldo por si la API no respondiera).

        CACHÉ EN DISCO (nov-2026): el árbol casi nunca cambia y se necesita en
        CADA publicación; se escribe a `.cache_categorias.json` con la fecha y
        se reutiliza durante el mismo día. Así no se descargan 997 nombres una
        vez por anuncio. Si la API falla y hay caché (aunque sea de otro día),
        se usa la caché.

        Returns:
            {id_str: nombre_es} — p. ej. {"10167": "Recambios de coches y
            furgonetas", "10330": "Carrocerías", …}
        """
        if self.mapa_categorias is not None:
            return self.mapa_categorias

        fichero_cache = BASE_DIR / ".cache_categorias.json"
        hoy = datetime.now().strftime("%Y-%m-%d")
        def _leer_cache() -> dict[str, str]:
            try:
                contenido = json.loads(fichero_cache.read_text(encoding="utf-8"))
                if isinstance(contenido, dict) and contenido.get("mapa"):
                    return dict(contenido["mapa"])
            except Exception:  # noqa: BLE001
                pass
            return {}

        def _escribir_cache(mapa: dict[str, str]) -> None:
            """Guarda {fecha, mapa} de forma atómica (tmp + rename)."""
            try:
                temporario = fichero_cache.with_suffix(".tmp")
                temporario.write_text(
                    json.dumps({"fecha": hoy, "mapa": mapa}, ensure_ascii=False),
                    encoding="utf-8",
                )
                temporario.replace(fichero_cache)
            except Exception:  # noqa: BLE001
                pass  # sin caché no pasa nada: se descarga otros días

        # Caché del MISMO DÍA: la API puede quedar en paz; ni siquiera se consulta.
        try:
            cach_hoy = json.loads(fichero_cache.read_text(encoding="utf-8"))
            if (
                isinstance(cach_hoy, dict)
                and cach_hoy.get("fecha") == hoy
                and cach_hoy.get("mapa")
            ):
                self.mapa_categorias = dict(cach_hoy["mapa"])
                self._log(
                    f"Árbol de categorías: {len(self.mapa_categorias)} nombre(s) ES "
                    f"(caché en disco de hoy)."
                )
                return self.mapa_categorias
        except Exception:  # noqa: BLE001
            pass

        mapa: dict[str, str] = {}
        assert self.contexto
        try:
            respuesta = await self.contexto.request.get(
                API_CATEGORIAS,
                headers={
                    "Accept": "application/json",
                    # IMPRESCINDIBLE: sin es-ES la API devuelve los nombres en
                    # inglés; con es-ES devuelve EXACTAMENTE los textos del
                    # desplegable del asistente de publicación.
                    "Accept-Language": "es-ES,es;q=0.9",
                },
                timeout=30_000,
            )
            if respuesta.status == 200:
                datos = await respuesta.json()
                raices = datos.get("categories") if isinstance(datos, dict) else datos

                def _recorrer(cats) -> None:
                    for cat in cats or []:
                        cid = str(cat.get("id") or "")
                        nombre = str(cat.get("name") or "").strip()
                        if cid and nombre:
                            mapa[cid] = nombre
                        _recorrer(cat.get("subcategories"))

                _recorrer(raices)
                self.mapa_categorias = mapa
                _escribir_cache(mapa)
                self._log(
                    f"Árbol de categorías: {len(mapa)} nombre(s) ES "
                    f"(descargado hoy de la API y cacheado en disco)."
                )
            else:
                # La API no respondió bien: si hay caché (aunque sea vieja), sirve.
                mapa_cache = _leer_cache()
                if mapa_cache:
                    self._log(
                        f"⚠ La API de categorías respondió {respuesta.status}; "
                        f"uso caché en disco ({len(mapa_cache)} nombre(s))."
                    )
                else:
                    self._log(
                        f"⚠ La API de categorías respondió {respuesta.status}. Usaré CATEGORIAS_ES."
                    )
                self.mapa_categorias = mapa_cache if mapa_cache else {}
        except Exception as exc:  # noqa: BLE001
            mapa_cache = _leer_cache()
            self.mapa_categorias = mapa_cache if mapa_cache else {}
            if mapa_cache:
                self._log(
                    f"⚠ No pude descargar el árbol de categorías ({exc}); "
                    f"uso caché en disco ({len(mapa_cache)} nombre(s))."
                )
            else:
                self._log(f"⚠ No pude descargar el árbol de categorías ({exc}). Usaré CATEGORIAS_ES.")

        return self.mapa_categorias or {}

    async def _camino_categoria(self, item: dict[str, Any]) -> list[str]:
        """
        Nombres (en ESPAÑOL) de la categoría del anuncio, de la raíz a la hoja.

        Fuente primaria: árbol de la API por ID (`_arbol_categorias`), que son
        justo los nombres del desplegable. Respaldo: diccionario CATEGORIAS_ES
        (inglés → español) por si algún id no apareciera en el árbol.
        """
        taxonomy = item.get("taxonomy") or []
        mapa = await self._arbol_categorias()
        camino: list[str] = []
        for nivel in taxonomy:
            identificador = str(nivel.get("id") or "")
            nombre_en = nivel.get("name") or ""
            traducido = mapa.get(identificador) or CATEGORIAS_ES.get(nombre_en)
            if not traducido:
                self._log(
                    f"  ⚠ categoría sin traducir: «{nombre_en}» "
                    f"(id {identificador or '?'}; no está ni en la API ni en CATEGORIAS_ES)"
                )
                traducido = nombre_en  # intento directo por si ya estuviera en ES
            camino.append(traducido)
        return camino

    async def _elegir_opcion_por_texto(self, texto: str) -> bool:
        """
        Clica la opción visible del desplegable cuyo texto coincide con `texto`.

        Estrategia:
          1. Coincidencia EXACTA del nombre accesible.
          2. Coincidencia por contenido (substring).
          3. Fallback DIFUSO: si nada coincide a la letra, elige la opción
             visible más parecida al texto pedido (Wallapop cambia textos con
             facilidad y así el asistente no se clava en el paso de categoría).
          4. Si nada se parece: registra las opciones visibles para poder
             ajustar la traducción y no quedarse sin pistas.

        Se usa `get_by_role("option", …)` (maneja comillas y caracteres
        especiales).

        Returns:
            True si se clicó alguna opción.
        """
        import difflib

        assert self.pagina

        async def _clic(nombre: str) -> bool:
            loc = self.pagina.get_by_role("option", name=nombre, exact=True)
            if await loc.count() == 0:
                loc = self.pagina.get_by_role("option", name=nombre, exact=False)
            # Breve reintento: la lista puede tardar en renderizarse.
            for _ in range(3):
                if await loc.count() > 0:
                    break
                await asyncio.sleep(0.5)
            if await loc.count() == 0:
                return False
            self._log(f"  eligiendo «{nombre}»")
            # La última coincidencia suele ser la opción real (las primeras
            # pueden ser sugerencias "fantasma" de otro desplegable).
            await loc.last.click()
            await esperar_aleatorio(1.5, 2.5)
            return True

        # 1) y 2): coincidencia directa.
        if await _clic(texto):
            return True

        # 3) Fallback difuso con las opciones visibles.
        opciones = await self._esperar_opciones()
        if opciones:
            puntuadas = sorted(
                (
                    (difflib.SequenceMatcher(None, texto.lower(), o.lower()).ratio(), o)
                    for o in opciones
                ),
                reverse=True,
            )
            parecido, mejor = puntuadas[0]
            if parecido >= 0.7:
                self._log(
                    f"  «{texto}» no está tal cual en el desplegable; elijo la "
                    f"más parecida «{mejor}» ({parecido:.0%} de similitud)."
                )
                return await _clic(mejor)

            # 4) Diagnóstico: enseñar qué hay de verdad en el desplegable.
            self._log(f"  ✘ «{texto}» no aparece en el desplegable.")
            self._log(f"    Opciones visibles: {', '.join(opciones)}")
            self._log(f"    Compara «{texto}» con esas opciones y ajusta la traducción si hace falta.")
        return False

    async def _rellenar_listing(self, item: dict[str, Any]) -> None:
        """
        Rellena el paso final de publicación con los datos EXACTOS del anuncio.

        El asistente autogenera título/descripción (y suele dejar Marca) al entrar
        en el paso «listing»; el precio y el estado los deja VACÍOS. Se rellena
        todo en un solo paso rápido y se comprueba al final que no queda ningún
        obligatorio vacío, para que la PRIMERA publicación no falle ni haya que
        repetir el proceso.

        Orden: título, descripción, precio, estado y (si hace falta) marca.
        """
        assert self.pagina
        ta = item.get("type_attributes") or {}
        titulo = (item.get("title") or {}).get("original", "").strip()
        descripcion = (item.get("description") or {}).get("original", "")
        precio = ((item.get("price") or {}).get("cash") or {}).get("amount") or 0
        valor_precio = str(int(precio)) if float(precio).is_integer() else str(precio)

        # 1) Esperar a que el paso «listing» esté listo (título y estado presentes).
        await self._esperar_listing_listo()

        # 2) Título y descripción (se SOBRESCRIBEN los autogenerados).
        await self._escribir_y_verificar("#title", titulo)
        if descripcion:
            await self._escribir_y_verificar("#description", descripcion)

        # 3) Precio (lo deja vacío el asistente; sin decimales si es entero).
        campo_precio = self.pagina.locator("#price_amount").first
        if await campo_precio.count() > 0:
            await campo_precio.fill("")
            await campo_precio.fill(valor_precio)

        # 4) Estado (condición): la API da `value` en inglés; se traduce al ES.
        await self._fijar_estado(ta)

        # 5) Marca: el combo-box suele venir AUTO-RELLENADO desde el resumen; si ya
        #    tiene el valor correcto NO se toca (tocarlo lo invalida). Si está
        #    vacía y es «Marca*» obligatoria, se rellena (adivinada del título).
        await self._fijar_marca(ta, titulo=titulo)

        # 5b) Color (p. ej. Relojes): desplegable multiselección «Color*»; si la
        #     categoría no lo tiene, _fijar_color no hace nada.
        await self._fijar_color(ta)

        # 5c) Envío: igual que el original (antes de revisar el tamaño).
        await self._fijar_envio(item)

        # 6) Comprobación final: nada obligatorio vacío antes de publicar.
        await self._esperar_campos_completos(titulo, descripcion, valor_precio, ta=ta)

    async def _esperar_listing_listo(self, segundos: int = 15) -> None:
        """Espera a que el paso «listing» tenga el título y el desplegable de estado."""
        assert self.pagina
        for _ in range(segundos * 2):
            listo = await self.pagina.evaluate(
                """
                () => !!(document.querySelector('#title')
                         && document.querySelector('#price_amount')
                         && document.querySelector('walla-dropdown[aria-label="Estado*"]'))
                """
            )
            if listo:
                await asyncio.sleep(0.5)
                return
            await asyncio.sleep(0.5)

    async def _fijar_estado(self, ta: dict[str, Any]) -> None:
        """
        Elige el estado (condición) en el desplegable «Estado*» del listing.

        IMPORTANTE (oct-2026): la API a veces viene SIN `condition.value`
        (p. ej. TP-LINK TL-WN822N, Puerto OTG Galaxy Tab: None). Sin estado
        el asistente NO publica (obligatorio). En ese caso (o si el valor
        es cualquier otro no traducible) se pone «En buen estado» = "usado",
        que es lo que figura en el panel como "Segunda mano".
        """
        assert self.pagina
        condicion = ta.get("condition") or {}
        estado_txt = CONDICIONES_ES.get(condicion.get("value") or "", "")
        valor_original = condicion.get("value") or ""
        if not estado_txt:
            estado_txt = CONDICIONES_ES["used"]
            if valor_original:
                self._log(
                    f"  estado {valor_original!r} sin traducción conocida; "
                    f"pongo «{estado_txt}» por defecto (obligatorio para publicar)"
                )
            else:
                self._log(
                    f"  Wallapop no guarda estado en este anuncio; "
                    f"pongo «{estado_txt}» por defecto (obligatorio para publicar)"
                )
        estado_actual = await self._leer_estado()
        if (estado_actual or "").strip().lower() == estado_txt.strip().lower():
            return
        try:
            if not await self._abrir_desplegable(
                self.pagina.locator('walla-dropdown[aria-label="Estado*"]').first
            ):
                self._log("  ⚠ no pude abrir el desplegable de Estado")
                return
            if not await self._elegir_opcion_por_texto(estado_txt):
                # Las opciones no siempre tienen role="option"; último recurso:
                # escribir en el campo del desplegable y elejir la sugerencia.
                self._log("  (estado: probaré tecleándolo en el desplegable)")
                await self.pagina.locator(
                    'walla-dropdown[aria-label="Estado*"] input'
                ).first.fill(estado_txt)
                await esperar_aleatorio(0.8, 1.5)
                if not await self._elegir_opcion_por_texto(estado_txt):
                    self._log(f"  ⚠ no pude fijar el estado «{estado_txt}»")
        except Exception as exc:  # noqa: BLE001
            self._log(f"  (no pude fijar el estado: {exc})")

    # JS para encontrar el campo Marca sin importar cómo esté maquetado:
    # sube desde cada <input> hasta un contenedor pequeño cuyo texto mencione
    # "Marca" (el label del asistente es «Marca*» en las categorías técnicas).
    _JS_BUSCAR_MARCA = """
    () => {
      const hallados = [];
      for (const inp of document.querySelectorAll('input')) {
        if (['title', 'description', 'price_amount', 'summary', 'condition',
             'category_leaf_id', 'location', 'dropAreaPreviewInput'].includes(inp.id)) {
          continue;
        }
        if (/^Delivery/i.test(inp.getAttribute('aria-label') || '')) continue;
        let el = inp, saltos = 0;
        while (el && el !== document.body && saltos < 8) {
          el = el.parentElement; saltos++;
          const texto = ((el && el.innerText) || '').trim();
          if (texto.length > 500) break;
          if (/marca\\s*\\*/i.test(texto)) {
            hallados.push({
              id: inp.id,
              valor: inp.value || '',
              requerido: /marca\\s*\\*/i.test(texto),
            });
            break;
          }
        }
      }
      return hallados;
    }
    """

    @classmethod
    def _adivinar_marca(cls, titulo: str) -> str:
        """Marca probable a partir del título (TP-LINK→TP-Link, GALAXY→Samsung…)."""
        if not titulo:
            return ""
        for clave, marca in MARCAS_CONOCIDAS.items():
            if re.search(rf"\b{re.escape(clave)}\b", titulo, flags=re.IGNORECASE):
                return marca
        return ""

    async def _buscar_campo_marca(self) -> dict[str, Any]:
        """
        Localiza el campo Marca del paso listing (maquetación nueva, p. ej.
        «Marca*» en Componentes y piezas de ordenador).

        Returns:
            {"id", "valor", "requerido"} o {} si no aparece por ningún sitio.
        """
        assert self.pagina
        try:
            candidatos = await self.pagina.evaluate(self._JS_BUSCAR_MARCA)
        except Exception:  # noqa: BLE001
            return {}
        for c in candidatos or []:
            if c.get("id"):
                return c
        # Maquetación antigua: [data-testid=brand]
        try:
            loc = self.pagina.locator('[data-testid=brand] input').first
            if await loc.count():
                return {
                    "id": "",
                    "valor": await loc.input_value() or "",
                    "requerido": False,
                    "testid": True,
                }
        except Exception:  # noqa: BLE001
            pass
        return {}

    async def _elegir_marca(self, campo: dict[str, Any], marca: str) -> bool:
        """
        Deja `marca` en el campo Marca.

        El campo es un buscador (inputmode="search") con el label «Marca*»
        montado ENCIMA del input (un clic normal lo bloquea el label). No se
        clica: se ESCRIBE con `fill()` y se elige de la lista de sugerencias.
        La lista tarda unos segundos en aparecer (se relee). Si la marca NO
        existe en el catálogo de Wallapop (p. ej. «Samsung» en "Componentes y
        piezas de ordenador"), el desplegable OFRECE crearla: opción
        «Crear "<marca>"» … se clica y la marca queda fijada igualmente.
        """
        assert self.pagina
        selector = (
            f'[id="{campo["id"]}"]'
            if campo.get("id") and campo.get("testid") is not True
            else '[data-testid=brand] input'
        )
        entrada = self.pagina.locator(selector).first

        async def _elegir_directa() -> bool:
            """Elige la marca si YA está en el catálogo (poll varias veces)."""
            for _ in range(8):
                if await self._elegir_opcion_por_texto(marca):
                    return True
                await asyncio.sleep(0.6)
            return False

        async def _elegir_crear() -> bool:
            """Clica la opción «Crear "<marca>"» (la marca no está en el
            catálogo). Poll: el desplegable tarda en aparecer."""
            objetivo = f'Crear "{marca}"'
            for _ in range(10):
                crear = self.pagina.get_by_text(objetivo, exact=True)
                if await crear.count() == 0:
                    crear = self.pagina.get_by_text(objetivo, exact=False)
                if await crear.count() > 0:
                    self._log(f"  creando la marca «{marca}»…")
                    try:
                        await crear.last.click()
                        await esperar_aleatorio(1.0, 1.8)
                        return True
                    except Exception:  # noqa: BLE001
                        self._log("  (no se pudo clicar «Crear»…)")
                        return False
                await asyncio.sleep(0.6)
            return False

        try:
            await entrada.fill(marca)
            await esperar_aleatorio(0.8, 1.5)
            if await _elegir_directa():
                return True
            # Sin la marca en el catálogo: crearla por texto libre.
            if await _elegir_crear():
                return True
            # Último intento: rellenar de nuevo (la lista se cerró al ir y venir).
            await entrada.fill(marca)
            await esperar_aleatorio(2.5, 3.5)
            if await _elegir_directa():
                return True
        except Exception as exc:  # noqa: BLE001
            self._log(f"  (no pude elegir la marca: {exc})")
        try:
            actual = (await entrada.input_value() or "").strip()
        except Exception:  # noqa: BLE001
            actual = ""
        if actual:
            self._log(f"  marca «{actual}» fijada tras reintentos")
            return True
        return False

    async def _fijar_marca(self, ta: dict[str, Any], titulo: str = "") -> None:
        """
        Ajusta la marca SI hace falta.

        Casos (oct-2026):
          * `brand.value` presente y campo ya correcto → no se toca.
          * `brand.value` presente pero campo vacío/distinto → se elige.
          * `brand.value` ausente (p. ej. TP-LINK TL-WN822N, Puerto OTG):
            el asistente suele autocompletarla; si el campo queda VACÍO y es
            obligatorio («Marca*»), se adivina por el título y, si no da
            pistas, se pone «Otro» (Wallapop no publica sin marca ahí).
        """
        assert self.pagina
        marca = (ta.get("brand") or {}).get("value") or ""
        campo = await self._buscar_campo_marca()
        if not campo:
            if marca:
                self._log("  ⚠ la marca no aparece en el asistente; continúo igual")
            return
        actual = (campo.get("valor") or "").strip()
        if marca and actual.lower() == marca.strip().lower():
            self._log(f"  marca ya correcta: «{actual}»")
            return
        if not marca:
            # Sin marca en la API: si el campo ya tiene algo (autocompletado
            # del asistente) no se toca; si está vacío y es «Marca*»
            # obligatoria, se inventa una razonable para poder publicar.
            if actual:
                self._log(f"  marca autocompletada por el asistente: «{actual}»")
                return
            if not campo.get("requerido"):
                return  # opcional y vacía: se deja como esté
            adivinada = self._adivinar_marca(titulo)
            marca = adivinada or MARCA_GENERICA
            self._log(
                f"  marca obligatoria vacía y Wallapop no la guarda; "
                f"pongo «{marca}»"
                + (f" (adivinada del título)" if adivinada else " (genérica)")
            )
        self._log(f"  fijando marca «{marca}»…")
        await self._elegir_marca(campo, marca)

    async def _leer_estado(self) -> str:
        """Devuelve el valor actual del desplegable «Estado*»."""
        assert self.pagina
        try:
            return await self.pagina.evaluate(
                """
                () => {
                  const w = document.querySelector('walla-dropdown[aria-label="Estado*"]');
                  const i = w ? w.querySelector('input') : null;
                  return i ? i.value : '';
                }
                """
            )
        except Exception:  # noqa: BLE001
            return ""

    async def _abrir_desplegable(self, campo: Any) -> bool:
        """
        Abre un desplegable del listing (walla-dropdown) y espera a que tenga
        opciones VISIBLES.

        El clic sobre el campo BASCULA el menú (abierto↔cerrado): si ya estaba
        abierto, clicarlo de nuevo lo CIERRA y las opciones desaparecen. Por eso
        primero se mira si ya hay opciones reales visibles y solo se clica
        cuando no. Los "Drop Area Button 0..9" son FANTASMAS (quedan como
        [role=option] visibles sin que haya menú abierto) y no cuentan.
        """
        assert self.pagina

        async def hay_opciones_reales() -> bool:
            try:
                return bool(await self.pagina.evaluate(
                    """
                    () => [...document.querySelectorAll('[role=option]')]
                        .filter(e => e.offsetParent !== null)
                        .map(e => (e.getAttribute('aria-label') || e.innerText || '').trim())
                        .filter(t => t && !t.toLowerCase().startsWith('drop area'))
                        .length > 0
                    """
                ))
            except Exception:  # noqa: BLE001
                return False

        for _ in range(3):
            if await hay_opciones_reales():
                return True
            try:
                await campo.locator(".walla-dropdown__inner-input").first.click()
            except Exception:  # noqa: BLE001
                pass
            await esperar_aleatorio(1.0, 1.8)
        return await hay_opciones_reales()

    async def _leer_color(self) -> list[str]:
        """Colores seleccionados en «Color*» ([] si no existe el desplegable)."""
        assert self.pagina
        try:
            bruto = await self.pagina.evaluate(
                """
                () => {
                  const w = document.querySelector('walla-dropdown[aria-label="Color*"]');
                  const i = w ? w.querySelector('input') : null;
                  return i ? i.value : '';
                }
                """
            )
        except Exception:  # noqa: BLE001
            return []
        return [p.strip() for p in (bruto or "").split(",") if p.strip()]

    async def _fijar_color(self, ta: dict[str, Any]) -> None:
        """
        Fija el/los colores del desplegable multiselección «Color*» del listing.

        - Si la categoría no tiene Color*, no hace NADA (no existe el campo).
        - La API da `type_attributes.color.value` como lista csv en inglés
          ("black,silver") -> se traduce con COLORES_ES («Negro», «Plateado»…).
        - Es multiselección con clico TOGGLE (comprobado: abrir el desplegable,
          clic en una opción seleccionada la DESMARCA) y NO se cierra al clicar.
          Por eso se tocan solo las opciones que quedan por marcar/desmarcar,
          comparando el estado real (aria-selected) con lo pedido. Si ya está
          correcto (p. ej. borrador prerellenado), no se toca nada.
        - Sin color en la API y campo vacío -> «Otro»: el Color* es obligatorio
          en las categorías que lo muestran y sin él no se publica.
        """
        import difflib

        assert self.pagina

        dd = self.pagina.locator('walla-dropdown[aria-label="Color*"]').first
        if not await dd.count():
            return  # esta categoría no pide color

        color = ta.get("color") or {}
        crudos = [v.strip() for v in (color.get("value") or "").split(",") if v.strip()]
        deseados: list[str] = []
        for crudo in crudos:
            es = COLORES_ES.get(crudo)
            if not es:  # valor raro de la API: el más parecido del desplegable
                es = max(
                    COLORES_ES.values(),
                    key=lambda o: difflib.SequenceMatcher(
                        None, crudo.lower(), o.lower()
                    ).ratio(),
                )
                if difflib.SequenceMatcher(None, crudo.lower(), es.lower()).ratio() < 0.6:
                    es = "Otro"
            if es not in deseados:
                deseados.append(es)
        if not deseados:
            # Sin color en la API: solo hace falta algo si el campo está vacío.
            if await self._leer_color():
                return
            deseados = ["Otro"]
            self._log(
                "  Wallapop no guarda color en este anuncio; pongo «Otro» "
                "(el Color* es obligatorio para publicar)"
            )

        ya = await self._leer_color()
        if set(ya) == set(deseados):
            return  # ya está como debe (p. ej. borrador prerellenado)

        # El desplegable admite COMO MÁXIMO 2 colores (comprobado: con dos
        # seleccionadas, las demás aparecen aria-disabled y no se pueden clicar).
        if len(deseados) > 2:
            self._log(
                f"  ⚠ máximo 2 colores; pongo solo {', '.join(deseados[:2])}"
            )
            deseados = deseados[:2]

        self._log(f"  fijando color: {', '.join(deseados)} (ahora: "
                  f"{', '.join(ya) or 'vacío'})")
        try:
            if not await self._abrir_desplegable(dd):
                self._log("  ⚠ no pude abrir el desplegable de Color")
                return

            # Estado REAL de cada opción (aria-selected), para togglear solo
            # lo que sobra/falta. Se va releyendo el valor en cada pasada y
            # se prioritiza DESMARCAR los sobrantes ANTES de marcar (mientras
            # queden 2 marcadas, las demás están aria-disabled).
            final = ya
            for _pasada in range(2):
                presentes = await self._leer_color()
                orden = ([o for o in presentes if o not in deseados]
                         + list(deseados))
                cambios = 0
                for es in dict.fromkeys(orden):
                    opc = self.pagina.get_by_role("option", name=es, exact=True)
                    if await opc.count() == 0:
                        self._log(f"  ⚠ no encuentro la opción de color «{es}»")
                        continue
                    seleccionada = (
                        await opc.first.get_attribute("aria-selected") or ""
                    ) == "true"
                    debe = es in deseados
                    if seleccionada == debe:
                        continue
                    cambios += 1
                    await opc.last.click()
                    await esperar_aleatorio(0.6, 1.2)
                    self._log(
                        f"  color {es}: {'marcado' if debe else 'desmarcado'}"
                    )
                final = await self._leer_color()
                if set(final) == set(deseados) or not cambios:
                    break

            await self.pagina.keyboard.press("Escape")
            await esperar_aleatorio(0.5, 1.0)
            if set(final) != set(deseados):
                self._log(
                    f"  ⚠ el color quedó en «{', '.join(final) or 'vacío'}» "
                    f"(quería «{', '.join(deseados)}»)"
                )
        except Exception as exc:  # noqa: BLE001
            self._log(f"  (no pudo fijarse el color: {exc})")

    # Desplegables obligatorios que ya tienen su propio método dedicado.
    _DESPLEGABLES_PROPIOS = ("estado*", "color*", "marca*")

    @staticmethod
    def _elegir_por_texto_libre(opciones: list[str], texto: str) -> str:
        """
        Opción que más probablemente corresponde al anuncio, deducida del
        título/descripción: «128g» → «128 GB», «negro» → «Negro». Si no hay
        pista, «Otro»/«Otros» si existe; si tampoco, "" (nada que elegir).
        """
        bajo = texto.lower()
        for o in opciones:
            m = re.match(r"^(\d+(?:[.,]\d+)?)\s*([a-zA-Z]*)$", o.strip())
            if m:  # «128 GB» → 128 seguido de la inicial de la unidad
                num, unidad = m.group(1), m.group(2)[:1].lower()
                if re.search(rf"(?<![\d.,]){re.escape(num)}\s*{unidad}", bajo):
                    return o
            elif o.strip().lower() in bajo:
                return o
        for o in opciones:
            if o.strip().lower() in ("otro", "otros"):
                return o
        return ""

    async def _fijar_obligatorios_extra(self, texto: str) -> list[str]:
        """
        Rellena CUALQUIER desplegable obligatorio («Algo*») vacío del listing
        que no sea Estado/Color/Marca (p. ej. «Capacidad de almacenamiento*» en
        Smartphones, «Material*»). Si queda alguno vacío Wallapop no deja
        publicar: el botón «Publicar» no envía nada y el anuncio nunca se sube.

        Returns:
            Etiquetas de los desplegables que siguen vacíos.
        """
        assert self.pagina
        etiquetas = await self.pagina.evaluate(
            """
            () => [...document.querySelectorAll('walla-dropdown')]
              .map(w => [w.getAttribute('aria-label') || '',
                         (w.querySelector('input') || {}).value || ''])
              .filter(([l, v]) => l.endsWith('*') && !v.trim())
              .map(([l]) => l)
            """
        )
        vacios: list[str] = []
        for etiqueta in etiquetas:
            if etiqueta.lower() in self._DESPLEGABLES_PROPIOS:
                continue
            dd = self.pagina.locator(f'walla-dropdown[aria-label="{etiqueta}"]').first
            try:
                if await self._abrir_desplegable(dd):
                    opciones = [
                        o for o in await self._esperar_opciones()
                        if not o.lower().startswith("drop area")
                    ]
                    elegida = self._elegir_por_texto_libre(opciones, texto)
                    if elegida:
                        self._log(f"  «{etiqueta}» obligatorio y vacío; elijo «{elegida}»")
                        await self._elegir_opcion_por_texto(elegida)
                    else:
                        self._log(f"  ⚠ «{etiqueta}» obligatorio y sin pista; opciones: {opciones}")
                await self.pagina.keyboard.press("Escape")
                await esperar_aleatorio(0.5, 1.0)
            except Exception as exc:  # noqa: BLE001
                self._log(f"  (no pude rellenar «{etiqueta}»: {exc})")
            valor = await self.pagina.evaluate(
                "(l) => { const w = document.querySelector(`walla-dropdown[aria-label=\"${l}\"]`);"
                " const i = w && w.querySelector('input'); return i ? i.value : ''; }",
                etiqueta,
            )
            if not (valor or "").strip():
                vacios.append(etiqueta)
        return vacios

    async def _casilla_envio(self) -> Any:
        """Casilla «Activar envío» del listing (None si no aparece)."""
        assert self.pagina
        ident = await self.pagina.evaluate(
            """
            () => {
              for (const c of document.querySelectorAll('input[type=checkbox]')) {
                let e = c, texto = '';
                for (let i = 0; i < 6 && e && !texto; i++) {
                  e = e.parentElement;
                  texto = ((e && e.innerText) || '').trim();
                }
                if (/^Activar env[ií]o/i.test(texto)) return c.id;
              }
              return '';
            }
            """
        )
        return self.pagina.locator(f'[id="{ident}"]') if ident else None

    async def _fijar_envio(self, item: dict[str, Any]) -> None:
        """
        Desactiva «Activar envío» si el anuncio original no lo tenía. El
        asistente lo trae encendido, y en los artículos voluminosos exige además
        las medidas (que la API no guarda): sin ellas «Publicar» no envía nada.
        """
        if (item.get("shipping") or {}).get("user_allows_shipping") is not False:
            return
        casilla = await self._casilla_envio()
        if casilla is None or not await casilla.is_checked():
            return
        self._log("  el anuncio no tenía envío: lo desactivo")
        # Clicar la casilla no hace nada: el interruptor escucha en su envoltorio.
        for objetivo in (casilla.locator("xpath=.."), casilla):
            try:
                await objetivo.click(timeout=5_000)
            except Exception:  # noqa: BLE001
                continue
            await esperar_aleatorio(0.8, 1.4)
            if not await casilla.is_checked():
                return
        self._log("  ⚠ no pude desactivar el envío")

    async def _fijar_tamano_envio(self, ta: dict[str, Any]) -> bool:
        """
        Marca «Tamaño del producto» (Estándar / Voluminoso) cuando el asistente lo
        pide (p. ej. Electrodomésticos, Jardín). Queda SIN marcar y en rojo, y
        mientras no se elija «Publicar» no envía nada. Se decide con `is_bulky`
        de la API (radio #bulky = voluminoso, #delivery = estándar).

        Returns:
            True si no hace falta o ya queda marcado; False si no se pudo marcar.
        """
        assert self.pagina
        estandar = self.pagina.locator("input#delivery[type=radio]").first
        voluminoso = self.pagina.locator("input#bulky[type=radio]").first
        if not await estandar.count() or not await voluminoso.count():
            return True  # esta categoría no pide tamaño
        casilla = await self._casilla_envio()
        if casilla is not None and not await casilla.is_checked():
            return True  # sin envío no hay tamaño que elegir

        async def _marcado() -> bool:
            return bool(await self.pagina.evaluate(
                "() => [...document.querySelectorAll('input#delivery, input#bulky')]"
                ".some(e => e.checked)"
            ))

        if await _marcado():
            return True
        voluminoso_api = str((ta.get("is_bulky") or {}).get("value", "")).lower() == "true"
        elegido = voluminoso if voluminoso_api else estandar
        self._log(f"  tamaño de envío: «{'Voluminoso' if voluminoso_api else 'Estándar'}»")
        for forzar in (False, True):
            try:
                await elegido.click(timeout=5_000, force=forzar)
            except Exception:  # noqa: BLE001
                continue
            await esperar_aleatorio(0.8, 1.4)
            if await _marcado():
                return True
        return False

    async def _esperar_campos_completos(
        self, titulo: str, descripcion: str, precio: str, intentos: int = 3,
        ta: Optional[dict[str, Any]] = None,
    ) -> None:
        """
        Verifica (y reintenta) que los campos obligatorios estén completos.

        Se repite unas pocas veces y SOLO se rellena lo que de verdad falte, así
        no se reescribe todo innecesariamente (que era lo que hacía perder tiempo).

        Oct-2026: si el Estado o la Marca* siguen vacíos se CORRIGEN dentro del
        bucle (antes solo se avisaba y la publicación fallaba en bucle).
        """
        for _ in range(intentos):
            pendientes = []
            if (await self._leer_campo("#title") or "").strip() != titulo.strip():
                await self._escribir_y_verificar("#title", titulo)
                pendientes.append("titulo")
            if descripcion and (await self._leer_campo("#description") or "") != descripcion:
                await self._escribir_y_verificar("#description", descripcion)
                pendientes.append("descripcion")
            if not (await self._leer_campo("#price_amount") or "").strip():
                campo = self.pagina.locator("#price_amount").first
                if await campo.count() > 0:
                    await campo.fill(precio)
                pendientes.append("precio")
            if not (await self._leer_estado() or "").strip():
                await self._fijar_estado({"condition": {"value": "used"}})
                if not (await self._leer_estado() or "").strip():
                    pendientes.append("estado")
            campo_marca = await self._buscar_campo_marca()
            if campo_marca and campo_marca.get("requerido") and not (
                campo_marca.get("valor") or ""
            ).strip():
                await self._fijar_marca(ta or {}, titulo=titulo)
                campo_marca = await self._buscar_campo_marca()
                if not (campo_marca.get("valor") or "").strip():
                    pendientes.append("marca")
            # Color*: si la categoría lo pide y sigue vacío se corrige aquí
            # (con "Otro" cuando la API no guarda color).
            try:
                campo_color = await self.pagina.evaluate(
                    "() => !!document.querySelector('walla-dropdown[aria-label=\"Color*\"]')"
                )
            except Exception:  # noqa: BLE001
                campo_color = False
            if campo_color and not await self._leer_color():
                await self._fijar_color(ta or {})
                if not await self._leer_color():
                    pendientes.append("color")
            # Cualquier otro «Algo*» obligatorio vacío (capacidad, material…).
            pendientes += await self._fijar_obligatorios_extra(f"{titulo}\n{descripcion}")
            if not await self._fijar_tamano_envio(ta or {}):
                pendientes.append("tamaño de envío")
            if not pendientes:
                return
        self._log(f"  ⚠ campos que siguen pendientes: {pendientes}")

    async def _leer_campo(self, selector: str) -> str:
        """Devuelve el valor actual de un campo (#title, #description, …)."""
        assert self.pagina
        try:
            return await self.pagina.evaluate(
                "(sel) => { const e = document.querySelector(sel); return e ? e.value : ''; }",
                selector,
            )
        except Exception:  # noqa: BLE001
            return ""

    async def _escribir_y_verificar(self, selector: str, valor: str, intentos: int = 3) -> None:
        """
        Escribe `valor` en el campo `selector` y comprueba que ha quedado.

        Si el asistente lo sobrescribe/reformatea, se reintenta la escritura.
        """
        assert self.pagina
        campo = self.pagina.locator(selector).first
        for _ in range(intentos):
            await escribir_progresivo(self.pagina, campo, valor)
            await esperar_aleatorio(0.6, 1.2)
            actual = (await self._leer_campo(selector) or "").strip()
            if actual == valor.strip():
                return
        # Último recurso: fijarlo directamente y disparar eventos.
        try:
            await self.pagina.evaluate(
                """
                ([sel, v]) => {
                  const e = document.querySelector(sel);
                  if (!e) return;
                  const proto = e.tagName === 'TEXTAREA'
                    ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
                  const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
                  setter.call(e, v);
                  e.dispatchEvent(new Event('input', { bubbles: true }));
                  e.dispatchEvent(new Event('change', { bubbles: true }));
                  e.dispatchEvent(new Event('blur', { bubbles: true }));
                }
                """,
                [selector, valor],
            )
        except Exception:  # noqa: BLE001
            pass

    async def _ultimo_anuncio_por_titulo(
        self, titulo: str, excluir: Optional[set] = None
    ) -> Optional[str]:
        """
        Devuelve el id del anuncio más reciente cuyo título coincide.

        IMPORTANTE: se saltan los ids de `excluir` (todo lo que ya existía
        antes de publicar). Sin esa exclusión, si la copia nueva no se detecta,
        este método devolvía el ORIGINAL (mismo título) y el flujo acababa
        borrándolo = anuncio perdido.
        """
        excluir = excluir or set()
        anuncios = await self.obtener_mis_anuncios()
        for anuncio in anuncios:
            wid = (anuncio.get("wallapop_id") or "").strip()
            if wid and wid not in excluir and (anuncio.get("titulo") or "").strip() == titulo.strip():
                return wid
        return None

    # -- Renovación ---------------------------------------------------------

    async def renovar_anuncio(self, producto: dict[str, Any]) -> bool:
        """
        Renueva UN anuncio = volver a SUBIR idéntico (sin editarlo) y BORRAR el
        original.

        Flujo (oct-2026):
          1. Lee el anuncio COMPLETO por API (GET /items/{id}).
          2. Re-descarga sus fotos de la CDN, EN ORDEN.
          3. Lo republica desde el asistente web con los MISMOS datos y las
             MISMAS fotos en el mismo orden (SIN borrar todavía el original).
          4. VERIFICA que la resubida salió bien (fotos en orden) y, si el orden
             no coincide, lo CORRIGE sin publicar de nuevo: reproduce lo que hace
             el editor al guardar, un PUT /items/{id} con la lista `pictures` en
             el orden correcto (`reordenar_fotos_api`).
          5. SOLO CUANDO la copia nueva está confirmada, BORRA el original.

        Publicar ANTES de borrar es a propósito: si la resubida falla (p.ej. el
        asistente se atasca), el anuncio original sigue publicado y no se pierde
        nada. Podría aparecer momentáneamente un duplicado, pero es recuperable.

        El título y todos los datos quedan EXACTAMENTE igual (el id/URL cambia,
        lo cual es normal al resubir).

        Returns:
            True si la renovación (resubir + borrar el original) se completó.
        """
        assert self.pagina
        titulo = (producto.get("titulo") or "").strip() or "(sin título)"
        wallapop_id = (producto.get("wallapop_id") or "").strip()
        if not wallapop_id:
            raise RuntimeError(f'No tengo el id de Wallapop de "{titulo}".')

        self._log(f"Renovando (resubir + borrar): {titulo}")

        # 1) Datos completos + fotos en orden. (Con CRONÓMETRO por fase, nov-2026:
        #    así se ve en el registro dónde se va cada segundo del anuncio.)
        t_arranque = time.perf_counter()
        t_prep = time.perf_counter()
        item = await self.obtener_anuncio_completo(wallapop_id)

        # RESERVADO = hay un comprador esperando: ni se resube ni se borra.
        if self._esta_reservado(item):
            raise RuntimeError(
                f'"{titulo}" está RESERVADO en Wallapop: no se renueva ni se borra.'
            )

        # Si el usuario cambió el PRECIO en el panel, ese manda: se sobrescribe el
        # precio del anuncio de Wallapop para que la resubida use el nuevo.
        precio_panel = producto.get("precio")
        if precio_panel is not None:
            try:
                precio_actual = ((item.get("price") or {}).get("cash") or {}).get("amount")
                if precio_actual is None or float(precio_actual) != float(precio_panel):
                    self._log(
                        f"  precio en el panel: {float(precio_panel):g} € "
                        f"(el anuncio tenía {precio_actual}); se usará el del panel"
                    )
                    item.setdefault("price", {}).setdefault("cash", {})["amount"] = float(precio_panel)
            except (TypeError, ValueError):
                pass

        urls = self._urls_fotos(item)
        segundos_prep = time.perf_counter() - t_prep
        self._log(f"  {len(urls)} foto(s) a reproducir (prep {segundos_prep:.0f} s)")
        fotos_locales = self._descargar_fotos(urls)

        # 2) Resubir idéntico por el asistente (SIN borrar aún el original) y
        #    VERIFICAR el orden de las fotos. Si el orden no coincide (la 1ª/2ª se
        #    intercambian a veces), se CORRIGE por API; solo como último recurso se
        #    reintenta. El original NO se borra hasta confirmar la copia nueva.
        #    Al terminar se escribe el desglose prep/publicar/verificar.
        segundos_pub = 0.0

        def _log_tiempos(segundos_ver: float) -> None:
            total = time.perf_counter() - t_arranque
            self._log(
                f"  ⏱ prep {segundos_prep:.0f} s · publicar {segundos_pub:.0f} s · "
                f"verificar {segundos_ver:.0f} s · total {total:.0f} s"
            )

        ultimo_id: Optional[str] = None
        for intento in range(1, INTENTOS_ORDEN_FOTOS + 1):
            if intento > 1:
                self._log(
                    f"  orden de fotos incorrecto; reintentando "
                    f"({intento}/{INTENTOS_ORDEN_FOTOS})…"
                )
                await esperar_aleatorio(5.0, 10.0)

            t_pub = time.perf_counter()
            nuevo_id = await self.publicar_por_asistente(item, fotos_locales)
            segundos_pub = time.perf_counter() - t_pub
            if not nuevo_id:
                self._log(f"  ⚠ no pude confirmar la resubida (intento {intento})")
                continue
            if nuevo_id == wallapop_id:
                # GARANTÍA DE NO PÉRDIDA: un id igual al original NO es una
                # copia nueva (aunque confirmara nada). Borrar aquí destruiría
                # el anuncio. Se registra y se reintenta.
                self._log(
                    f"  ✘ el id detectado ({nuevo_id}) es el del anuncio ORIGINAL: "
                    f"no es una copia. Se ignora y se reintenta."
                )
                continue
            ultimo_id = nuevo_id

            # Sin fotos no hay orden que verificar.
            if len(urls) < 2:
                await self._borrar_original_tras_resubir(wallapop_id, nuevo_id, titulo)
                _log_tiempos(0.0)
                return await self._anotar_copia(producto, nuevo_id)

            t_ver = time.perf_counter()
            await esperar_aleatorio(2.0, 4.0)
            coincide, posiciones = await self._orden_fotos_coincide(item, nuevo_id)
            if coincide:
                await self._borrar_original_tras_resubir(wallapop_id, nuevo_id, titulo)
                _log_tiempos(time.perf_counter() - t_ver)
                return await self._anotar_copia(producto, nuevo_id)

            self._log(f"  ✘ orden de fotos distinto: {posiciones} (esperado {list(range(len(urls)))})")
            # Corregir el orden SIN borrar: reproducimos lo que hace el editor de
            # Wallapop al guardar (PUT con la lista `pictures` en el orden correcto).
            self._log("  corrigiendo el orden de las fotos por la API…")
            reordenado = False
            try:
                reordenado = await self.reordenar_fotos_api(nuevo_id, item)
            except Exception as exc:  # noqa: BLE001
                self._log(f"  ⚠ no pude reordenar por API: {exc}")
            # Fuera del `try`: si el borrado se aborta (original reservado) no
            # debe tomarse por un fallo de reordenación y volver a publicar.
            if reordenado:
                await self._borrar_original_tras_resubir(wallapop_id, nuevo_id, titulo)
                _log_tiempos(time.perf_counter() - t_ver)
                return await self._anotar_copia(producto, nuevo_id)
            # Borrar SIEMPRE la copia descartada: si no, cada reintento dejaba
            # un duplicado publicado.
            self._log("  borrando el anuncio recién creado para reintentar…")
            try:
                await self.borrar_anuncio_api(nuevo_id)
            except Exception as exc:  # noqa: BLE001
                self._log(f"  ⚠ no pude borrar {nuevo_id}: {exc}")
            await esperar_aleatorio(2.0, 4.0)

        if ultimo_id:
            raise RuntimeError(
                f'"{titulo}": no conseguí el orden correcto de las fotos tras '
                f"{INTENTOS_ORDEN_FOTOS} intentos (último id {ultimo_id}). El original "
                f"sigue publicado."
            )
        raise RuntimeError(
            f'No pude confirmar la resubida de "{titulo}". El original sigue publicado.'
        )

    async def _anotar_copia(self, producto: dict[str, Any], nuevo_id: str) -> bool:
        """
        Deja en `producto["copia"]` los datos del anuncio nuevo para que el panel
        los guarde. Sin esto se quedaba con el id del original ya borrado y la
        siguiente renovación fallaba. Devuelve True (renovación completada).
        """
        producto["copia"] = copia = {"wallapop_id": nuevo_id}
        try:
            item = await self.obtener_anuncio_completo(nuevo_id)
            if item.get("slug"):
                copia["url_anuncio"] = f"https://es.wallapop.com/item/{item['slug']}"
            if self._urls_fotos(item):
                copia["imagenes"] = self._urls_fotos(item)
        except Exception as exc:  # noqa: BLE001 - con el id nuevo ya es suficiente
            self._log(f"  (no pude leer el enlace y las fotos de la copia: {exc})")
        return True

    @staticmethod
    def _esta_reservado(item: dict[str, Any]) -> bool:
        """La API solo incluye `reserved: {"flag": true}` si está reservado."""
        return bool((item.get("reserved") or {}).get("flag"))

    async def _borrar_original_tras_resubir(
        self, wallapop_id: str, nuevo_id: str, titulo: str
    ) -> None:
        """
        Borra el anuncio ORIGINAL una vez confirmada la copia nueva.

        Si el borrado falla, NO se lanza error: la copia nueva ya es válida y el
        original quedará como duplicado (recuperable) en vez de perderse.

        GARANTÍA DE NO PÉRDIDA: solo borra si `nuevo_id` es una copia NUEVA y
        DISTINTA del original. Si no lo es, se levanta un error y NADA se borra
        (así el anuncio original queda siempre a salvo).

        Se vuelve a mirar si el original está RESERVADO (pudieron reservarlo
        mientras se subía la copia): en ese caso se conserva y se borra la copia.
        """
        if not nuevo_id or nuevo_id == wallapop_id:
            raise RuntimeError(
                f'"{titulo}": no hay copia nueva CONFIRMADA y DISTINTA de '
                f"{wallapop_id}; NO se borra nada para no perder el anuncio."
            )
        if self._esta_reservado(await self.obtener_anuncio_completo(wallapop_id)):
            self._log("  han reservado el original: borro la copia recién subida…")
            try:
                await self.borrar_anuncio_api(nuevo_id)
            except Exception as exc:  # noqa: BLE001
                self._log(f"  ⚠ no pude borrar la copia {nuevo_id}: {exc}")
            raise RuntimeError(
                f'"{titulo}" se ha RESERVADO durante la subida: el original se conserva.'
            )
        self._log("  borrando el anuncio original…")
        try:
            await self.borrar_anuncio_api(wallapop_id)
        except Exception as exc:  # noqa: BLE001
            self._log(
                f"  ⚠ no pude borrar el original {wallapop_id}: {exc}. "
                f"La copia nueva {nuevo_id} es válida; puede quedar un duplicado."
            )
            return
        self._log(f"{titulo}: renovado ✔ (nuevo id {nuevo_id})")

    async def corregir_orden_fotos(
        self, wallapop_id: str, item_referencia: dict[str, Any]
    ) -> bool:
        """
        Corrige el orden de las fotos de un anuncio para que coincida con el de
        `item_referencia`, SIN borrarlo ni resubirlo (PUT por API).

        Es un envoltorio de `reordenar_fotos_api` para uso desde el panel.

        Returns:
            True si el anuncio quedó con el orden correcto.
        """
        return await self.reordenar_fotos_api(wallapop_id, item_referencia)

    async def renovar_lote(
        self,
        productos: list[dict[str, Any]],
        al_terminar_producto: Optional[Callable[[int, dict[str, Any], Optional[str]], Any]] = None,
        al_empezar_producto: Optional[Callable[[int, dict[str, Any]], Any]] = None,
        espera_entre_anuncios: tuple[int, int] = ESPERA_ENTRE_ANUNCIOS,
        debe_parar: Optional[Callable[[], bool]] = None,
    ) -> list[dict[str, Any]]:
        """
        Renueva una lista de anuncios con pausas largas entre ellos.

        Args:
            productos:                anuncios a renovar.
            al_terminar_producto:     callback(idx, producto, error) tras cada anuncio.
            al_empezar_producto:      callback(idx, producto) al empezar cada anuncio.
            espera_entre_anuncios:    rango en segundos de la pausa entre anuncios
                                      (por defecto 60-150 s = 1-2,5 min; se
                                      puede cambiar por el panel).
            debe_parar:               función opcional que devuelve True cuando se
                                      pidió CANCELAR el lote. Solo se consulta en
                                      puntos seguros: antes de empezar cada
                                      anuncio (el que esté en marcha termina con
                                      sus garantías anti-pérdida) y troceando la
                                      espera larga entre anuncios.

        Returns:
            Lista de resultados {producto, ok, error}.
        """
        resultados: list[dict[str, Any]] = []
        total = len(productos)

        for indice, producto in enumerate(productos, start=1):
            if debe_parar and debe_parar():
                self._log(
                    f"Lote cancelado por el usuario: no se empieza el anuncio "
                    f"{indice} de {total} («{producto.get('titulo')}»)."
                )
                break

            error: Optional[str] = None
            if al_empezar_producto:
                r = al_empezar_producto(indice, producto)
                if asyncio.iscoroutine(r):
                    await r
            try:
                if not await self.comprobar_sesion():
                    if not await self.esperar_inicio_sesion():
                        error = "Sesión no iniciada"
                else:
                    await self.renovar_anuncio(producto)
            except Exception as exc:  # noqa: BLE001 - un fallo no debe parar el lote
                error = str(exc)
                self._log(f"✘ Error con '{producto.get('titulo')}': {error}")

            resultados.append({"producto": producto, "ok": error is None, "error": error})

            if al_terminar_producto:
                r = al_terminar_producto(indice, producto, error)
                if asyncio.iscoroutine(r):
                    await r

            # Pausa larga y aleatoria entre anuncio y anuncio (3-8 minutos),
            # salvo después del último de la lista. Troceada para que una
            # cancelación no tenga que esperar minutos.
            if indice < total:
                minutos = random.uniform(*[s / 60 for s in espera_entre_anuncios])
                self._log(
                    f"Espera de {minutos:.1f} min antes del siguiente anuncio "
                    f"({indice}/{total} completados)…"
                )
                sigue = await self._espera_cancelable(minutos * 60, debe_parar)
                if not sigue or (debe_parar and debe_parar()):
                    self._log("Espera interrumpida: cancelando el resto del lote.")
                    break

        return resultados

    async def _espera_cancelable(
        self, segundos: float, debe_parar: Optional[Callable[[], bool]] = None
    ) -> bool:
        """
        Espera `segundos` sondeando la cancelación cada ~2 s (la espera larga
        normal era un sleep a lo tonto: una cancelación tardaría minutos en
        notarse). Devuelve False si se pidió cancelar durante la espera.
        """
        restante = segundos
        while restante > 0:
            if debe_parar and debe_parar():
                return False
            tramo = min(2.0, restante)
            await asyncio.sleep(tramo)
            restante -= tramo
        return True


# ---------------------------------------------------------------------------
# Funciones de conveniencia para "modo login" (primera ejecución)
# ---------------------------------------------------------------------------

async def modo_login(
    tiempo_limite: int = 600,
    headless: bool = False,
    al_iniciar_sesion: Optional[Callable[[BotWallapop], Any]] = None,
    perfil_dir: Optional[Path | str] = None,
    proxy: str = "",
) -> bool:
    """
    Abre Wallapop para que el usuario inicie sesión una única vez.
    Las cookies quedan guardadas en el perfil de la cuenta y se reutilizarán después.

    Args:
        al_iniciar_sesion: callback opcional que se ejecuta con la MISMA
            ventana aún abierta justo tras detectar el login (se usa para
            leer la cuenta y los anuncios sin tener que abrir otro navegador).
        perfil_dir / proxy: perfil de Chromium y proxy de la cuenta.
    """
    bot = BotWallapop(headless=headless, perfil_dir=perfil_dir, proxy=proxy)
    try:
        await bot.abrir()
        await bot.pagina.goto(URL_INICIO, wait_until="domcontentloaded")
        if await bot.comprobar_sesion():
            bot._log("La sesión ya estaba iniciada; no hace falta hacer login.")
            if al_iniciar_sesion:
                await al_iniciar_sesion(bot)
            return True

        conectado = await bot.esperar_inicio_sesion(tiempo_limite)
        if conectado and al_iniciar_sesion:
            # Reutilizamos la ventana que el usuario acaba de usar: así no se
            # cierra y se reabre otro Chromium (lo que rompía el login).
            try:
                await al_iniciar_sesion(bot)
            except Exception as exc:  # noqa: BLE001
                bot._log(f"No pude leer la cuenta tras el login: {exc}")
        return conectado
    finally:
        await bot.cerrar()


async def importar_anuncios(
    headless: bool = False, perfil_dir: Optional[Path | str] = None, proxy: str = ""
) -> dict[str, Any]:
    """
    Abre Wallapop con la sesión guardada de una cuenta y devuelve la cuenta
    actual y sus anuncios publicados, para que el panel los muestre y los añada solo.

    Returns:
        {"cuenta": {...} | None, "anuncios": [...]}
    """
    bot = BotWallapop(headless=headless, perfil_dir=perfil_dir, proxy=proxy)
    try:
        await bot.abrir()
        if not await bot.comprobar_sesion():
            return {"cuenta": None, "anuncios": [], "error": "Sesión no iniciada"}
        cuenta = await bot.obtener_cuenta()
        anuncios = await bot.obtener_mis_anuncios()
        return {"cuenta": cuenta, "anuncios": anuncios}
    finally:
        await bot.cerrar()


async def cerrar_sesion_y_limpiar(
    headless: bool = False, perfil_dir: Optional[Path | str] = None, proxy: str = ""
) -> bool:
    """Abre Wallapop y cierra la sesión de una cuenta para poder entrar con otra."""
    bot = BotWallapop(headless=headless, perfil_dir=perfil_dir, proxy=proxy)
    try:
        await bot.abrir()
        return await bot.cerrar_sesion()
    finally:
        await bot.cerrar()
