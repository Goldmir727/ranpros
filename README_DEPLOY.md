# RanProS — Kit de despliegue en VM Windows (dentro de VPS Ubuntu)

## ⚠️ Advertencia de seguridad

Este VPS es de otra persona y está en Linux Ubuntu. El dueño del host tiene **root** y puede acceder al disco, memoria y red de la VM. **No operes con dinero real** en este entorno hasta que evalúes ese riesgo.

El proyecto RanProS es **Windows-only**: `MetaTrader5` y el terminal MT5 solo corren en Windows. Por eso se despliega dentro de una **VM Windows** sobre el Ubuntu host.

---

## Requisitos previos (en el host Ubuntu, con permiso del dueño)

1. **Permiso explícito** del dueño del VPS para crear y ejecutar una VM Windows 24/7.
2. **No tocar otros proyectos** que ya estén en el VPS.
3. Recursos mínimos para la VM:
   - CPU: 2 vCPUs (recomendado 4)
   - RAM: 4 GB (recomendado 8 GB)
   - Disco: 60 GB SSD (recomendado 100 GB)
   - SO: Windows 10/11 o Windows Server 2022

---

## Paso 1: Crear la VM Windows (en el host Ubuntu)

```bash
# Instalar VirtualBox (o VMware Workstation Player)
sudo apt update
sudo apt install virtualbox virtualbox-ext-pack

# Crear la VM con Windows 10/11, instalar Guest Additions
# Configurar red (NAT o IP fija) y compartir carpeta si se desea
```

---

## Paso 2: Dentro de la VM Windows

### 2.1. Sistema base
- Actualizar Windows.
- Configurar zona horaria a **UTC** (los logs y `allowed_hours_utc` asumen UTC).
- Desactivar suspensión, hibernación y apagado de pantalla.
- Configurar **inicio de sesión automático** (AutoLogon) para que la VM arranque sola tras reinicio del host.

### 2.2. Entorno Python

```powershell
# Clonar el repositorio (necesitarás PAT o deploy key si el repo es privado)
git clone https://github.com/Goldmir727/ranpros.git
cd ranpros

# Crear entorno virtual e instalar dependencias fijadas
python -m venv env
.\env\Scripts\Activate.ps1
pip install --upgrade pip
pip install -r requirements.lock.txt
```

### 2.3. MetaTrader 5
- Instalar terminal MT5 (Deriv).
- Iniciar sesión con cuenta demo `6415180`, servidor `Deriv-Demo`.
- Activar **Algo Trading** (botón en la barra superior del terminal).
- Añadir símbolos a Market Watch: `Boom 500 Index`, `Boom 1000 Index`, `Crash 500 Index`, `Crash 1000 Index`.
- Verificar en PowerShell:
  ```powershell
  .\env\Scripts\python.exe -c "import MetaTrader5 as mt5; mt5.initialize(); t=mt5.terminal_info(); a=mt5.account_info(); print(t.trade_allowed, a.trade_allowed); mt5.shutdown()"
  ```
  Debe imprimir `True True`.

### 2.4. Datos del modelo (sin credenciales)
- Copiar `data/radar.db` (backup consistente, ~257 MB) + `causal_logistic_v1.json` + `offline_validation_report.json`.
- Estos archivos **no están en git** (están en `.gitignore`). Copiarlos aparte, por ejemplo mediante USB, cifrado o canal privado.
- Nunca copiar `.env` con credenciales reales desde otra máquina sin cifrar.

### 2.5. Credenciales (`.env`)
Crear `.env` en la raíz del proyecto (no subir al repo):

```
# Copiar de .env.example y rellenar
MT5_LOGIN=6415180
MT5_PASSWORD=tu_contraseña_demo

EMAIL_USER=tu_correo@gmail.com
EMAIL_PASSWORD=contraseña_de_aplicacion_rotada
EMAIL_FROM=tu_correo@gmail.com
EMAIL_TO=destinatario@gmail.com

TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_IDS=
```

- `EMAIL_PASSWORD`: usa una **contraseña de aplicación de Gmail**, no la contraseña de login. Ya rotada.
- `.env` está en `.gitignore`; no se sube al repo.

### 2.6. Arranque automático

**Opción A: Task Scheduler (recomendado para inicio de sesión)**
1. Abrir "Programador de tareas" → "Crear tarea básica".
2. Desencadenador: "Al iniciar sesión".
3. Acción: Iniciar programa `.\env\Scripts\python.exe`, argumentos `-u main.py`, iniciar en `C:\ruta\al\repo\RanProS`.
4. Configurar para ejecutar con el usuario de AutoLogon.

**Opción B: NSSM (servicio de Windows, más robusto)**
- Instalar NSSM y registrar `main.py` como servicio.
- ⚠️ Nota: la UI usa `msvcrt`/`input()`. Como servicio sin consola puede bloquearse al pedir confirmación. Solo usar NSSM si se desactiva `require_confirmation` o se usa auto-trade.

### 2.7. Modo de operación

En `config/settings.yaml`:
```yaml
execution:
  require_confirmation: true   # deja true si hay alguien por RDP
```

- **Con RDP:** deja `true`, confirma cada señal con `(s/N)`.
- **Sin RDP (24/7 desatendido):** usa la tecla `a` dentro de la consola de `main.py` para activar auto-trade (doble pulsación, solo MEDIUM/HIGH). O pon `require_confirmation: false` bajo tu propio riesgo.
- **Recordatorio:** al reiniciar la VM, vuelve al modo manual del `settings.yaml`.

---

## Paso 3: Verificación tras el despliegue

```powershell
.\env\Scripts\Activate.ps1
.\env\Scripts\python.exe -u main.py
```

Debes ver en los logs:
- `Logged in to Deriv-Demo`
- `Modelo causal cargado` o similar
- `System ready. Monitoring synthetic indices...`
- `trade_allowed=True`

Verificar que no hay posiciones ni órdenes abiertas inesperadas:
```powershell
.\env\Scripts\python.exe -c "import MetaTrader5 as mt5; mt5.initialize(); print('positions', mt5.positions_total(), '| orders', mt5.orders_total()); mt5.shutdown()"
```

---

## Paso 4: Backup y mantenimiento

- **Backup diario de `data/radar.db`** (consistente: usar `sqlite3 "data/radar.db" ".backup data/backups/radar_YYYYMMDD.db"` o copiar con la aplicación detenida).
- **Snapshot de la VM** antes de cambios mayores.
- **Rotar logs** en `logs/` periódicamente.
- Revisar `logs/radar.log` para errores `10030` (filling mode) o `10016` (invalid stops).

---

## Archivos del kit

| Archivo | Propósito |
|---|---|
| `requirements.lock.txt` | Versiones fijas de Python (no mínimos) |
| `.env.example` | Plantilla de credenciales para rellenar en el VPS |
| `scripts/start_radar.bat` | Arranque del bot en Windows (CMD) |
| `scripts/start_radar.ps1` | Arranque del bot en Windows (PowerShell) |
| `scripts/backup_radar.bat` | Backup consistente de `radar.db` |
| `README_DEPLOY.md` | Este documento |

---

## Qué NO hacer en este VPS (máquina ajena)

- ❌ No dejar credenciales de cuenta real (solo demo).
- ❌ No confiar en que el dueño del host no acceda a la VM.
- ❌ No instalar software sin permiso explícito.
- ❌ No operar con dinero real hasta que la estrategia esté revalidada (los stops actuales son ilegítimos para el bróker; ver nota abajo).

---

## Nota importante sobre la estrategia

El 16/12/2026 se detectó que los stops válidos del modelo (0.38 × ATR M1) están **3-7× por debajo del mínimo** que exige el bróker para Crash 500/Boom 500/etc. Con las guardas nuevas, esas señales se rechazan en local antes de enviar. **No actives auto-trade para operar real hasta que se revalide la geometría SL/TP y se confirme que el edge supera el spread.**
