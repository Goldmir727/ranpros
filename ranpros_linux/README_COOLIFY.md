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
| `DERIV_APP_ID` | `32hxfkzWYA2IiQoReM03s` | App ID alfanumérico de developers.deriv.com para PAT (no usar `1089`: da `401 Invalid application`) |
| `DERIV_WS_URL` | `wss://api.derivws.com/trading/v1/options/ws/public` | URL del WebSocket público |
| `DERIV_ACCOUNT_ID` | (vacío) | Cuenta demo/real para conectar vía OTP |
| `DERIV_TOKEN` | (vacío) | Personal Access Token (secreto, solo en Coolify) |
| `DERIV_ENVIRONMENT` | `demo` | `demo` o `real` |
| `DERIV_MULTIPLIER` | `100` | Multiplicador para MULTUP/MULTDOWN (100–400) |
| `DERIV_USE_SERVER_SL` | `true` | Enviar `limit_order` (SL/TP en USD) para multiplicadores |
| `DERIV_ALLOW_LOCAL_STOP` | `false` | Si `false`, rechaza contratos cuyo SL sea menor al mínimo de Deriv; si `true`, usa solo monitor local |
| `DERIV_SL_FALLBACK_ATR` | `0.5` | Piso de SL en ATR: `SL = max(mecha_opuesta, valor) * ATR`. Con `0` solo usa la mecha (estricto) |
| `MIN_PROBABILITY` | `0.29` | Umbral validado del modelo causal (no cambiar) |
| `MAX_AMOUNT` | `100.0` | Stake máximo por contrato (USD) |
| `MIN_AMOUNT` | `1.0` | Stake mínimo por contrato (USD; Deriv exige ≥ 1.00) |
| `DEFAULT_DURATION_MINUTES` | `60` | Duración por defecto (solo binarios CALL/PUT) |
| `RISK_AMOUNT_USD` | `50.0` | Monto de riesgo objetivo por señal (USD) |
| `HISTORY_BARS` | `700` | Velas M1 descargadas por símbolo para features |
| `SIGNAL_COOLDOWN_SECONDS` | `300` | Espera mínima entre señales por símbolo |
| `RADAR_SYMBOLS` | (vacío) | Lista opcional separada por comas para limitar símbolos |
| `STOP_POLL_SECONDS` | `2` | Frecuencia del monitor local de SL/TP |
| `MAX_OPEN_CONTRACTS` | `1` | Contratos abiertos simultáneos |
| `EXECUTE_ENABLED` | `false` | `false` = solo calcula y registra; no envía órdenes |
| `RECONNECT_SECONDS` | `30` | Espera entre reintentos de conexión a Deriv |
| `LOG_LEVEL` | `INFO` | Nivel de logs |

### Conectar una cuenta demo (para cotizar/operar con la cuenta)

Sin `DERIV_TOKEN` el contenedor usa el WebSocket **público** (solo datos, sin
capacidad de comprar/vender). Para conectar la cuenta demo:

1. En Deriv, genera un **Personal Access Token (PAT)** con permiso **Operaciones**
   (scope `trade`; no hacen falta Gestión de cuentas, Perspectivas de aplicación
   ni Pagos).
2. En Coolify → servicio → **Environment Variables**, agrega:
   - `DERIV_TOKEN` = tu PAT (secreto; no lo pongas en el repo)
   - `DERIV_APP_ID` = el App ID alfanumérico de tu aplicación en
     `developers.deriv.com` (por defecto `32hxfkzWYA2IiQoReM03s`, el del
     playground oficial). Debe ser un string; el antiguo `1089` devuelve
     `HTTP 401: Invalid application`.
   - `DERIV_ENVIRONMENT` = `demo`
   - `DERIV_ACCOUNT_ID` = opcional; si lo dejas vacío el contenedor lo
     autodescubre con `GET /trading/v1/options/accounts`.
3. `EXECUTE_ENABLED` sigue en `false` hasta que decidas operar.

El contenedor obtiene un OTP por REST (`POST .../accounts/{id}/otp`) y se
conecta a la URL `wss://api.derivws.com/trading/v1/options/ws/demo?otp=...`.
El OTP dura 120 s y es de un solo uso; si falla, se reintenta cada
`RECONNECT_SECONDS`.

### Credenciales sensibles (no subir al repo)

Configura en Coolify (no en `.env`):
- `DERIV_TOKEN`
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
INFO | run_deriv_radar | Modelo causal cargado: logistic_causal_v1_20261216_153715_9797e945 sha256=9797e9452120 umbral=0.29 rr=1.50 horizon=60
INFO | run_deriv_radar | Símbolos activos: Boom 500 Index (body>=0.2), Boom 1000 Index (body>=0.3), Crash 500 Index (body>=0.2), Crash 1000 Index (body>=0.2)
INFO | deriv_connector | Conectado a Deriv WebSocket (wss://api.derivws.com/trading/v1/options/ws/public)
INFO | run_deriv_radar | Conectado a Deriv (WebSocket público)
INFO | run_deriv_radar | Modo: seguro (sin órdenes) | riesgo=50.0 USD | velas=700 | cooldown=300s
INFO | run_deriv_radar | Escaneo M1: 4 símbolos evaluados, 0 señales, prob_max=...
```

Cuando el modelo detecta una señal (`P(WIN) >= 0.29` y cuerpo suficiente) verás
una línea `Señal causal ...` y, en modo seguro, `Modo seguro (EXECUTE_ENABLED=false). Contrato: ...`.
Si hay token configurado aparecerá `Cuenta demo autodetectada: ...` y el saldo.

Si ves `HTTP 520` o `No se pudo conectar a Deriv`, revisa `DERIV_WS_URL` (debe
ser el endpoint v1 `wss://api.derivws.com/trading/v1/options/ws/public`);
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
    ├── Python 3.12 + numpy + websockets
    ├── CausalModel (logistic_causal_v1 verificado por SHA-256)
    ├── SignalEngine (velas M1 -> features -> señal)
    ├── SignalMapper (señal -> contrato Deriv)
    ├── DerivConnector (WebSocket API Options v1)
    └── Executor (compra contratos, SL/TP servidor + monitor local)
```

El contenedor no expone puertos. Se conecta saliente a Deriv por WebSocket.

## Notas de seguridad

- `EXECUTE_ENABLED=false` por defecto: el radar solo registra señales.
- Si `EXECUTE_ENABLED=true` sin `DERIV_TOKEN`, se fuerza modo seguro.
- `DERIV_SL_FALLBACK_ATR` (por defecto `0.5`) solo define la geometría SL/TP
  cuando la mecha opuesta es 0 (frecuente en velas Boom/Crash de Deriv); no
  cambia las features ni el umbral `0.29`. Aun así las probabilidades del
  modelo sobre velas Deriv son out-of-distribution frente al entrenamiento
  MT5: no habilitar ejecución sin validar edge y costes antes.
- Deriv exige un mínimo para `stop_loss`/`take_profit` del servidor que depende
  del símbolo y del stake. Si el SL del modelo es más ajustado, el executor
  rechaza la orden (`DERIV_ALLOW_LOCAL_STOP=false`) en vez de operar sin stop
  en servidor.
- No se ha revalidado aún el edge del modelo con los costes reales de Deriv
  (comisiones/multiplicador); habilitar ejecución solo tras esa validación.
