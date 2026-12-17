# Despliegue en Coolify (RanProS Linux / Deriv)

Coolify ejecuta contenedores Docker dentro de tu VPS Ubuntu de Hostinger. Esta guía asume que ya tienes Coolify instalado y funcionando.

## ⚠️ Endpoint de Deriv (API Options v1)

El endpoint antiguo `wss://ws.derivws.com/websockets/v3` fue retirado y devuelve
**HTTP 520** (Cloudflare). El conector usa ahora el endpoint vigente:

- Público (datos/cotización): `wss://api.derivws.com/trading/v1/options/ws/public`
- Cuenta demo/real: `POST https://api.derivws.com/trading/v1/options/accounts/{accountId}/otp`
  con `Authorization: Bearer <DERIV_TOKEN>` + `Deriv-App-ID` → devuelve URL `wss://.../ws/demo?otp=...`

Prueba rápida desde el contenedor:

```bash
docker exec "$(docker ps --format '{{.Names}}' --filter name=ranpros-deriv-radar | head -n1)" \
  python scripts/test_deriv_connector.py
```

Importante: en la API v1 los índices Boom/Crash solo ofrecen `ACCU`, `MULTUP`
y `MULTDOWN` (no CALL/PUT binario); por eso el mapper traduce BUY→`MULTUP` y
SELL→`MULTDOWN` con multiplicador (100–400, sin duración).

## Paso 1: Subir el código al VPS

Desde tu PC local, sube la carpeta `ranpros_linux/` al VPS:

```powershell
# Desde PowerShell en tu PC local
scp -r ranpros_linux root@<IP-del-VPS>:~/
```

O clona el repositorio directamente en el VPS si tienes acceso al Git remoto.

## Paso 2: Crear el servicio en Coolify

El repositorio `Goldmir727/ranpros` contiene el proyecto Linux en la subcarpeta
`ranpros_linux/` (junto al proyecto Windows original). Coolify debe apuntar ahí.

1. Abre la interfaz web de Coolify en tu VPS.
2. Ve a **Services** → **Add Service** → **Docker Compose** o **Dockerfile**.
3. Conecta el repositorio de GitHub `Goldmir727/ranpros`, rama `main`.
4. En **Base Directory** escribe: `/ranpros_linux`
5. En **Docker Compose Location** (o Dockerfile Location) deja: `/docker-compose.yml` (o `/Dockerfile`).

Sin el **Base Directory** correcto, Coolify no encuentra el Dockerfile y el
servicio falla con "Dockerfile not found".

### Si usas Docker Compose:
- Importa el archivo `docker-compose.yml` de `ranpros_linux/`.
- Coolify creará el servicio automáticamente.

### Si usas solo Dockerfile:
- Selecciona "Dockerfile" como tipo de servicio.
- Apunta al `Dockerfile` en la raíz de `ranpros_linux/`.

## Paso 3: Configurar variables de entorno

En la UI de Coolify, en el servicio creado, agrega estas variables (reemplaza los valores):

| Variable | Valor ejemplo | Descripción |
|---|---|---|
| `DERIV_APP_ID` | `1089` | App ID de Deriv |
| `DERIV_WS_URL` | `wss://api.derivws.com/trading/v1/options/ws/public` | URL del WebSocket público |
| `DERIV_ACCOUNT_ID` | (vacío) | Cuenta demo/real para conectar vía OTP |
| `DERIV_TOKEN` | (vacío) | Personal Access Token (secreto, solo en Coolify) |
| `DERIV_ENVIRONMENT` | `demo` | `demo` o `real` |
| `DERIV_MULTIPLIER` | `100` | Multiplicador para MULTUP/MULTDOWN (100–400) |
| `MIN_PROBABILITY` | `0.29` | Umbral validado del modelo causal |
| `MAX_AMOUNT` | `100.0` | Monto máximo por contrato (USD) |
| `MIN_AMOUNT` | `0.35` | Monto mínimo por contrato (USD) |
| `DEFAULT_DURATION_MINUTES` | `60` | Duración por defecto de contratos |
| `STOP_POLL_SECONDS` | `2` | Frecuencia de monitoreo de SL/TP |
| `RISK_PER_TRADE_PCT` | `0.5` | % del balance por operación |
| `MAX_OPEN_CONTRACTS` | `1` | Contratos abiertos simultáneos |
| `EXECUTE_ENABLED` | `false` | `false` = solo calcula y registra; no envía órdenes |
| `RECONNECT_SECONDS` | `30` | Espera entre reintentos de conexión a Deriv |
| `LOG_LEVEL` | `INFO` | Nivel de logs |

### Credenciales sensibles (no subir al repo)

Configura en Coolify (no en `.env`):
- `EMAIL_USER`, `EMAIL_PASSWORD`, `EMAIL_FROM`, `EMAIL_TO`
- `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_IDS`

Coolify las maneja de forma segura y no las expone en el código.

## Paso 4: Desplegar

1. Haz clic en **Deploy** en Coolify.
2. Coolify construirá la imagen Docker y iniciará el contenedor.
3. Revisa los logs en la UI de Coolify para verificar que se conecte a Deriv.

## Paso 5: Verificar funcionamiento

En los logs de Coolify deberías ver algo como:

```
2026-12-16 21:30:00 | INFO     | deriv_connector | Conectado a Deriv WebSocket
2026-12-16 21:30:01 | INFO     | run_deriv_radar | Modo seguro (EXECUTE_ENABLED=false). Contrato calculado: CRASH500 MULTUP ...
2026-12-16 21:30:02 | INFO     | run_deriv_radar | Radar en ejecución. Ctrl+C para detener.
```

Si ves `HTTP 520` o `No se pudo conectar a Deriv`, el bloqueo de red persiste:
el contenedor sigue vivo reintentando cada `RECONNECT_SECONDS`.

## Gestión del servicio

- **Reiniciar**: Coolify lo hace automáticamente si el contenedor falla (`restart: unless-stopped`).
- **Actualizar**: Sube los cambios al repositorio y vuelve a desplegar en Coolify.
- **Logs**: Disponibles en la interfaz de Coolify en tiempo real.
- **Parar**: Detener el servicio desde Coolify.

## Arquitectura en contenedor

```
Host (Ubuntu + Coolify)
└── Contenedor Docker (ranpros-deriv-radar)
    ├── Python 3.12 + websockets
    ├── SignalMapper (señal → contrato Deriv)
    ├── DerivConnector (WebSocket a Deriv)
    └── Executor (compra contratos, monitorea SL/TP)
```

El contenedor no expone puertos. Se conecta saliente a Deriv por WebSocket.
