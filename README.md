# 🔄 Wallapop Renovador

Aplicación web ligera para **renovar anuncios de Wallapop de forma semanal** (o bajo demanda),
con panel de control, base de datos SQLite y automatización del navegador mediante Playwright.

Renovar un anuncio = **volver a subirlo idéntico y borrar el original** (mismos datos, mismas
fotos y en el mismo orden); solo cambia el enlace/ID del anuncio.

> ⚠️ **Uso responsable**: esta herramienta está pensada para **tus propios anuncios** y uso
> personal. Respeta los términos de servicio de Wallapop y no la emplees para actividades
> masivas o automatizadas que afecten a terceros.

---

## Capturas

Datos ficticios, solo de demostración.

![Panel principal](capturas/panel.png)

![Selector de cuentas](capturas/cuentas.png)

<img src="capturas/movil.png" alt="Vista en el móvil" width="320">

## 📁 Estructura del proyecto

```
wallapop-renovador/
├── main.py            # Servidor FastAPI + API REST + tarea programada (APScheduler)
├── database.py        # Capa de persistencia en SQLite (productos y configuración)
├── bot.py             # Módulo de automatización con Playwright (async) y anti-detección
├── templates/
│   └── index.html     # Panel web SPA con Tailwind CSS (CDN)
├── requirements.txt   # Dependencias Python
├── productos.db       # Se crea automáticamente al arrancar
├── perfiles/          # Se crea automáticamente: un perfil de navegador (cookies) por cuenta
└── perfil_wallapop/   # Perfil de la cuenta original (versión de una sola cuenta), si existe
```

---

## 🚀 Instalación paso a paso

### 1. Crear entorno virtual e instalar dependencias

**Windows (PowerShell):**
```powershell
cd ruta\a\WallaRen
py -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
playwright install chromium
```

**Linux / macOS:**
```bash
cd ~/Desktop/wallapop-renovador
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
playwright install chromium
```

### 2. Arrancar el servidor

```bash
uvicorn main:app --reload
```

Abre **http://127.0.0.1:8000** en tu navegador: verás el panel de control.
La documentación interactiva de la API está en **http://127.0.0.1:8000/docs**.

---

## 🔑 Primer uso: iniciar sesión y guardar las cookies

El bot usa un **perfil de navegador persistente** (`perfil_wallapop/`), así que solo
tienes que iniciar sesión **una única vez**:

1. En el panel, abre el menú de la cuenta (arriba a la derecha) → **«Añadir cuenta»** y,
   después, **«Iniciar sesión»**.
2. Se abrirá una ventana **visible** de Chromium en `es.wallapop.com`.
3. Inicia sesión **a mano** (correo/contraseña o Google) dentro de esa ventana.
4. El bot detecta el login, guarda las cookies en `perfil_wallapop/` y cierra la ventana.
5. En cuanto entra, el panel lee tu cuenta y **te muestra tus anuncios** en
   «Mis anuncios en Wallapop». Pulsa **«Importar todos a mi panel»** y ya los tienes.
6. A partir de ese momento, todas las ejecuciones reutilizan la sesión **sin hacer login**.

> 💡 Si borras la carpeta `perfil_wallapop/`, tendrás que repetir este paso.

## 👥 Varias cuentas de Wallapop

El panel admite todas las cuentas que quieras. Cada una tiene **su propio perfil de
Chromium** (`perfiles/<id>/`, con su sesión), **sus anuncios**, un **proxy opcional** y
**su propia programación semanal**.

- **Añadir una cuenta:** menú de la cuenta (arriba a la derecha) → **«Añadir cuenta»**
  → ponle un nombre (y un proxy si quieres) → **«Iniciar sesión»** y entra a mano.
- **Cambiar de cuenta en el panel:** el mismo menú lista todas las cuentas; el resto
  del panel (anuncios, programación, actividad) muestra la cuenta seleccionada.
- **Cada una a su hora:** programa día y hora por cuenta (p. ej. 10:00, 13:00 y 15:00).
  Cada cuenta salta **a su hora aunque otra esté renovando**; una misma cuenta nunca
  se lanza dos veces a la vez. Hay un margen aleatorio de ±5 min sobre la hora elegida.
- **Tope de simultáneas:** por defecto 3 cuentas renovando a la vez (cada una abre su
  Chromium). Se cambia con la variable de entorno `WALLAREN_MAX_SIMULTANEAS`; el margen
  aleatorio, con `WALLAREN_JITTER` (segundos, `0` = hora exacta).
- **Sesión caducada:** en una ejecución programada no hay nadie para iniciar sesión,
  así que la cuenta se salta y el error queda en su panel de actividad.
- **Cerrar sesión / Eliminar cuenta:** solo afectan a esa cuenta; las demás no se tocan.
- Si ya usabas la versión de una sola cuenta, tu sesión (`perfil_wallapop/`), tus
  anuncios y tu programación se convierten solos en la primera cuenta.

## 📲 Avisos al móvil por Telegram

Cuando empieza una renovación (manual o programada) te llega un aviso `▶`, y cuando
termina, otro con el resultado: `✔` todo bien, `⚠` con errores, `⏹` cancelada, o `🔑` si la sesión de esa
cuenta ha caducado y no se ha renovado nada (en ese caso hay que entrar al panel e
iniciar sesión de nuevo). Es opcional: sin configurar no se envía nada.

También avisa (`⏰`) si una renovación programada **no se llegó a ejecutar** porque el
servidor estaba apagado (el aviso llega al volver a arrancarlo) o el equipo estuvo
suspendido más de 4 horas. Solo avisa: no renueva por su cuenta.

1. En Telegram habla con **@BotFather** → `/newbot` → guarda el **token** que te da.
2. Abre tu bot nuevo, pulsa **Iniciar** y escríbele cualquier cosa.
3. Copia `.env.example` como `.env` y pega el token en `TELEGRAM_BOT_TOKEN=`.
4. Obtén tu chat id y pégalo en `TELEGRAM_CHAT_ID=`:
   ```bash
   python notificaciones.py --chat-id
   ```
5. Reinicia el servidor y comprueba que llega el aviso:
   ```bash
   python notificaciones.py
   ```

> 🔒 `.env` está en `.gitignore`: el token no se sube al repositorio. Quien tenga el
> token puede escribir con tu bot, así que trátalo como una contraseña. Un fallo al
> avisar (sin red, token mal puesto…) nunca interrumpe una renovación.

**Cómo obtiene tus anuncios:** reutiliza la API interna que usa la propia web
(`api/v3/user/items`), enviando el token que Wallapop guarda en la cookie
`accessToken`. Es la misma información que ves en «mis anuncios», sin escribir nada.

**Cómo renueva un anuncio:** **vuelve a subirlo desde cero, idéntico, y borra el
original**. En concreto:

1. Lee el anuncio completo por la API interna (`GET /items/{id}`): título,
   descripción, precio, categoría, estado, marca, envío, ubicación y fotos.
2. Vuelve a descargar sus fotos de la CDN **en el mismo orden**.
3. Lo republica con el **asistente web de publicación**, con los **mismos datos**
   y las **mismas fotos en el mismo orden**. Las fotos se suben **de una en una**
   (para mantener el orden) y el paso final se rellena en **una sola pasada**
   (título, descripción, precio, estado y, solo si hace falta, marca),
   comprobando que no queda ningún obligatorio vacío **antes de publicar**.
   El **precio que hayas puesto en el panel manda** sobre el del anuncio
   antiguo (si cambias 35 € → 30 € en el panel, el nuevo sale a 30 €).
4. **Verifica el orden real de las fotos publicadas.** Wallapop sube todas las
   fotos en **una sola petición** al pulsar Continuar y a veces intercambia la 1ª
   y la 2ª. Si el orden no coincide, lo **corrige sin borrar ni resubir**:
   reproduce lo que hace el editor al guardar, un `PUT /items/{id}` con la lista
   `pictures` en el orden correcto (`reordenar_fotos_api`). Solo como último
   recurso reintenta. La comparación de fotos es por **contenido** (firma
   visual de luminancia), no por el nombre.
5. **Solo cuando la copia nueva está confirmada, borra el original**
   (`DELETE /items/{id}`).

> Se publica **antes de borrar** a propósito: si la resubida falla (p. ej. el
> asistente se atasca), el anuncio original **sigue publicado** y no se pierde
> nada. Puede aparecer un duplicado momentáneo, pero es recuperable; perder el
> único ejemplar, no.

El resultado queda **exactamente igual** (mismo título y datos, misma portada y
mismas fotos en el mismo orden). Lo único que cambia es el **ID/enlace** del
anuncio, algo normal al volver a subirlo.

> Nota: no se «edita» el anuncio (la vía de editar con el toque ✦ quedó
> descartada); la renovación siempre es **resubir + borrar**. La única excepción
> es la corrección del orden de las fotos, que usa el mismo `PUT` del editor
> pero enviando **los mismos datos** (solo cambia el orden de las fotos).
>
> Si algún anuncio quedó con las fotos desordenadas, existe
> `corregir_orden_fotos(id, item_referencia)` en `bot.py` (envoltorio de
> `reordenar_fotos_api`), que las deja en el orden de `item_referencia`.

---

## 🖥 Uso del panel web

| Acción | Cómo |
|---|---|
| Ver mis anuncios reales | Al iniciar sesión, el panel **«Mis anuncios en Wallapop»** (columna derecha) los lista automáticamente |
| Importar sin escribirlos | Botón **«Importar todos a mi panel»** (o elige algunos en el selector) |
| Cambiar / añadir cuenta | Menú de la cuenta (arriba a la derecha) → elegir una cuenta o **«Añadir cuenta»** |
| Cerrar sesión de una cuenta | Menú de la cuenta → **«Cerrar sesión»** (borra sus cookies y sus anuncios del panel; las demás cuentas no se tocan) |
| Refrescar la cuenta | Menú de la cuenta → **«Actualizar anuncios»** relee cuenta y anuncios de Wallapop |
| Añadir anuncio a mano | Botón **«Nuevo producto»** → rellenar título, precio, URL… |
| Renovar ahora | Marcar casillas → **«Renovar seleccionados ahora»** (resube y borra cada uno idéntico) |
| Renovar uno solo | Botón **«Renovar»** en la tarjeta del producto (resube y borra idéntico) |
| Cambiar el precio | Campo **«Precio (€)»** dentro de cada tarjeta del panel. Ese precio **manda** en la próxima renovación (aunque el anuncio tenga otro) |
| Activar renovación semanal | Tarjeta **«Programación»** (de la cuenta seleccionada) → día + hora → **Guardar** |
| Pausar un anuncio | **Editar** → desmarcar «Incluir en la renovación programada» |
| Ver progreso | Panel de progreso con barra y registro de eventos en tiempo real |

> 💡 **Importación inteligente:** los anuncios ya importados **no se duplican**
> (se identifican por su ID de Wallapop). Los anuncios caducados entran como
> **Pausados** para que no se incluyan en la renovación automática.

La programación por defecto sugerida: **viernes a las 10:00** (se puede cambiar a cualquier día/hora).
La configuración se guarda en SQLite y se **restaura sola** al reiniciar el servidor.

---

## 🤖 Medidas anti-detección incluidas

- Flag `--disable-blink-features=AutomationControlled` y ocultación de `navigator.webdriver`.
- Perfil persistente con cookies y `user_agent` real (sin login en cada ejecución).
- Función `esperar_aleatorio(min, max)` con pausas orgánicas entre clics y navegación.
- Escritura de texto **carácter a carácter** con retardo variable.
- **Pausa aleatoria** entre la renovación de un anuncio y el siguiente (configurable en «Velocidad de renovación»: de 0,5-1 min a 3-8 min).
- Un perfil de Chromium y, si quieres, un proxy **distintos por cuenta**.
- Scroll suave y desplazamientos aleatorios por la página.

---

## 🔧 Solución de problemas

| Problema | Solución |
|---|---|
| «No encontré el anuncio en tu cuenta» | El anuncio debe seguir existiendo en tu catálogo de Wallapop. La renovación lee por API (`GET /items/{id}`) y, si Wallapop cambia su HTML o sus endpoints, revisa los selectores del asistente (`step-title`/`step-photo`/`step-category`/`step-listing`) y las constantes `API_*` en `bot.py`. |
| «Sesión no iniciada» / «La sesión de Wallapop ha caducado» | Selecciona esa cuenta y pulsa **«Iniciar sesión»** en su menú de nuevo (o borra su carpeta en `perfiles/` y repite el login). |
| No aparecen mis anuncios en el panel | Menú de la cuenta → **«Actualizar anuncios»**. Si sigue vacío, vuelve a iniciar sesión (la sesión puede haber caducado). |
| Chromium se cierra y se reabre durante el login | Solucionado: el panel ya no abre el navegador por su cuenta mientras haces login. Si te pasa, asegúrate de tener la última versión del código. |
| La ventana de login se cierra antes de terminar | El bot solo la cierra cuando confirma la sesión contra la API. Si se cerró antes, no cierres tú la ventana: se cerrará sola al terminar. |
| La API de anuncios da 401/403 | Es la señal de que la sesión caducó: **Cerrar sesión** → **Iniciar sesión** en esa cuenta. |
| Quiero entrar con otra cuenta de Wallapop | Menú de la cuenta → **«Añadir cuenta»** (o **«Cerrar sesión»** en una existente y volver a **«Iniciar sesión»**). |
| La tarea programada no dispara | Comprueba que el servidor siga abierto a esa hora (`GET /api/cuentas` muestra la próxima ejecución de cada cuenta). |
| El navegador no se abre | Ejecuta `playwright install chromium` y comprueba que `WALLAPOP_HEADLESS` no esté activo. |

---

## 🔌 Resumen de la API REST

| Método | Ruta | Descripción |
|---|---|---|
| `GET/POST` | `/api/cuentas` | Listar cuentas (con su programación y estado) / crear una |
| `PUT/DELETE` | `/api/cuentas/{id}` | Cambiar nombre o proxy / eliminar la cuenta |
| `POST` | `/api/cuentas/{id}/sesion` | Abrir el navegador de esa cuenta para login manual |
| `POST` | `/api/cuentas/{id}/refrescar` | Relee la cuenta y sus anuncios e importa automáticamente |
| `POST` | `/api/cuentas/{id}/cerrar-sesion` | Cierra sesión y borra los anuncios de ESA cuenta |
| `GET/POST/DELETE` | `/api/cuentas/{id}/programacion` | Consultar / crear / borrar el cron semanal de la cuenta |
| `POST` | `/api/cuentas/{id}/renovacion/cancelar` | Cancela la renovación en curso de la cuenta |
| `GET` | `/api/productos?cuenta_id=` | Listar productos (de una cuenta, o de todas) |
| `POST` | `/api/productos` | Crear producto (`cuenta_id` indica la cuenta) |
| `GET/PUT/DELETE` | `/api/productos/{id}` | Leer / editar / borrar |
| `POST` | `/api/renovar` | Renovar un lote (`{"ids": [1,2,3]}`; se agrupa por cuenta) |
| `POST` | `/api/renovar/{id}` | Renovar un producto |
| `GET` | `/api/estado?cuenta_id=` | Progreso de la cuenta indicada + resumen de todas |
| `GET/POST` | `/api/espera` | Pausa entre anuncios (común a todas las cuentas) |
| `GET` | `/api/notificaciones` | ¿Están configurados los avisos de Telegram? |
| `POST` | `/api/notificaciones/probar` | Envía un aviso de prueba a Telegram |
