# 🔄 WallaRen

Panel web para **programar y ejecutar la renovación de anuncios propios** en Wallapop, con
varias cuentas, avisos al móvil y automatización del navegador.

**Python · FastAPI · Playwright · APScheduler · SQLite · Tailwind CSS**

> ⚠️ **Proyecto personal, no afiliado a Wallapop.** Automatizar la plataforma puede incumplir
> sus condiciones de uso y acabar en la suspensión de la cuenta. Úsalo solo con tus propios
> anuncios y bajo tu responsabilidad.

![Panel principal](capturas/panel.png)

<details>
<summary>Más capturas (varias cuentas y vista móvil)</summary>

![Selector de cuentas](capturas/cuentas.png)

<img src="capturas/movil.png" alt="Vista en el móvil" width="320">

</details>

*Las capturas usan datos ficticios.*

---

## ✨ Qué hace

- **Renovación manual o semanal:** sube una copia idéntica del anuncio y, cuando está
  confirmada, borra el original.
- **Varias cuentas:** cada una con su sesión, sus anuncios, su horario y un proxy opcional.
- **Ejecución simultánea con límite:** cuentas distintas pueden renovar a la vez; una misma
  cuenta nunca se lanza dos veces.
- **Avisos por Telegram:** al empezar, al terminar, si caduca la sesión y si una ejecución
  programada se pierde.
- **Panel web:** progreso en tiempo real, registro de actividad, cancelación y ritmo
  configurable.

## 🧠 Decisiones técnicas

| Problema | Solución |
|---|---|
| Si falla la resubida, no se puede perder el anuncio | Se **publica antes de borrar**. Como mucho queda un duplicado, que es recuperable |
| Las fotos a veces se publican en otro orden | Se verifica **por contenido** (firma de luminancia) y se corrige sin volver a subir |
| Varias cuentas a la vez sin pisarse | Estado, cancelación y perfil de navegador **por cuenta**, más un semáforo global |
| El programador no sabe qué pasó con el servidor apagado | La próxima ejecución se **guarda en base de datos** y se comprueba al arrancar |
| Playwright falla con `uvicorn --reload` en Windows | Se ejecuta en un **hilo con su propio bucle de eventos** |
| Un fallo del aviso no puede romper una renovación | El envío a Telegram **nunca lanza excepciones** |

## 📁 Estructura

```
WallaRen/
├── main.py            # Servidor FastAPI, API REST y programación (APScheduler)
├── bot.py             # Automatización del navegador con Playwright (async)
├── database.py        # Persistencia en SQLite
├── notificaciones.py  # Avisos por Telegram (solo biblioteca estándar)
├── templates/
│   └── index.html     # Panel web de una sola página con Tailwind CSS
└── requirements.txt
```

Al arrancar se crean `productos.db` y, con cada cuenta, su perfil en `perfiles/<id>/`.
Ninguno de los dos se versiona.

---

## 🚀 Instalación

Requiere Python 3.10 o superior.

**Windows (PowerShell):**
```powershell
py -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
playwright install chromium
uvicorn main:app --reload
```

**Linux / macOS:**
```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
playwright install chromium
uvicorn main:app --reload
```

El panel queda en **http://127.0.0.1:8000** y la documentación de la API en
**http://127.0.0.1:8000/docs**.

> 🔒 El panel **no tiene contraseña**: úsalo solo en tu equipo y no lo expongas a internet.

## 🔑 Primer uso

1. En el panel, abre el menú de cuentas (arriba a la derecha) → **«Añadir cuenta»**.
2. Pulsa **«Iniciar sesión»** y entra **a mano** en la ventana de Chromium que se abre.
3. Al detectar la sesión, tus anuncios **se importan automáticamente**.
4. Selecciona anuncios y pulsa **«Renovar seleccionados»**, o programa un día y una hora.

La sesión queda guardada en el perfil de la cuenta, así que no hay que repetir el login
hasta que caduque.

### Programación

- Cada cuenta tiene su día y su hora, con un margen aleatorio de ±5 min.
- Por defecto renuevan como máximo 3 cuentas a la vez (`WALLAREN_MAX_SIMULTANEAS`). El
  margen se cambia con `WALLAREN_JITTER` (segundos, `0` = hora exacta).
- Si la sesión ha caducado en una ejecución programada, esa cuenta se salta y se avisa.
- El servidor tiene que estar encendido a la hora programada.

## 📲 Avisos por Telegram (opcional)

| Aviso | Significado |
|---|---|
| `▶` | Empieza una renovación |
| `✔` | Ha terminado bien |
| `⚠` | Ha terminado con errores |
| `⏹` | Se ha cancelado |
| `🔑` | La sesión ha caducado y no se ha renovado nada |
| `⏰` | Una ejecución programada no se llegó a hacer |

1. En Telegram, habla con **@BotFather** → `/newbot` → guarda el **token**.
2. Abre tu bot, pulsa **Iniciar** y escríbele cualquier cosa.
3. Copia `.env.example` como `.env` y pega el token en `TELEGRAM_BOT_TOKEN=`.
4. Ejecuta `python notificaciones.py --chat-id` y pega el resultado en `.env`.
5. Comprueba que llega con `python notificaciones.py` y reinicia el servidor.

> El token permite escribir con tu bot: trátalo como una contraseña. `.env` no se versiona.

---

## ⚙️ Cómo se renueva un anuncio

1. Lee el anuncio completo por la API interna que usa la propia web (título, descripción,
   precio, categoría, estado, marca, envío, ubicación y fotos).
2. Descarga las fotos **en el mismo orden**.
3. Lo publica con el asistente web. El **precio del panel manda** sobre el antiguo.
4. **Verifica el orden de las fotos** publicadas y lo corrige si hace falta.
5. **Solo con la copia confirmada, borra el original.**

El resultado es el mismo anuncio con un enlace nuevo.

## 🔌 API REST

| Método | Ruta | Descripción |
|---|---|---|
| `GET/POST` | `/api/cuentas` | Listar o crear cuentas |
| `PUT/DELETE` | `/api/cuentas/{id}` | Editar o eliminar una cuenta |
| `POST` | `/api/cuentas/{id}/sesion` | Abrir el navegador para el login manual |
| `POST` | `/api/cuentas/{id}/refrescar` | Releer e importar sus anuncios |
| `POST` | `/api/cuentas/{id}/cerrar-sesion` | Cerrar sesión y borrar sus anuncios del panel |
| `GET/POST/DELETE` | `/api/cuentas/{id}/programacion` | Consultar, crear o borrar la programación |
| `POST` | `/api/cuentas/{id}/renovacion/cancelar` | Cancelar la renovación en curso |
| `GET/POST` | `/api/productos` | Listar o crear anuncios |
| `GET/PUT/DELETE` | `/api/productos/{id}` | Leer, editar o borrar |
| `POST` | `/api/renovar` · `/api/renovar/{id}` | Renovar varios o uno |
| `GET` | `/api/estado?cuenta_id=` | Progreso de una cuenta y resumen de todas |
| `GET/POST` | `/api/espera` | Pausa entre anuncios |
| `GET` · `POST` | `/api/notificaciones` · `/api/notificaciones/probar` | Estado y prueba de los avisos |

## 🔧 Solución de problemas

| Problema | Solución |
|---|---|
| «La sesión de Wallapop ha caducado» o error 401/403 | Selecciona la cuenta y pulsa **«Iniciar sesión»** |
| No aparecen los anuncios | Menú de la cuenta → **«Actualizar anuncios»** |
| La tarea programada no se ejecuta | Comprueba que el servidor esté abierto y el equipo sin suspender |
| El navegador no se abre | Ejecuta `playwright install chromium` y revisa que `WALLAPOP_HEADLESS` no esté activo |
| Falla la publicación tras un cambio en la web | Revisa los selectores del asistente y las constantes `API_*` de `bot.py` |

## 🗺️ Pendiente

- Tests automatizados e integración continua.
- Dividir `bot.py` en módulos.
- Autenticación en el panel y despliegue con Docker.
