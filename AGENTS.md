# AGENTS.md — Contexto operativo de 3S Recargas

> **Origen de este archivo:** lo creó OpenCode el **17-nov-2026** después de leer los dos historiales locales de Claude Code de este proyecto (`~/.claude/projects/c--Users-reals-Desktop-3srecargas/`): 1.333 mensajes del dueño (849 únicos) y 4.865 respuestas, entre el **22-sep-2026** y el **16-nov-2026**, más las **71 notas de memoria** de `~/.claude/projects/c--Users-reals-Desktop-3srecargas/memory/`.
>
> Si hay conflicto entre este archivo y el estado real del repo, **manda el repo**. Verifica con `git status`, `git log` y el código antes de actuar.
>
> Los historiales completos y las notas están fuera del repo. No se copiaron aquí para no meter datos operativos en Git. En una sesión nueva, lee primero `memory/MEMORY.md` y la nota que corresponda al tema.

---

## 0. Resumen en 10 líneas

- **3S Recargas** es una tienda Flask de recargas de juegos (Free Fire, Blood Strike, Mobile Legends, Telegram, tarjetas, Wallet…) con panel admin, cuentas/perfiles, puntos, chat de soporte, programa de creadores y minijuegos.
- El dueño es **Sebastián** (`realsebastian28@gmail.com`), habla solo español, no es programador y trabaja con **capturas de pantalla** y pedidos cortos.
- Producción: **https://3srecargas.com** y **https://3srecargas.net**, en un VPS Hostinger; PostgreSQL en otro servidor por túnel SSH.
- Repo: **github.com/2eliot/3srecargas**. La rama de trabajo real es **`fix/recarga-acumulada-seguridad`**; en el último estado está igual a `origin/main`.
- Último commit desplegado (código): **`e8dd822`** (11-dic-2026): seguridad de órdenes + Google Authenticator + bloqueos por IP, juegos apagados, ubicación de IPs, etiqueta de canjes, **códigos cifrados**, **códigos de regalo 3S- con límite de 30 min por ID**, **API del live**, **compra permitida si la verificación de ID está caída**, **apartado Cambiar contraseñas con 2FA**, **interruptor manual de proveedor de respaldo**, **botón para aprobar una orden con el respaldo**, **órdenes en curso que conservan su proveedor al cambiar el mapeo**, **botón de respaldo para esas órdenes**, **referencias bancarias de 5 dígitos** y **verificación de Bancamiga con Referencias**. Incluye el merge de `736284b` de Eliot (código de Revendedores en la orden).
- **Todo está commiteado y desplegado.** No hay cambios de código pendientes. Falta que el dueño configure el Authenticator en su primer login; fail2ban es opcional (jail desactivado).
- Desarrollo local en Windows: **puerto 5001**, SQLite `data/app.db`. El puerto 5000 es OTRO proyecto.
- La web es **mobile-first**: en PC debe verse como un celular, salvo el panel admin.
- Regla de oro: **no tocar otros proyectos** del dueño (3sticket, 3srevendedores, etc.) ni mezclar sus reglas.
- Cuando dice **“terminamos”** = commit local; **“sube todo”** = commit + push + desplegar en el VPS; **“link para Eliot”** = repo + commit en dos líneas.

---

## 1. Cómo trabajar con el dueño

- **Idioma:** siempre español. Tono claro, directo y no técnico. Él escribe con errores y sin ñ porque usa teclado US; no se los corrijas en la respuesta ni los copies.
- **Capturas:** su forma principal de especificar es un pantallazo del admin o de la tienda. Mira **qué parte de la pantalla está señalando** antes de asumir otra cosa.
- **Cambios pequeños y rápidos:** pide “más grande”, “centrado”, “más abajo”, “que no se vea pegado”. Haz exactamente eso, sin rediseñar de más.
- **Si dice “no lo veo”:** no asumas caché. Mira su captura y comprueba que el control esté visible **sin hacer scroll** (scrollY 0). Los controles importantes van arriba, junto al estado o título de lo que controlan.
- **“Esto es solo pregunta” / “no hagas nada” / “avísame antes”:** investiga en modo lectura y responde; **no edites código** hasta que lo pida.
- **No lances agentes, auditorías ni revisiones completas** mientras él sigue pidiendo cambios. Solo pruebas normales. Los agentes se activan cuando dice “terminamos” o lo pide expresamente.
- **No le pidas contraseñas ni llaves por chat.** No guardes contraseñas en memoria ni en archivos del repo.
- **No mezcles proyectos.** Si un pantallazo o un texto no aparece en este código, pregunta “¿esto es de 3S Recargas o de otro proyecto?” antes de investigar.
- **Precios y datos vivos:** él edita precios de paquetes a mano en el admin. No los sobrescribas en un despliegue ni en un script.
- **Cuando dudes entre dos interpretaciones:** elige la más conservadora o pregunta. Ya ha pasado que una coma mal leída puso “Juegos” donde iba “Ranking”.

---

## 2. Frases del dueño y qué significan

| Él dice | Qué hacer |
|---|---|
| “abre / levanta / activa el server” | Arrancar el servidor local en **5001** (ver §5). Verificar `curl http://127.0.0.1:5001/api/rankings` → 200. |
| “terminamos, haz lo de siempre” | `git status` / `git diff`, commit **solo** de los archivos tocados en la sesión, mensaje en español estilo `feat: ...` o `fix: ...`. **No push**. |
| “sube todo”, “sube a la web”, “sube al vps” | Commit + push a `main` y a la rama + desplegar al VPS + verificar. Si ya está todo commiteado, solo push/deploy. |
| “sube todo y dame el link para Eliot” | Todo lo anterior y responder exactamente: `Repo: https://github.com/2eliot/3srecargas` y `Commit actual: https://github.com/2eliot/3srecargas/commit/<hash completo de 40>` (dos líneas, hash completo). |
| “¿subiste?” | Verificar de verdad (git y web); no responder solo porque se hizo el commit. |
| “esto es solo pregunta” | Responder sin tocar nada. |
| “avísame antes” | Revisar solo lectura, explicar y esperar su decisión. |
| “no me gustó, borra todo lo que hiciste” | Revertir **solo** lo de esa petición y verificar que quedó byte a byte como antes. |
| “ya lo hice / yo lo hago manual” | No repetir la acción; dejar registro y seguir. |

---

## 3. Datos del proyecto

### Stack

- **Flask 3** + **SQLAlchemy 2** + **Flask-Login** + Jinja2.
- Producción: **PostgreSQL**; local: **SQLite** (`data/app.db`, ignorado por git).
- Frontend: HTML/Jinja + CSS propio (`neon.css`, `main.css`, `profile.css`, `admin.css`) + JS vanilla. Sin build step.
- PWA instalable (`/manifest.webmanifest`, `sw.js`), notificaciones push y campana.
- IA: Gemini para leer comprobantes; DeepSeek/Gemini/otra para el asistente de soporte (la IA de soporte está **APAGADA** en producción según la última memoria).

### URLs y servidor

| Qué | Valor |
|---|---|
| Dominios | `3srecargas.com`, `3srecargas.net` (Cloudflare) |
| VPS | `177.7.62.94` (Hostinger KVM 2, Boston, Ubuntu 26.04) |
| Acceso real | `ssh -i ~/.ssh/id_ed25519_3s_webs -o IdentitiesOnly=yes tresrecargas@177.7.62.94` |
| App | `/home/apps/web-c-3srecargas` (no es repo git; el código se copia) |
| Servicio | `web-c-3srecargas.service` (systemd) → gunicorn `127.0.0.1:5002` |
| Base de datos | PostgreSQL en `177.7.62.54`, vía túnel SSH local `127.0.0.1:6432`, base `tresrecargas` |
| Túnel | Servicio `tunel-db` del VPS. **No tocarlo ni cambiar el puerto.** |
| Uploads | `app/static/uploads/` (varios GB de comprobantes reales). **Nunca borrar ni rsync --delete.** |

> **Ojo:** `CLAUDE.md` (creado por Eliot) está desactualizado en el acceso: dice `root` y una llave en `C:\Users\user\.ssh\id_ed25519`. El acceso que funciona es el de la tabla: usuario `tresrecargas` y llave `id_ed25519_3s_webs`. No cambies la llave ni pidas la contraseña.

### Requisitos en el servidor

- Python **3.14** en producción. `requirements.txt` del repo no compila tal cual.
- En el servidor existe **`requirements.migracion.txt`**:
  - `Pillow>=11.0`
  - `psycopg2-binary>=2.9.10`
  - `SQLAlchemy==2.0.54` **fijado** (2.1 cambia a psycopg v3 y rompe con `ModuleNotFoundError: psycopg`).
- Si agregas dependencias, actualiza también ese archivo en el servidor.

---

## 4. Estado actual (21-dic-2026)

- **Rama actual:** `fix/recarga-acumulada-seguridad`; el código desplegado es `074735e` (21-dic-2026).
- `origin/main` y `origin/fix/...` tienen el código `074735e` (más la documentación posterior); el puntero local `main` puede estar atrás: no lo uses como referencia sin actualizarlo.
- **Último despliegue:** 21-dic-2026, commit de código `074735e`: **`Recharge status='error'` de Revendedores ahora se reintenta automáticamente** (antes se marcaba `rejected` y había que confirmar a mano). Se trata como error temporal: reintento cada 30 s durante 24 h, marcado `ambiguous_attempt` para consultar antes el estado del intento anterior en Revendedores (si está `fallida` genera intento nuevo; si `procesando` espera; si `completada` la sincroniza; si no responde, espera). Caso `961265300137` (Free Fire 110💎): se había bloqueado por `Recharge status='error'`; se confirmó el intento 1 como `fallida` y se completó al reintentar. Respaldo de código `backups-deploy/code-20261221-172454.tgz`; base `backups-deploy/db-20261221-170734.dump`.
- **Despliegue anterior (20-dic-2026, `be8c847`):** **cuando hay varios pagos sin usar que terminan igual (referencias con pocas cifras útiles, p. ej. `000000069` que termina en `69`), `_claim_if_covers` desempata por monto exacto de la orden**: si exactamente uno coincide, lo toma; si hay dos o ninguno, no adivina. Caso `571552098071`: la referencia `000000069` coincidía con 2 pagos disponibles (Bs 2.631,00 correcto y Bs 2.675,00); antes no verificaba; ahora tomó `bancamiga:63075` y la orden se completó vía Revendedores. Respaldo de código `backups-deploy/code-20261220-161153.tgz`; base `backups-deploy/db-20261220-161142.dump`.
- **Despliegue anterior (19-dic-2026, `b78c501`):** **los errores temporales de Revendedores se reintentan cada 30 segundos** (antes 60 s) durante 24 h (`REV_TRANSIENT_RETRY_SECONDS = 30`). Antes de cada reintento se consulta el estado del intento anterior en Revendedores: si está **`procesando`** espera sin reenviar; si está **`completada`** la sincroniza sin recargar; si está **`fallida`** genera un intento nuevo. Si no se puede consultar y el intento está en duda, espera. El scheduler revisa cada 20 s, así que el reintento real tarda ~30-50 s. Las notas nuevas dicen “cada 30 segundos”. Respaldo de código `backups-deploy/code-20261219-160103.tgz`; sin cambios de base.
- **Despliegue anterior (19-dic-2026, `2f7f071`):** **el error temporal de Hyper/Revendedores después de enviar el canje de Free Fire ID se trata como temporal** (“Hyper respondió con error temporal después de enviar el canje; no se marca fallo automático”); antes no estaba en los patrones, se marcaba `rejected` y no se reintentaba. Se marca `ambiguous_attempt` para consultar el estado en Revendedores antes de generar otro intento (un PIN se canjea una sola vez). Respaldo de código `backups-deploy/code-20261219-155541.tgz`; base `backups-deploy/db-20261219-155528.dump`.
- **Despliegue anterior (18-dic-2026, `f2e4d8f`):** **los rechazos temporales de Revendedores se reintentan cada 60 segundos** en vez de 5 minutos, durante 24 h (`REV_TRANSIENT_RETRY_SECONDS = 60`; el scheduler revisa cada 20 s, así que el reintento real tarda ~60-80 s). Las notas nuevas dicen “cada 60 segundos” (`_rev_retry_every_label`). Respaldo de código `backups-deploy/code-20261218-023305.tgz`; sin cambios de base.
- **Despliegue anterior (18-dic-2026, `711f746` en `main` `77adc28`):** **la barra superior del admin muestra el saldo disponible de Revendedores y Central One** junto al usuario (ruta `/admin/providers/balance`, caché de 30 s por proceso; Revendedores `GET /api/v1/balance` → `user.balance`; Central One `fetch_balance` → `available_balance`). Se refresca cada 60 s; punto verde si responde y “—” rojo si falla. Al desplegar se fusionó `f8ad9cc` de Eliot (`order_processing.py`, el canje de FF ID en duda se reintenta solo), que ya estaba copiado en el servidor. Respaldo de código `backups-deploy/code-20261218-015543.tgz`; sin cambios de base.
- **Despliegue anterior (15-dic-2026, `f0e2c5e`):** **el detalle de la orden permite corregir manualmente la referencia de Bancamiga** (formulario “Corregir referencia de Bancamiga” y botón “Validar con la referencia actual”). Al guardar una referencia distinta se limpia la extraída por la IA y se re-verifica en Referencias; si el pago no cubre el total con la tolerancia del 1 %, queda en “Completar pago”. Respaldo de código `backups-deploy/code-20261215-055942.tgz`; sin cambios de base.
- **Despliegue anterior (13-dic-2026, `e439668`):** **el mantenimiento programado por hora ahora se puede repetir**: “Una sola vez”, “Todos los días” o “Cada semana” con día de la semana (lunes a domingo), como una alarma. Las ventanas repetidas se calculan solas (incluso si cruzan medianoche) y no vencen. Respaldo de código `backups-deploy/code-20261215-033118.tgz`; sin cambios de base.
- **Despliegue anterior (13-dic-2026, `9828d0f`):** **el detalle de la orden en el admin muestra el monto en bolívares** debajo del monto en dólares (filtro `bs_money`, formato venezolano). Si la orden espera el pago restante, muestra también cuánto falta. Respaldo de código `backups-deploy/code-20261213-201143.tgz`; sin cambios de base.
- **Despliegue anterior (13-dic-2026, `cf0ba0a`):** **al apagar un juego se apagan todos sus paquetes** (además del bloqueo de `/checkout`), y **dependencias actualizadas**: Werkzeug 3.1.9, requests 2.34.2, Pillow 12.3.0, `cryptography>=50.0.1` declarada en `requirements.txt` y `requirements.migracion.txt`. Respaldo de código `backups-deploy/code-20261213-200325.tgz`; base `backups-deploy/db-20261213-200325.dump`; freeze del venv `backups-deploy/venv-freeze-20261213-200528.txt`.
- **Datos del 21-dic (sin commit):** ataque de comprobantes 1×1 + referencias inventadas: 2 órdenes rechazadas (`686048016034` ref `003456789012` y `140565619458` ref `009988776655`, IP `169.150.198.75` de Datacamp/VPN Brasil, correo `nxr9z4mq2@gmail.com`, jugador `957405315`); no acertó ningún pago. Se **bloqueó la IP 30 días** (hasta 20-ene-2027). Se detectaron 5 cuentas creadas por el atacante: `nxprobe7q2k@mailtm.example` (14822), `nxprobe9z4m@mailtm.example` (14825), `nxr9z4mq1@gmail.com` (14827), `nxr9z4mq2@gmail.com` (14828, la de la orden) y `ssti7q2k49@gmail.com` (14832); siguen activas (solo la 14828 tenía 1 orden rechazada). `mailtm.example` pasó la validación de correos (dominio `.example`); pendiente bloquearlo. La orden `961265300137` (Free Fire 110💎, pago `bancamiga:64396`) se había bloqueado por `Recharge status='error'`; se confirmó el intento 1 como `fallida` y se completó al reintentar.
- **Datos del 20-dic (sin commit):** tras verificar los pagos de las pendientes (varias se completaron al aparecer el pago), quedó solo `571552098071` (Free Fire 341💎, ref `000000069`), que no verificaba por haber 2 pagos disponibles terminando en `69`; con `be8c847` tomó el de monto exacto `bancamiga:63075` y se completó vía Revendedores. Pendientes finales: solo `394059193989` y `296133698228`, ambas con pago verificado y **Error de ID del jugador** (requieren que el cliente dé el ID correcto). **Auditoría de 800 órdenes Bancamiga (20-dic):** ninguna aprobada automáticamente con monto insuficiente; 4 alertas eran pagos completados con un segundo pago que suman el total exacto, 1 estaba rechazada, y **1 completada a mano fuera de tolerancia** (`510041653125`: Bs 2.600 de Bs 2.631, faltaron Bs 31 = 1,18 %, `payment_verified_at=None` y `awaiting_payment_completion=True`; no la aprobó el sistema). Los 7 pagos sin monto en el raw se consultaron por su ID en Referencias: todos cubren o están dentro de la tolerancia del 1 %.
- **Datos del 19-dic (sin commit):** las 2 órdenes Free Fire 682💎 con “Hyper respondió con error temporal después de enviar el canje” (`656899448130`, `659925473225`) estaban bloqueadas como `rejected`; se verificó en Revendedores que sus intentos habían quedado `fallida` y se reintentaron: ambas **completadas** (2 pasos). La 220💎 `802810576358` ya completó sola. Quedan **2 pendientes con “Error de ID del jugador”** (`394059193989`, `988928371365`, Free Fire 341💎): el ID no existe; no se reintentan hasta que el cliente dé el ID correcto y se use “Guardar ID y reprocesar”.
- **Datos del 18-dic (sin commit):** en Revendedores el **paquete 1 “100+10”** del producto **“Free Fire ID”** fue eliminado; los paquetes de tienda **110💎, 220💎 y 682💎** usaban ese ítem (17) y quedaban bloqueados con “Paquete 1 no encontrado o inactivo”. Se corrigió el mapeo de esos 3 paquetes: el componente 100+10 ahora usa el **ítem 1** (`free fire 20%`, paquete 6, “💎100 + 10 Bono”), mismas cantidades (110 = 1×, 220 = 2×, 682 = 520+52 + 1×). No se tocaron precios de venta. Se reprocesaron y **completaron las 6 órdenes** bloqueadas: `228506557744`, `309423167765`, `692608314157`, `412045665310`, `646942130258`, `997868376118`. Las 2 de Roblox (500 y 300 Robux) se completaron solas. También completaron `153024729156` (1166💎, ya estaba), `596659024762` (682💎) y `252351247496` (4796💎, sola). Queda **solo** `212478108155` (Clash Royale Pass Royale, manual sin entrega automática).
- **Datos del 13-dic (sin commit):** cupón `TEST10` eliminado (10 %, sin usos); paquetes de TikTok, Telegram, Apple, PlayStation, XBOX y Discord Nitro apagados; a las 11 órdenes fraudulentas se les registró el **monto realmente cobrado** en `paid_amount_bs` para que Estadísticas muestre la pérdida: las 7 de 12.320💎 quedaron con **ingreso $0,59, costo $476,54 y ganancia -$475,95**.
- **Despliegue anterior (13-dic-2026, `7bc151e`):** **al cambiar el paquete de una orden se asigna la relación del paquete nuevo (no solo el id), se recalcula el descuento y el monto en Bs sobre el precio neto, y Estadísticas usa `paid_amount_bs` (lo realmente cobrado) antes que el precio de lista**. Corrige el caso de la orden `132049683675`, que inflaba el ingreso del paquete 1166💎 en $68,77. Respaldo de código `backups-deploy/code-20261213-195848.tgz`; respaldo de base `backups-deploy/db-20261213-195757.dump`.
- **Despliegue anterior (13-dic-2026, `b58c06c`):** **Bancamiga exige siempre el monto que informa Referencias y lo compara con el precio usando la tolerancia del 1 %; si no cubre, la orden queda en “Completar pago” y nunca se aprueba ni se entrega; sin monto tampoco se aprueba; un pago que ya cuenta en otra orden no se acepta**. Respaldo de código `backups-deploy/code-20261213-190118.tgz`; sin cambios de base.
- **Despliegue anterior (13-dic-2026, `6e6c742`):** **corrige que `ya_aprobado` aprobaba sin comparar el monto** (caso de las 11 órdenes con pagos de Bs 50/200/300 por paquetes de hasta $76; faltante Bs 593.328). Respaldo `backups-deploy/code-20261213-185015.tgz`; sin cambios de base.
- **Despliegue anterior (13-dic-2026, `8f0f94e`):** **la verificación del pago reintenta hasta ~3 horas (540 intentos de fondo / 1800 de la página)**. Respaldo de código `backups-deploy/code-20261213-150609.tgz`; sin cambios de base.
- **Despliegue anterior (12-dic-2026, `5aec265`):** **el botón “Guardar ID y reprocesar” destraba solo las órdenes bloqueadas por mapeo viejo**. Respaldo de código `backups-deploy/code-20261212-225152.tgz`; sin cambios de base.
- **Despliegue anterior (12-dic-2026, `e56d4f5`):** **fecha y hora pequeña debajo del paso final de la orden; se quitó la línea grande**. Respaldo de código `backups-deploy/code-20261212-144651.tgz`; sin cambios de base.
- **Despliegue anterior (12-dic-2026, `9adfb46`):** **fecha y hora en la tarjeta de la orden del cliente (creada, pago y actualizada) arriba del resumen** (reemplazado por `e56d4f5`). Respaldo de código `backups-deploy/code-20261212-144322.tgz`; sin cambios de base.
- **Despliegue anterior (12-dic-2026, `e4c840c`):** **contador de mantenimiento con horas, minutos y segundos en grande, actualizándose cada segundo**. Respaldo de código `backups-deploy/code-20261212-022850.tgz`; sin cambios de base.
- **Despliegue anterior (12-dic-2026, `b26a44a`):** **mantenimiento programable solo por hora (de HH:MM a HH:MM) y contador grande de minutos restantes**. Respaldo de código `backups-deploy/code-20261212-021952.tgz`; sin cambios de base.
- **Despliegue anterior (12-dic-2026, `027aac9`):** **Bancamiga se verifica solo por la referencia, sin fecha, y busca el pago con o sin ceros (últimos 6 y últimos 5)**. Respaldo de código `backups-deploy/code-20261212-020955.tgz`; sin cambios de base.
- **Despliegue anterior (12-dic-2026, `3f43e1e`):** **quitar el envío de fecha; las referencias de 5 cifras se buscan en la lista por referencia**. Respaldo de código `backups-deploy/code-20261212-020623.tgz`; sin cambios de base.
- **Despliegue anterior (12-dic-2026, `f1d0b29`):** **mandar fecha para referencias de 5 cifras con ceros** (quedó reemplazado por `3f43e1e`/`027aac9`; ya no se envía fecha). Respaldo de código `backups-deploy/code-20261212-020158.tgz`; sin cambios de base.
- **Despliegue anterior (12-dic-2026, `7784b4b`):** **la página del cliente sigue consultando después del pago verificado y muestra la entrega en cuanto se completa** (antes se quedaba congelada en “procesando”). Respaldo de código `backups-deploy/code-20261212-002703.tgz`; sin cambios de base.
- **Despliegue anterior (11-dic-2026, `f395b7e`):** **primer chequeo del pago ~1 s después de crear la orden (Pabilo/Bancamiga), sin esperar al scheduler**. Respaldo de código `backups-deploy/code-20261211-235512.tgz`; sin cambios de base.
- **Despliegue anterior (11-dic-2026, `8416af9`):** **la hora de las notas se muestra como pastilla redondeada con borde/brillo rojo animado**. Respaldo de código `backups-deploy/code-20261211-231729.tgz`; sin cambios de base.
- **Despliegue anterior (11-dic-2026, `18f8bf9`):** **notas de la orden con hora de Venezuela (`dd/mm/aaaa hh:mm:ss`)**. Respaldo de código `backups-deploy/code-20261211-230451.tgz`; sin cambios de base.
- **Despliegue anterior (11-dic-2026, `04b9e83`):** **Bancamiga acepta referencias con ceros a la izquierda (`000001694`) y las busca por el final de 6 en la lista**. Respaldo de código `backups-deploy/code-20261211-225254.tgz`; sin cambios de base.
- **Despliegue anterior (11-dic-2026, `2b867e6`):** **Bancamiga usa la tolerancia, activa “Completar pago” cuando falta dinero, avisa si el pago ya se usó en otra plataforma y verifica más rápido**. Respaldos: `backups-deploy/code-20261211-203301.tgz` (antes de `371ecf5`) y `code-20261211-203655.tgz` (antes de `2b867e6`); sin cambios de base.
- **Despliegue anterior (11-dic-2026, `8353465`):** **código de ejemplo `3SRECARGAS` más pegado al campo y con efecto neón pulsante**. Respaldo de código `backups-deploy/code-20261211-191432.tgz`; sin cambios de base.
- **Despliegue anterior (11-dic-2026, `40ede50`):** **código de descuento de ejemplo `3SRECARGAS` con botón “Usar”** debajo de la casilla de descuento de la tienda. Respaldo de código `backups-deploy/code-20261211-190841.tgz`; sin cambios de base.
- **Despliegue anterior (11-dic-2026, `4ebf86c`):** **mantenimiento programado por fecha y hora de Venezuela**. Respaldo de código `backups-deploy/code-20261211-175431.tgz`; no hubo cambios de base (usa la tabla `settings`).
- **Despliegue anterior (11-dic-2026, `e8dd822`):** **Bancamiga (Referencias)** con verificación por referencia/ID, sin pedir fecha, panel de pagos y “usado en qué plataforma”. Respaldo de código `backups-deploy/code-20261211-171515.tgz`; respaldo de base antes de la migración: `backups-deploy/db-20261211-171506.dump` (38 MB).
- **Bancamiga (11-dic-2026):** método `Bancamiga (0172)` (id 5) **activo**, con `bancamiga_verify=True`, datos de pago y logo cargados. La clave `referencias_api_key` ya está configurada en **Admin → Configuración → Verificación de Pagos** y `can_verify=true`; permisos **Verificar pagos + Ver pagos + Gestionar pagos** comprobados. Cuenta Referencias “Sebastian” ····4021 activa. **Ya hay órdenes reales verificadas.** La tolerancia de Pabilo/Bancamiga es **1% fija en código** (`PABILO_MIN_ACCEPTANCE_RATIO=0.99`); el **2%** que aparece en Configuración es solo de Binance.
- **Verificación Bancamiga (11-dic-2026, `2b867e6` + `04b9e83` + `027aac9`):** Referencias filtra por **monto exacto**; si responde `no_encontrado` pero el pago existe con una diferencia pequeña, se busca por referencia en la lista y se aplica la tolerancia del **1%**. Si el pago existe pero **no alcanza**, se **reserva en Referencias** para la orden y la orden queda `awaiting_payment_completion=True`; la página muestra **“Completar pago”** con el faltante y el pago restante se verifica por Referencias y se asigna como `<orden>-R1`. Si el pago ya se usó en otra plataforma, la nota dice **dónde** (ej. 3sticket) y no se reasigna. **No se envía fecha**: con **5 cifras útiles o menos** (aunque tenga ceros) se busca en la lista por la referencia, probando los últimos 6, los últimos 5 y la versión sin ceros (`000000053504` → `053504` y `53504`); con **6+ cifras** se usa `/verificar-pago` sin fecha. Reintentos: primera consulta a **1 s**, luego cada **6 s** desde la página del cliente; el fondo cada **20 s**; hasta ~**3 horas** (540 intentos de fondo / 1800 del cliente).
- **Notas con hora (11-dic-2026, `18f8bf9` + `8416af9`):** todas las notas **nuevas** de las órdenes se guardan con `[dd/mm/aaaa hh:mm:ss]` en hora de Venezuela. Se hace en un solo lugar: el evento `Order.notes` de `app/models.py` usa `stamp_note` de `app/utils/order_notes.py`; no hay que cambiar cada sitio que escribe notas. Al cargar una orden no se vuelve a sellar; al agregar una nota solo se sella la parte nueva. En el detalle del admin la hora se dibuja como una **pastilla** (`.note-time-chip` en `admin.css`, con brillo rojo animado y `prefers-reduced-motion`); las notas viejas sin hora se siguen viendo como texto normal.
- **Primer chequeo inmediato (11-dic-2026, `f395b7e`):** al crear una orden con Pabilo/Bancamiga se lanza un hilo (`_start_immediate_payment_check` en `checkout.py`) que verifica ~1 s después; no espera al ciclo del scheduler (20 s). Si el pago aún no está, la página reintenta a 6 s y el fondo a 20 s. Caso #396206071509: creada 19:51:51, pago listo en Referencias desde 19:51:35, pero el primer chequeo fue 19:52:25 (34 s) porque la página no consultó; con el hilo habría sido ~1-2 s.
- **Tiempos de entrega medidos (12-dic-2026):** Revendedores manda la recarga en **1–4 s** y completa en **2–7 s** desde que se verifica el pago. Central One tarda **64–101 s** normales (y el caso #970992190030 quedó **2 h** por un error del proveedor: línea `reserved`, 0 entregado). El sistema no retrasa el envío; la diferencia es el proveedor. La página ahora sigue consultando cada 6 s para reflejar la entrega; antes se congelaba en “procesando”. Para igualar a Revendedores habría que cambiar mappings: Blood Strike y Discord tienen equivalente en Revendedores; Apple/Telegram/Mobile Legends/Xbox/PlayStation solo están en Central One.
- **Fecha y hora en la orden (12-dic-2026, `e56d4f5`):** en la tarjeta del cliente (`order_status.html`) la **fecha y hora pequeña** (`dd/mm/aaaa hh:mm:ss`, hora Venezuela, filtro `datetime_ve`) aparece debajo del **paso final** de la entrega (“Recarga Procesada Correctamente”, “Recarga será procesada en breve” o el código PIN), usando `order.updated_at` cuando la orden está completada. Se quitó la línea grande de “Creada / Pago / Actualizada” que se había puesto arriba (quedaba fea). En el admin, la lista de órdenes ya mostraba la fecha de creación.
- **Destrabar mapeo (12-dic-2026, `5aec265`):** si una orden quedó con `automation_response.blocked_cause='mapping'` (el paquete viejo ya no existe en Revendedores), el botón **Guardar ID y reprocesar** del admin ahora limpia ese intento aunque el ID no cambie (busca el bloqueo también dentro de los steps) y vuelve a llamar a `approve_order`. Caso #385802360811: el mapeo nuevo es `catalog_id 6` / paquete remoto 4 (“5.600 + 560”); la orden se completó vía Revendedores (order_id 120597) y el pago #52077 quedó usado.
- **Caso real #154561231650 (11-dic-2026, `04b9e83`):** orden de Bs 1.715; pago de Bs 1.717 (2 de más), referencia `000001694` = `173756001694` en el banco. Antes se descartaba por “muy corta” (se le quitaban los ceros y quedaban 4 cifras). Con el arreglo se verificó sola, se asignó el pago #49876 y la orden quedó **completada**.
- **Caso real #953934992453 (12-dic-2026, `027aac9`):** orden de Bs 1.715; pago de Bs 1.717, referencia `000014748` (5 cifras útiles) = `215011014748`. Antes fallaba con “Referencias pide la fecha”; ahora **no se envía fecha**, se busca por la referencia en la lista, se asignó el pago #50208 y la orden quedó **completada**.
- **Caso real #601759101122 (13-dic-2026, `8f0f94e`):** orden de Bs 4.440 (Bancamiga). El pago apareció en Referencias a las **10:26:16**, pero el intento 92 fue a las **10:25:05** y el límite de 30 min ya había cortado. Se verificó a mano (pago #53200) y quedó con Central One. Con el nuevo límite de ~3 horas (540/1800) el sistema habría seguido solo y lo habría tomado.
- **Caso real #673120210890 (13-dic-2026):** pago #53609 verificado; Revendedores devolvió `Recharge status='error'` en el paso 1 y el sistema lo tomó como rechazo (`blocked_cause='rejected'`), sin reintentar. Se consultó el intento anterior en Revendedores (`fallida`, sin recarga), se limpió el bloqueo y se reintentó: **paso 1 y 2 completados** (orders 122618 y 122619) y la orden quedó **completada**. El botón normal de reprocesar no limpia `rejected`; para reintentar hay que confirmar antes con el proveedor que el intento quedó fallido.
- **Caso real #132049683675 (13-dic-2026, `7bc151e`):** orden creada para 12.320💎 y cambiada por el admin a 1166💎. El recálculo tomaba el paquete viejo que quedaba en memoria y dejaba `payment_amount` en Bs 84.580; Estadísticas contaba **$76,20** de ingreso por una venta real de **$7,43**, inflando la ganancia del paquete. Se corrigió el cambio de paquete (asignar la relación, recalcular descuento y monto neto) y Estadísticas ahora usa `paid_amount_bs` antes que el precio de lista. La orden se corrigió a Bs 8.245, original $7,60 y descuento $0,23: el paquete 1166💎 del 13-dic quedó en **$210,48 de ingreso y $19,30 de ganancia** (antes $279,25 y $88,07).
- **Caso real #275823452072 (12-dic-2026, `027aac9`):** orden de Bs 2.631; pago de Bs 2.629, referencia `000000053504` = `53504` en el banco. Los últimos 6 (`053504`) no encontraban el pago porque el banco lo guarda sin ceros; ahora se prueban los últimos 5, se asignó el pago #50225 y la orden quedó **completada**.
- **Caso real #880388356533 (11-dic-2026):** orden de Bs 16.393; el pago de Bs 15.600 (pago #49808) fue usado por **3sticket 3srecargas** en la orden `3S-3-4358fdebfd41-C1` a las 16:32:45. La orden quedó **pendiente** porque el pago ya no está disponible; no se puede asignar un pago usado. Si 3sticket lo libera, el reintento automático de 3S lo toma y activa “Completar pago” por los Bs 793 que faltan.
- **Mantenimiento programado (11-dic-2026, `4ebf86c` + `b26a44a` + `e4c840c`; repetible desde `e439668`):** en el modal de **Mantenimiento** del admin hay dos formas. **Por fecha y hora:** **Empieza** y **Termina** con `datetime-local` (una sola vez). **Por hora:** **Empieza a las** y **Termina a las** (`type="time"`) con el selector **Repetir**: `Una sola vez`, `Todos los días` o `Cada semana` con día (lunes a domingo). Las repetidas se guardan en `settings` (`maintenance_repeat_mode` = `daily`/`weekly`, `maintenance_repeat_weekday` 0=lunes...6=domingo, `maintenance_time_start` / `maintenance_time_end`); la única usa `maintenance_schedule_start` / `maintenance_schedule_end` (`YYYY-MM-DDTHH:MM`). Al guardar una forma se limpia la otra. Las repetidas calculan solas la ventana activa o la próxima (incluido cruce de medianoche; si la hora de fin es menor o igual que la de inicio, termina al día siguiente) y no vencen. La tienda se apaga sola al empezar y vuelve sola al terminar; el interruptor manual (`maintenance_mode`) sigue funcionando y manda si está prendido. La pantalla de mantenimiento muestra un **contador grande `HH:MM:SS`** (`countdown_text`/`end_ts` en `schedule_status`, JS que actualiza cada segundo y recarga al llegar a 0). No hay tarea del sistema: se evalúa en cada visita (`app/utils/maintenance.py`).
- **Código de ejemplo del descuento (11-dic-2026, `8353465`):** debajo de la casilla **CÓDIGO DESCUENTO (OPCIONAL)** de la tienda se muestra **“Código de ejemplo: 3SRECARGAS”** con un botón **Usar** que lo rellena y lo aplica (3%). La fila quedó a **6 px** del campo (antes ~40 px) y el código tiene un **brillo neón rojo pulsante** (`@keyframes nx-discount-code-pulse`, 2.2 s), desactivado con `prefers-reduced-motion`. El código sale de `data-code` en `app/templates/index.html` y el botón vive en `main.js` (`#useExampleDiscountBtn`); si el dueño cambia el código de ejemplo, actualizar ese `data-code`. El descuento `3SRECARGAS` (3%) sigue activo en la base.
- **Referencias (11-dic-2026):** el mínimo bajó de 6 a **5** en la validación de Pabilo, el pago restante, las etiquetas de referencia repetida, el lector de comprobantes y el soporte. **Los ceros de la izquierda cuentan para ese mínimo**; si quedan menos cifras útiles, Bancamiga busca el pago por el final de 6 en la lista (ej. `000001694` → `173756001694`). Para referencias de 6+ se sigue probando también su final de 6. **Binance Pay (código auto de 6) y Google Authenticator (6) no cambian.**
- **Free Fire (10-dic-2026):** los **11 paquetes activos de diamantes** quedaron con **Revendedores como proveedor principal y sin respaldo**; Central One salió de su plan. Las 3 órdenes que ya estaban pendientes con Central One pueden terminar con él y caer a Revendedores si falla de forma definitiva; además su detalle ofrece **Aprobar con Revendedores (respaldo)** como salida de emergencia. El mapeo de Central One queda en la base **solo como histórico** para esas órdenes, no se usa para pedidos nuevos. El interruptor global de respaldo sigue apagado.
- **Costos FF (10-dic-2026):** actualizados a los precios de Revendedores (subieron ~12,5%; el 572💎 pasó de 3.2108 a 3.5165). Las ventas anteriores conservan el costo viejo en `orders.cost_usd`; solo cambia el costo de las ventas nuevas. Respaldo de base antes de este cambio: `backups-deploy/db-20261210-143702.dump`.
- **Seguridad 18-nov (desplegado):** límites **3/min y 30/h** por IP; **Google Authenticator** para el admin (el dueño debe configurarlo en su primer login); 3 intentos de clave y luego 1/5 min; 10 fallos → IP 24 h; **5 rechazadas/24 h → IP 24 h solo para comprar** (soporte sigue abierto, con interruptor en Admin → Seguridad); IP/user-agent en órdenes; correos de proveedores reconocidos; fail2ban opcional con jail desactivado. `qrcode==8.2` instalado y agregado a `requirements.migracion.txt`. Columnas nuevas: `orders.client_ip`, `orders.user_agent`, `orders.rejected_at`; TOTP en `admin_users`; tablas `ip_order_blocks` y `admin_login_attempts`; índice `ix_orders_client_ip_status`.
- **Incidente 18-nov (juego apagado que seguía vendiendo):** Roblox estaba `is_active=False`, pero 6 de sus 7 paquetes seguían activos y `/checkout/<id>` solo miraba `Package.is_active`; el atacante entró por enlace directo. Corregido en `2fc43d1`: `get_purchase_block_reason` ahora exige que **el juego** esté activo. Se bloquearon 24 h la IP `185.244.149.103` (visible en Admin → Seguridad). Órdenes completadas del ataque para revisar con Pabilo: `573457055827` (Roblox, código ya entregado) y `910538630268` (Free Fire); también hay una rechazada y una pendiente de la misma IP. Otros juegos apagados con paquetes activos (TikTok, Telegram, Discord Nitro, PlayStation, Xbox) ya quedan bloqueados por el mismo fix. **Las 3 órdenes completadas con la imagen de 1×1 px (70 bytes) fueron `483653954206`, `573457055827` y `910538630268`; las otras 43 con esa imagen quedaron rechazadas.**
- **Códigos cifrados (18-nov, `3d3ddac`):** `Pin.code` (stock) y `Order.pin_delivered` (códigos entregados, incluidos Central One) se guardan con Fernet (`enc: v1`). La clave se deriva de `SECRET_KEY`; **no cambiar `SECRET_KEY` ni `CODE_ENCRYPTION_KEY` después de cifrar** o los códigos viejos no se podrán leer. Al cliente solo se le muestra el código real si **el juego y el paquete están activos**; si el juego está apagado ve “código cifrado” y no puede canjearlo. El admin los ve descifrados en **Stock PINs** o en el detalle de la orden escribiendo el **código de 6 dígitos de Google Authenticator** (sesión de 15 min). Para cifrar códigos viejos: `DISABLE_SCHEDULER=1 venv/bin/python scripts/encrypt_codes.py` (idempotente). Los códigos de regalo (`GiftCode`) no están cifrados en esta tanda.
- **Central One (incluido en `5ea3a90`):** distingue una recarga directa (`requires_target`) de un código de tarjeta, así no deja 23 órdenes esperando al admin. Prueba local `test_co_direct_topup.py` 11/11. **Ojo:** no volver a mezclarlo sin querer en commits de otros temas; ya está desplegado.
- **Verificación de ID de Free Fire:** `ff_verify_enabled = 1` (ENCENDIDA) al 15-nov. No la apagues ni la enciendas sin que él lo pida.
- **Binance:** método activo; verificación por referencia con ID completo y ventana de 48 h antes de la orden. En el `.env` del servidor se comentó `BINANCE_PROXY` el 15-nov porque el proxy estaba muerto; Binance va directo. En el `.env` local la variable todavía aparece: si pruebas Binance local y falla por proxy, coméntala también.
- **Asistente de IA de soporte:** construido y con frenos de gasto, pero **APAGADO** en producción (sin proveedor/instrucciones activas). No lo enciendas sin que él lo pida.
- **Clave del admin:** cambiada el 15-nov (16 caracteres generados en el servidor, entregados en el chat). No está guardada en ningún archivo; no la inventes ni la repitas.
- **Meta Pixel:** dos IDs activos (`1893616271596771` y `1480049273980368`) en páginas públicas. Solo PageView; el evento Purchase **no** está implementado (se le ofreció y no respondió).
- **17/18-nov-2026 (DEPLOYED `5ea3a90`):** acciones masivas en Admin → Órdenes: seleccionar varias pendientes y aprobar (máx. 10 por lote) o rechazar (hasta 50) con un motivo común. La selección no se pierde con el polling y pausa el auto-refresco de 45 s. Ver §7 y §9.

---

## 5. Servidor local (Windows)

Comando real del dueño (ya autorizado en `.claude/settings.local.json`):

```powershell
cd C:\Users\reals\Desktop\3srecargas
.\venv\Scripts\python.exe -c "from app import create_app; create_app().run(debug=True, host='0.0.0.0', port=5001)"
```

- **Puerto 5001.** El 5000 es **3sRevendedores**, otro proyecto: nunca lo mates ni lo reutilices.
- `run.py`, `start_server.bat` e `iniciar_dev.bat` dicen 5000: están viejos; el dueño usa 5001.
- El dueño también entra desde el celular por la IP LAN de la PC en `:5001`.
- Cambios de Python: el reloader reinicia solo. Cambios de plantilla/CSS: hard refresh (`Ctrl+Shift+R`) o cerrar/reabrir la pestaña; el `static_v` cachea por proceso y a veces requiere reiniciar.
- La base local es la real de desarrollo (`data/app.db`) y los uploads son reales. No dejes datos de prueba.

---

## 6. Despliegue al VPS

**Nunca editar código directamente en el servidor.** Flujo: editar local → probar → commit → push → copiar → migrar si hace falta → reiniciar → verificar.

### Receta que funcionó (reconstruir si el scratchpad ya no está)

1. **Comprobar que el servidor está igual al commit anterior** (hashes por archivo, ignorando CRLF). Si hay diferencias reales, investigar antes de copiar.
2. **Respaldar** en `/home/apps/web-c-3srecargas/backups-deploy/`:
   - Base: `pg_dump "$DB" -Fc` → `db-AAAA-MM-DD-HHMM.dump`
   - Código: tar.gz sin `venv`, sin `uploads`, sin `.gunicorn` y sin `.env.bak-emergencia` → `code-AAAA-MM-DD-HHMM.tgz`
3. **Copiar solo los archivos cambiados** desde el commit (por `git show` o `scp`), a una carpeta staging, y verificar `sha256sum -c`. No usar `git archive` a través del tar de Windows: alteró archivos en el pasado.
4. **Migrar** si hay tablas/columnas nuevas: ejecutar **una sola vez** `create_app()` en el servidor **antes** de reiniciar (evita carreras entre los 3 workers de gunicorn). Las columnas nuevas suelen crearse con las funciones `_ensure_*`; las tablas nuevas con `db.create_all()`.
5. **Aplicar** con `rsync -a staging/app/ app/` (**sin `--delete`**) y ajustar dueño.
6. **Reiniciar:** `sudo -n systemctl restart web-c-3srecargas.service`.
7. **Verificar:**
   - `systemctl is-active` → active.
   - Páginas públicas y admin → 200.
   - Rutas nuevas sin sesión → 302 al login.
   - `sudo -n journalctl -u web-c-3srecargas.service` → 0 tracebacks. Los errores `[BS] API error: USER ID não existe` son IDs inválidos de clientes, no fallos del deploy.
   - Comparar hashes de los archivos desplegados con el commit.
8. **Rollback:** descomprimir el `code-*.tgz` en la app y reiniciar. Los cambios de base son aditivos.

### Notas de despliegue

- El servidor es **compartido con otros proyectos**. Toca solo `/home/apps/web-c-3srecargas`.
- El usuario de la app solo puede `sudo -n systemctl restart|start|stop web-c-3srecargas.service` y `sudo -n journalctl -u ...` (no `status --no-pager`).
- nginx ya sobrescribe `X-Forwarded-For $remote_addr` y restaura la IP real de Cloudflare; los topes por IP funcionan.
- `uploads/` es sagrado: nunca `rsync --delete`.
- CRLF: el repo usa LF y el servidor puede tener CRLF. Un hash distinto por saltos de línea **no** es un cambio real; compara con `tr -d '\r'`.
- Git: Eliot a veces commitea/pushea directo a `origin/main` y copia a mano al servidor. Antes de pushear: `git fetch`, `git rev-list --left-right --count origin/main...HEAD`, y si hay commits de Eliot, fusionar primero.
- Si el dueño dice “sube todo”, se sube **git + web**, aunque él solo mencione una. Es la rutina confirmada.

---

## 7. Mapa funcional del código

### Rutas (blueprints en `app/routes/`)

| Archivo | Área |
|---|---|
| `main.py` | Tienda, `/api/games`, `/api/packages`, rankings, notificaciones, validación de cupones |
| `checkout.py` | Compra en 2 pasos, verificación de pago, completar pago, correos, puntos |
| `admin.py` | Panel admin: juegos, paquetes, órdenes, pagos, usuarios, settings, soporte, minis, estadísticas |
| `auth.py` | Login por ID (sin contraseña), cuentas, registro, Google, admin |
| `profiles.py` | Perfiles públicos `/u/<usuario>`, editor, Top, Mi red |
| `points_shop.py` | Tienda de puntos de cuentas `/tiendapuntos` |
| `admin_points_shop.py` | Admin de la tienda de puntos |
| `minis.py` | Panel de creadores (“Código de creador”) y retiros |
| `support.py` | Chat del cliente |
| `admin_support.py` | Bandeja y chat del admin, respuestas rápidas, asistente IA |
| `promos.py` | Sorteo, Adivina, Hordas, Recarga acumulada, Torneos, API de promo |
| `admin_hordas.py` | Admin de Hordas por cuenta |
| `admin_tournaments.py` | Admin de torneos |
| `redeem.py` | Canje de códigos/PINs |
| `verify.py` | Verificación de ID de jugador (Revendedores, Blood Strike, Free Fire) |
| `affiliates.py` | Cupones y afiliados |
| `revendedores_webhook.py` | Webhook del proveedor |

### Utilidades clave (`app/utils/`)

- **Pagos:** `payment_verification.py` (Pabilo/banco), `binance_reference.py`, `binance_pay.py`, `payment_flags.py`, `order_states.py`, `receipt_check.py`, `reference_extraction.py`.
- **Órdenes/proveedores:** `order_processing.py`, `central_one.py`, `order_pause.py`, `order_refunds.py`, `package_costs.py`, `order_scheduler.py`, `availability.py`.
- **Cuentas/perfiles:** `auth_accounts.py`, `profiles.py`, `profile_social.py`, `profile_xp.py`, `profile_frames.py`, `profile_shop.py`, `ranking_boards.py`, `account_points.py`, `points.py`, `points_shop.py`, `official_profile.py`, `google_login.py`, `google_link.py`.
- **Soporte:** `support.py`, `support_bot.py`, `support_ai.py`, `site_notifications.py`, `notifications.py`, `push_notifications.py`.
- **Juegos:** `hordas.py`, `promos.py`, `minigames.py`, `tournaments.py`.
- **Contenido/UI:** `package_sections.py`, `player_field.py`, `zone_rules.py`, `page_bg.py`, `banner_lite.py`, `image_optimize.py`, `web_perf.py`, `ip_geo.py` (país/ciudad/proveedor de la IP), `prize_labels.py` (tipo de canje/premio).
- **Seguridad:** `upload_guard.py`, `contact_filter.py`, `locks.py`, `order_access.py`, `totp.py` (Google Authenticator), `admin_login_guard.py` (3 intentos + 1/5 min), `order_blocks.py` (strikes por IP), `email_domains.py` (correos permitidos), `code_crypto.py` (códigos cifrados).
- **Creadores:** `mini_influencers.py`.

### Modelos principales (`app/models.py`)

`Game`, `Service`, `Package`, `Order`, `PaymentMethod`, `Setting`, `User`, `UserProfile`, `PlayerPoints`, `AccountPoints`, `RankingBoard`, `RankingArchive`, `SupportChat`, `SupportMessage`, `SupportTag`, `SupportQuickReply`, `Affiliate`, `AffiliateWithdrawal`, `MiniRank`, `MiniNotification`, `Tournament*`, `PromoHorde*`, `HordeAccount*`, `PointsShopItem`, `PointsShopOrder`, `UserShopItem`, `OrderRefund`, `UserGoogleLink`.

### Funcionalidades vivas (mapa rápido)

- **Tienda:** juegos, paquetes por secciones (Moneda/Pases/Tarjetas + apartados propios), precios USD/Bs, tasa, cupones, afiliados, aviso de pago, tutorial, banner, dock, modo liviano, PWA, Meta Pixel.
- **Checkout:** pago primero, orden después; comprobante con IA; referencia manual; pago incompleto → completar restante; pago ya usado/repetido; pausa; rechazo con motivo; devolución; forzar aprobación; cambio de paquete antes de aprobar.
- **Proveedores:** Revendedores (principal) + Central One (respaldo por paquete). Respaldo automático solo si el principal confirma que no entregó nada. Central One entrega recargas directas o códigos según `requires_target`.
- **Cuentas:** cuentas independientes de los IDs; el ID conserva su historial; la cuenta acumula sus compras (`Order.account_user_id`). Entrada por ID sigue sin contraseña y es solo lectura.
- **Perfiles:** públicos estilo Discord, 5 imágenes propias máximo, marcos/fondos/fotos, niveles numéricos, reputación, insignias, Top, Mi red, privacidad estricta (sin IDs, compras, juegos, redes ni comentarios).
- **Puntos:** puntos por ID (ruleta/canje) y bolsa de cuenta (tienda `/tiendapuntos`; recargas, marcos, fondos, fotos, ruleta, nivel/reputación). Puntos de compra del Top = `round(USD × 50)`.
- **Soporte:** chat en vivo, bandeja admin, compra dentro del chat, comprobante leído por Gemini, etiquetas, respuestas rápidas, campana, IA con límites (apagada).
- **Creadores:** antes “minis”; ahora solo código de creador y escalera de rangos con bonos automáticos al saldo; retiros con datos de cobro y comprobante.
- **Juegos:** Hordas de Diamantes por cuenta (recompensas en puntos, aprobación manual), Sorteo Diario, Adivina el Número, Recarga Acumulada, Ruleta, Torneos con salas y premios automáticos.
- **Admin:** dashboard, órdenes (con selección múltiple y acciones masivas: aprobar máx. 10 / rechazar hasta 50, solo pendientes), ediciones, dinámicas, ranking editable, creadores, soporte, estadísticas, configuración, mantenimiento (manual y programado por fecha/hora de Venezuela).

---

## 8. Reglas fijas del dueño (no renegociar sin que él lo pida)

1. **No tocar 3sticket ni ningún otro proyecto.** Si un pantallazo no coincide con este código, preguntar de qué proyecto es. Nunca buscar ni modificar los otros proyectos desde aquí.
2. **Los ceros de una referencia cuentan.** Se toman los últimos 6 caracteres (o todos si la referencia tiene 5); mínimo **5**; solo se rechaza una referencia totalmente en ceros. No importar reglas de 3sticket.
3. **Al cliente rechazado se le muestra SOLO `orders.reject_reason`.** Nunca `orders.notes` (contiene Pabilo, proveedores y costos internos).
4. **Perfil público:** prohibido mostrar redes, links, comentarios, IDs de jugador, compras, cantidad de órdenes o juegos. Enmascarar correos, teléfonos, @handles y números de 6+ dígitos.
5. **La entrada por ID sin contraseña se queda.** Es solo lectura. No proponer contraseñas/códigos para ver el historial por ID.
6. **Web mobile-first.** En PC, las páginas de cliente se ven como un celular (columna angosta); el admin es la excepción.
7. **Controles importantes arriba**, junto al estado/título, visibles sin scroll. Si dice “no lo veo”, revisar su captura antes de culpar a la caché.
8. **No rehacer la fila de juegos “5+ / Ver más”.** La rechazó expresamente. Si vuelve a pedirla, pedir su dibujo y probar 390/800/1280 px.
9. **No encender/apagar la verificación de ID de Free Fire** sin que lo pida. Él la controla desde Admin → Configuración.
10. **No restaurar el respaldo de Central One** que él quitó a propósito (31-oct, mantenimiento). Si Central One vuelve a fallar, preguntar antes de tocar mapeos.
11. **No sobrescribir precios ni costos** que él editó en el admin. Los scripts de imágenes solo deben tocar la columna `image`.
12. **No mostrar datos de pago ni instrucciones internas al cliente** en la página de la orden.
13. **No meter `central_one.py` en commits de otros temas.** Es un cambio de otra sesión.
14. **No guardar contraseñas** en memoria, AGENTS.md ni git. La del admin vive en el `.env` del servidor.
15. **No correr auditorías/agentes** hasta que diga “terminamos” o lo pida.
16. **No mezclar “prueba” con producción:** los tests no deben escribir en `data/app.db` real ni en la base de producción.
17. **Acciones masivas de órdenes:** solo aplican a órdenes `pending`; una completada/devuelta/rechazada se omite. Aprobar va en lotes de máximo 10 (cada aprobación puede consultar al proveedor); rechazar hasta 50. No quitar esas validaciones del servidor aunque el JS se vea bien.
18. **Crear órdenes:** máximo **3 por minuto y 30 por hora por IP** (`ORDERS_PER_IP_PER_MINUTE` / `ORDERS_PER_IP_PER_HOUR` en `routes/checkout.py`). No subirlos sin que él lo pida. El tope se cuenta al confirmar la orden, después de validar correo/zona/ID.
19. **Admin con Google Authenticator:** si `totp_enabled` está activo, **siempre** se pide el código; `ADMIN_TOTP_REQUIRED=0` solo evita la inscripción obligatoria. No borrar `totp_secret`, `totp_recovery_hashes` ni el sello `admin_2fa_at` de la sesión. Teléfono perdido: `scripts/reset_admin_totp.py` en el servidor. El panel (incluidos soporte, torneos, hordas y puntos) queda cerrado hasta configurarlo.
20. **Correos de clientes:** solo proveedores reconocidos (Gmail, Outlook/Hotmail, Yahoo, iCloud, etc.) y los dominios que el admin agregue en **Admin → Seguridad**. `example.com`, los de prueba y los temporales **nunca** se aceptan, ni siquiera agregándolos. Aplica a compras y canje de códigos.
21. **Strikes por IP:** **5 órdenes rechazadas en 24 h** bloquean esa IP **24 h solo para crear órdenes**; navegar, ver órdenes y soporte siguen abiertos. Se cuenta por `orders.rejected_at` (no por `updated_at`) y solo órdenes con `client_ip`. Se libera o se apaga en **Admin → Seguridad**. No bloquear el canje de códigos de regalo.
22. **IP y user-agent:** se guardan en cada orden nueva (`orders.client_ip`, `orders.user_agent`) y solo los ve el admin en el detalle. No mostrarlos al cliente ni meterlos en correos.
23. **fail2ban:** el jail viene **desactivado** y es una capa extra; la app ya bloquea sola. Activarlo requiere root, el ID de zona y un token de Cloudflare con permiso de Firewall/WAF. Validar con `fail2ban-client -t` antes de reiniciar; no tumbar los jails de SSH.
24. **Juego apagado = paquetes cerrados:** `get_purchase_block_reason` debe exigir `package.game.is_active`, no solo `package.is_active`. El enlace directo `/checkout/<id>` no puede vender un juego que el dueño apagó. Si se agrega otra puerta de compra, debe usar la misma regla.
25. **Códigos cifrados:** `Pin.code` y `Order.pin_delivered` se guardan con `encrypt_code` (`enc:v1:`). Al cliente **solo** se le muestra el código real si el juego y el paquete están activos (`customer_code_for_order`); si el juego está apagado se le avisa que está cifrado. No imprimir códigos en logs, notas internas ni respuestas JSON. **No cambiar `SECRET_KEY` ni `CODE_ENCRYPTION_KEY` después de cifrar** (los códigos viejos quedarían ilegibles). Los códigos de regalo (`GiftCode`) son otro flujo y no están cifrados.
26. **Ver códigos en el admin:** el stock y el detalle de la orden muestran `••••••••` hasta que el admin escribe el **código de 6 dígitos de Google Authenticator** en `/admin/codes/unlock` (sesión de 15 min). No agregar una forma de verlos sin ese paso. Los códigos nuevos del stock se cifran al cargarlos; los viejos se cifran una vez con `scripts/encrypt_codes.py`.
27. **Etiqueta de canjes y ubicación de IP:** la referencia de una orden de premio se muestra con `order_prize_label` (juego, código de regalo/lote, puntos, ruleta, torneo, ranking, Hordas, sorteo o adivina). La IP se muestra con `ip_geo` (país/ciudad/proveedor) en la lista, el detalle y las IPs bloqueadas; es orientativa, no una prueba.
28. **Canje de códigos regalo:** un mismo ID en el mismo juego puede canjear **1 código cada 30 minutos** (`player_redeem_cooldown_seconds`); si intenta antes, el aviso dice cuántos minutos faltan. La identidad se compara canónica: alias/mayúsculas/puntos de Gmail, ceros numéricos y mayúsculas en tarjetas/texto cuentan como el mismo ID. Hay un lock por ID para que dos peticiones a la vez no salten el límite. En juegos que piden ID de jugador se exige verificador real (Free Fire/Blood Strike); si el juego no tiene verificador, no se canjea. Los productos de correo validan el correo. Si el juego o el paquete están apagados, el canje se rechaza. Los códigos nuevos empiezan con `3S-`; los viejos siguen válidos. El aviso de “código ya usado” muestra el nick y el ID del que lo canjeó (correo enmascarado) como prueba social; es decisión del dueño, no quitarlo.
29. **API del live:** `GET /api/sorteo/codigo?codigo=...` exige `Authorization: Bearer <LIVE_CODE_API_KEY>`; devuelve `canjeado`, `canjeado_por`, `fecha` (hora de Venezuela `-04:00`), `juego` y `existe`. Es **un código por consulta**, no la lista completa. La clave vive solo en el `.env` del servidor (`LIVE_CODE_API_KEY`) y no se comparte ni se commitea. Tiene límite de 120 consultas/min por IP.
30. **Verificación de ID caída = compra permitida:** si `require_verified_player` devuelve `error` (timeout, 5xx o verificador caído), el checkout **no se bloquea**: la orden se crea y lleva la nota interna `Verificación de ID no disponible al crear la orden...` para que el admin revise el ID antes de entregar. Si devuelve `not_found` (el verificador respondió que el ID no existe), la compra **sí** se rechaza. El canje de códigos de regalo sigue estricto: con `error` no se canjea ni se gasta el código. Blood Strike distingue caída (`VerifierUnavailable` → 502) de ID inexistente (código 201/404 → 404). No cambiar esta regla sin pedido del dueño.
31. **Cambiar contraseñas de clientes:** vive en **Admin → Cambiar contraseñas** (`/admin/cuentas/claves`) y exige un **código nuevo de Google Authenticator** aparte del login; la marca `admin_account_passwords_unlocked_at` dura **15 minutos** y se borra al cerrar sesión o entrar al perfil oficial. La ruta vieja `/admin/cuentas/<id>/clave` y la ficha de la cuenta usan el mismo candado. Solo se cambian cuentas `registered`; las de Google no tienen contraseña. La contraseña nueva se muestra **una sola vez** en la respuesta (nunca en sesión, URL ni logs) y se registra en el log sin la clave (`ADMIN_ACCOUNT_PASSWORD_RESET`). No quitar el candado ni permitir cambiar claves sin ese paso.
32. **Interruptor manual de proveedor de respaldo:** está arriba de **Admin → Juegos → Mapeo de proveedores** y guarda `Setting.provider_use_backup` (`/admin/providers/backup-switch`). Cuando está activo, las **órdenes nuevas** prueban primero el `backup_provider` de su paquete, pero **solo si ese respaldo tiene un mapeo activo y automático**; los paquetes sin respaldo siguen con su proveedor actual (decisión del dueño, 6-dic-2026). Las órdenes que ya empezaron respetan el proveedor guardado en su estado hasta terminar, para no entregar dos veces. No se puede activar si no hay ningún respaldo listo. Al guardar un mapeo, si se elige un proveedor de respaldo sin items se rechaza con aviso (antes se descartaba en silencio). No cambiar esta regla a “pausar todo” sin que el dueño lo pida.
33. **Aprobar una orden con el respaldo (emergencia):** en el detalle de una orden pendiente con respaldo configurado aparece `⚡ Aprobar con <proveedor> (respaldo)`. **Siempre** pide confirmar el aviso de que puede recargarse dos veces si el principal ya estaba procesando; el servidor exige `confirm_risk=1` (`/admin/orders/<id>/approve-backup`). Bloquea si ya hay una recarga confirmada, un código entregado o un PIN reservado; deja pasar los intentos en curso/dudosos (ese es el caso de uso). Deja nota `[Admin] Aprobación manual con el respaldo...` y **no vuelve solo al principal** si el respaldo falla. No quitar el aviso ni el bloqueo de entregas confirmadas.
34. **Bancamiga con Referencias:** el método **Bancamiga (0172)** se verifica con el servicio Referencias (`REFERENCIAS_BASE_URL`, por defecto `https://3srevendedores.uk`) usando la clave `referencias_api_key` de **Admin → Configuración → Verificación de Pagos** (o `REFERENCIAS_API_KEY`). La clave necesita **Verificar pagos + Ver pagos + Gestionar pagos**. No se le pide fecha al cliente: para referencias de 5 dígitos se prueban internamente los días alrededor de la orden y el día actual. Las referencias repetidas se resuelven por el **ID del pago** (`pago_id`) y el monto; si el pago se usó en otra plataforma, la nota y el panel del detalle dicen **en qué plataforma/API** se usó (`plataforma`, p. ej. 3sticket). El detalle tiene panel de pagos, en qué orden se usó cada uno y **asignar pago a mano** (`/admin/orders/<id>/bancamiga/...`). **Regla del monto (13-dic-2026, `b58c06c`):** Referencias siempre informa el monto; el sistema **siempre** lo compara con el precio de la orden usando la tolerancia del **1 %** (`PABILO_MIN_ACCEPTANCE_RATIO=0.99`). Si el pago no cubre el mínimo, **nunca** se aprueba ni se entrega: la orden queda `awaiting_payment_completion=True` y al cliente le aparece **“Completar pago”** por el faltante. Si la respuesta no trae monto, tampoco se aprueba (revisión manual). Un pago que ya cuenta en otra orden viva no se acepta. Esto aplica a `aprobado` y a `ya_aprobado`, y también al pago restante (que se suma a lo ya pagado y se vuelve a comparar con la tolerancia). No quitar estas validaciones aunque Referencias responda `ok`. **Cambio manual de referencia (15-dic-2026, `f0e2c5e`):** en el detalle de una orden Bancamiga hay un formulario **“Corregir referencia de Bancamiga”** (mínimo 5 dígitos; los ceros cuentan) y un botón **“Validar con la referencia actual”**. Al guardar una referencia distinta se actualiza `payment_reference`/`payment_reference_last5`, se borra `ai_extracted_reference` (para no seguir probando la leída por la IA) y se re-verifica en Referencias; si el pago no cubre, queda en “Completar pago” y no se entrega.

---

## 9. Pruebas: trampas conocidas

- **`config.py` hace `load_dotenv(override=True)`**: el `.env` del repo pisa cualquier `DATABASE_URL` que pases por entorno. Muchos tests con `create_app()` escriben en la base local real. Para regresiones, usa una **copia limpia sin `.env`** y `REPO_OVERRIDE` (el harness vivía en el scratchpad de la sesión, no en el repo).
- **SQLite en WAL:** una copia con `shutil.copy` puede perder lo reciente. Usa `sqlite3` con `backup()`.
- **Rate limits pegados:** `api_rate_limit_hits` guarda contadores (`complete_payment_%`, `hordas_%`, etc.). Si un test falla con “Demasiados intentos”, borra esas filas de la copia.
- **Puertos de Chrome/Node:** 5060 y 5061 están bloqueados; usa 509x.
- **`/api/packages` exige `X-Page-Day`**: sin header o con header vacío puede devolver “página vencida”. En curl, un header vacío se manda con `-H "X-Page-Day;"`.
- **CRLF:** comparaciones de hash dan falso negativo. Compara ignorando `\r`.
- **Tests de UI** abren Chrome real con CDP y capturas; no están en el repo. Si no existen, créelos en una carpeta temporal, no los commitees.
- **No dejes datos de prueba** en la base local: revisa y limpia después de un test que use `create_app()` real.
- **XSS:** en plantillas usa `|jsattr` dentro de `onclick/onsubmit`, `|safe_href` para links de usuarios/settings, y `textContent`/escape antes de `innerHTML`. `|tojson` solo en atributos entre comillas simples o `<script>`.
- **IDs hostiles:** `_reject_hostile_ids` bloquea comillas, `<>`, backticks, barras invertidas y controles en IDs. No lo desactives.
- **CSRF:** no hay tokens; la app se apoya en `SameSite=Lax`. No agregues formularios cross-site.
- **2FA del admin en pruebas:** el secreto TOTP vive en `admin_users.totp_secret` (no en la cookie). Genera el código con `app.utils.totp.generate_code(secret)` y usa `session_stamp_valid`/`stamp_session` para el sello `admin_2fa_at`. `qrcode[pil]==8.2` debe estar instalado; sin él el QR sale vacío pero la clave manual funciona.
- **Scripts de mantenimiento:** `scripts/reset_admin_totp.py` pone `DISABLE_SCHEDULER=1` para no quedarse con el liderazgo del scheduler. Si corres `create_app()` a mano en el servidor para migrar, usa también `DISABLE_SCHEDULER=1`.
- **Columnas/tablas nuevas de esta tanda:** `orders.rejected_at`, `orders.codes_hidden`, `orders.client_ip`, `orders.user_agent`, columnas TOTP en `admin_users`, tablas `ip_order_blocks`, `admin_login_attempts` e `ip_geolocations`, índice `ix_orders_client_ip_status (client_ip, status, rejected_at)`. La migración corre en `create_app()`; en producción hay que ejecutarla **una vez antes** de reiniciar.
- **Códigos cifrados en pruebas:** usa `encrypt_code`/`decrypt_code` y prueba `customer_code_for_order` con juego activo y apagado, `admin_code_for_order` con y sin `mark_codes_unlocked()`, y `scripts/encrypt_codes.py --dry-run`. Los tests deben usar una base temporal y nunca imprimir códigos. No cambies `SECRET_KEY`/`CODE_ENCRYPTION_KEY` en una base que ya tenga códigos cifrados.

---

## 10. Pendientes y propuestas NO construidas (al 17-nov-2026)

> Casi todas esperan una decisión o un “sí” del dueño. No las construyas por iniciativa propia.

1. **Central One:** el arreglo ya está desplegado en `5ea3a90`; no queda pendiente.
2. **Free Fire “No encontramos ese ID” al comprar:** diagnóstico hecho; propuesta de recordar la verificación en la sesión y tratar “200 sin ok” como reintento. **No construida.**
3. **Pedidos manuales → chat de soporte:** falta que él responda 4 preguntas (verificación previa, quién escribe el mensaje, texto/datos, si aplica a compras dentro del chat). **No construido.**
4. **Aviso de margen bajo en costos automáticos:** el costo ya se actualiza solo en Free Fire/Mobile Legends/Blood Strike; falta el aviso y el botón de aplicar precio. **No construido** (no eligió monto mínimo).
5. **“Paquete N no encontrado o inactivo”:** el proveedor se quedó sin saldo 2 veces; se destrabaron 21 y 37 órdenes a mano. Falta el cambio de código para tratarlo como temporal y que “Aprobar” reintente. **No construido** (espera su sí).
6. **Intrusos en salas de torneo:** la inscripción es segura; el hueco es que ID+clave salen a quien escriba un ID inscrito. Propuestas (1) registrar consultas por conexión y marcar, (2) llave por teléfono. **No construidas.**
7. **Rechazar + reutilizar pago = doble entrega:** 2 casos reales en 45 días. Propuestas de consultar al proveedor antes de rechazar / no liberar el pago. **No construidas.**
8. **“Pago ya usado” con los mismos últimos 6 dígitos:** Pabilo devuelve un solo pago por el final. Propuestas de mostrar la referencia completa del banco y el número de orden con enlace. **No construidas.**
9. **Código de descuento que desaparece antes de confirmar:** diagnóstico con 2 casos; propuesta de guardar el motivo del descarte/avisar si el total cambió. **No construida.**
10. **Avatar vestible:** idea de avatar por capas con ropa comprada con puntos; Hordas es vista desde arriba y necesita arte propio. **Nada construido**; espera decisiones y artista.
11. **Enmascarar mejor el ID en rankings públicos:** hoy muestra 4 caracteres + `****`; se propuso 2 letras. **Sin respuesta.**
12. **Evento Purchase del Meta Pixel:** solo hay PageView. **No implementado** (se le ofreció).
13. **Probar en su celular real** el arreglo de la fila de juegos (`touch-action`) y el modo liviano. **Pendiente de su prueba.**
14. **Código viejo de Hordas por ID:** dormido; se puede borrar cuando él confirme. Los 3 ganadores viejos de Blood Strike se pagaron a mano.
15. **Renombrar/borrar/reordenar apartados propios de paquetes:** no hay UI; para quitar uno hay que reasignar sus paquetes.
16. **Botón “Cambiar clave” en el admin:** no construido; hoy se cambia en el `.env` del servidor con script y reinicio.
17. **Optimizaciones de imágenes/Cloudflare:** ideas ofrecidas (redimensionar imágenes de paquetes, cachear solo uploads públicos). **No hechas.**
18. **Activar el jail de fail2ban:** los archivos están en `deploy/fail2ban/`, pero el jail viene **desactivado**. Para activarlo hace falta root, el ID de zona y un token de Cloudflare con permiso de Firewall/WAF. La app ya bloquea por sí sola; no es urgente.
19. **Revisar los correos permitidos después de unos días:** la lista incluye Gmail, Outlook/Hotmail, Yahoo, iCloud, Cantv y otros ISP; si un cliente legítimo con correo de empresa queda fuera, el dueño debe agregar el dominio en **Admin → Seguridad**. No abrir `example.com` ni temporales.
20. **PII pendiente de otra sesión:** `/redimir/historial` y `/order/pending-completion` muestran datos que conviene revisar, y quedaron huecos de validación de subidas. **No forman parte de esta tanda**; no mezclarlos sin pedido.
21. **Comprobar `orders.client_ip` tras el despliegue:** el nginx de 3srecargas restaura la IP real desde Cloudflare (`CF-Connecting-IP`) y manda `X-Forwarded-For $remote_addr`, así que debería guardar la IP del cliente y no la de Cloudflare. Si aparecen rangos `172.6x/172.7x`, revisar nginx antes de confiar en los strikes.

---

## 11. Historia condensada (para no repetir errores)

### Sep 2026 — base y primer gran bloque
- Reorganización del admin (Ediciones, Dinámicas, Afiliados), mapeo de proveedor con cantidades, canje directo de puntos, completar pago restante, notas en órdenes, forzar aprobación.
- Chat de soporte: bandeja en vivo, compra dentro del chat, comprobante con Gemini, 24 h, PWA, campana, rediseño cristal.
- Programa de minis: registro, rangos, retiros, notificaciones, reglas.
- Creación de **Hordas de Diamantes** (canvas, repeticiones, ranking semanal, antichéat).
- Auditoría de seguridad inicial: XSS en atributos, `safe_href`, límites, uploads.

### Oct 2026 — cuentas, perfiles, torneos, auditorías y despliegues
- 12-oct: primer despliegue propio al VPS (`505c78c`); se abandona el “link para Eliot” como única vía.
- Perfiles públicos, cuentas independientes de IDs, niveles numéricos, rankings editables, Top, marcos, fondos.
- Torneos con salas, cuenta regresiva, verificación obligatoria y premios automáticos.
- Auditorías de seguridad y rendimiento; modo liviano; mobile-first; arreglos de velocidad.
- 15-18 oct: perfil oficial `3srecargas`, secciones de paquetes, tipos de campo, Binance por referencia, pausa de órdenes, zona obligatoria, etiquetas rojas de pago, interruptor de verificación FF.
- 19-oct: Hordas por cuenta; 21-oct: se quitan los videos pagos de minis y pasan a “Código de creador”.

### Nov 2026 — costos, rangos, Google, devoluciones, incidentes
- 2-nov: costos automáticos de paquetes (FF/ML/BS) y rangos de creadores automáticos (`3995809`, `ac948c4`).
- 6-nov: botón de devolución, anuncio de paquete en descuento, Google vincular cuentas, Meta Pixel nuevo (`ec71edb`, `a80b0fd`).
- 12-nov: Zone ID de Mobile Legends solo 4 dígitos (`d504ce1`).
- 15-nov: cambio de clave del admin que cierra todas las sesiones (`4efff28`), rechazo muestra solo el motivo (`944d275`), Central One directo diagnosticado, Binance sin proxy.
- 16-nov: retiros de creadores como tarjetas con comprobante y copiar correo (`ac6c525`).
- 17/18-nov: acciones masivas de aprobar/rechazar órdenes (`e84f4cb`), arreglo de recargas directas de Central One (`0e25f04`) y contexto operativo (`5ea3a90`), desplegados juntos.

---

## 12. Dónde está el contexto completo

- **Historiales crudos:** `C:\Users\reals\.claude\projects\c--Users-reals-Desktop-3srecargas\*.jsonl` (dos sesiones: `406e2eed...` sep-nov, `8dc40084...` nov).
- **Memoria curada (leer primero):** `C:\Users\reals\.claude\projects\c--Users-reals-Desktop-3srecargas\memory\`
  - `MEMORY.md`: índice de las 71 notas.
  - `user_profile.md`: cómo es el dueño.
  - `feedback_end_of_session.md`: rutina de commit/deploy.
  - `reference_local_server.md`: servidor 5001.
  - `reference_eliot_link.md`: formato del link.
  - `project_*.md`: una nota por función/incidente.
- **Docs del repo:** `README.md` (muy largo, funcional), `CLAUDE.md` (guía de Eliot; ojo con los datos viejos de SSH).
- **Este archivo** es el resumen operativo para OpenCode. Si una nota de memoria y este archivo difieren, gana la nota más reciente **y** el código.

---

## 13. Primeros pasos en una sesión nueva

1. `git status`, `git log --oneline -5`, `git branch -vv`; confirma rama y si hay cambios sin commitear.
2. Lee `AGENTS.md` (este archivo) y, según el tema, la nota de memoria correspondiente.
3. Si el pedido es visual, pide/mira la captura; no rediseñes de más.
4. Si hay que probar, levanta el server en 5001 y usa una copia de la base para tests.
5. Si hay que desplegar, sigue §6 y verifica de verdad.
6. Si hay algo ambiguo o de otro proyecto, **pregunta antes de tocar**.
