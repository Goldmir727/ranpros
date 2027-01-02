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
SELL→`MULTDOWN` con multiplicador (sin duración).

### Spikes y trayectos · simulación experimental

**Resultados de `paths_m1_v1_20261216`**. En la prueba a cinco minutos,
Crash 500 fue el único índice que mejoró el error de la frecuencia fija.
La mejora no se repitió en la validación a cinco minutos. Hubo salto en
37 de 55 ventanas marcadas, de 193 ventanas con salto en total. No se ha
demostrado anticipación consistente de spikes. La medición de recorridos
mejoró el error de referencia en los 16 objetivos de Boom/Crash, pero el
perfil largo se concentró en compras de Crash y ventas de Boom. En Volatility
solo uno de los 52 objetivos mejoró la referencia y no se asignó ningún
perfil largo. Los porcentajes se muestran para investigación.

En **Avisador → Spikes y trayectos** se compara compra y venta en cada M1
elegible. Se puede elegir un solo índice. Se requiere Options demo autenticada,
`COMPATIBILITY_AUDIT_ENABLED=true`, `PATHS_SHADOW=true` (predeterminado) e
historial de 700 velas. Mantén `EXECUTE_ENABLED=false`,
`DASHBOARD_MANUAL_EXECUTION=false` y `DASHBOARD_ALLOW_REAL=false`.
Deja `RADAR_SYMBOLS` vacío para los 17 índices o escribe
`BOOM500,BOOM1000,CRASH500,CRASH1000` para estudiar solo spikes. El filtro
`VOLATILITY` excluye los cuatro índices con saltos. Comprueba tras el redeploy
la línea `Spikes y trayectos: solo simulación` en los logs.

El radar conserva los modelos y umbrales anteriores. Esta vista funciona sin
consultar si la v1 aceptó la vela. La nueva medición no cotiza contratos, no
escribe en el diario, no envía push y no modifica el SL ni el TP de las señales.
Solo registra el cálculo cuando dispone de 241 M1 contiguas, la última cerrada
hace menos de un minuto y con características válidas. Si una vela cierra a
las 12:00, el inicio teórico es la apertura de las 12:01. Así queda un minuto
para el escaneo. La hora mostrada es local.

- **Trayecto**: 1 R es la distancia de referencia en precio, el mayor valor
  entre la mecha de riesgo de la vela y 0,5 ATR. Se usan la misma apertura y R
  para compra y venta. Por dirección se estiman dos probabilidades de llegar
  antes del SL: 1,5 R en hasta 5 minutos y 3 R en hasta 30 minutos. «Largo»
  significa que la segunda estimación alcanza el 50 % y «Corto» que solo la
  primera lo alcanza. En los demás casos aparece «Indefinido». El perfil
  describe la distancia que podría alcanzarse; un recorrido largo puede ser
  rápido. No indica un tiempo óptimo de salida. El 50 % es descriptivo.
- **Resultado**: al completar las 30 velas desde el inicio se indica por
  separado si cada objetivo se alcanzó sin tocar el stop antes. Si al abrir
  ya se superó un límite, se respeta esa apertura. Un doble toque sin orden
  discernible figura como «Ambiguo» y se cuenta como objetivo no confirmado
  en el modelo y las métricas. Los huecos se excluyen.
- **Spike**: solo Boom (subida) y Crash (caída), con un salto de al menos
  0,10 puntos de precio entre dos ticks consecutivos separados por un segundo.
  Es una definición experimental. Cada estimación corresponde a uno o cinco
  minutos desde el inicio; la segunda incluye el primero. Las bases históricas
  son las frecuencias del mismo índice en entrenamiento. Tras vencer la ventana
  se comprueban los ticks históricos en lotes, hasta una consulta adicional
  por escaneo. Sin los 301 precios necesarios se marca «Sin ticks completos».
  Si Deriv no responde, la verificación queda pendiente para reintento.

Las predicciones se guardan en `path_forecasts` en SQLite, por cuenta,
SHA-256, índice y minuto. Las operaciones manuales tienen otros precios y
horarios. La simulación omite costes y deslizamientos, y alcanzar un objetivo
en M1 no prueba rentabilidad en Multipliers. Para consultar la medición del VPS:

```sh
python scripts/report_paths.py --hours 24 --symbol CRASH500
```

Omite `--symbol` para todos. `brier` es el error cuadrático de la probabilidad;
menor es mejor. `brier_base` usa una frecuencia fija del entrenamiento.
`pending_ticks` y `missing_ticks` no se incluyen como ausencia de spike.

#### Reproducción local

```sh
python scripts/fetch_volatility.py --end 2026-12-30 --days 42
python scripts/fetch_paths.py
python scripts/train_paths.py --output data/paths_run
```

La segunda descarga respeta pausas entre consultas y guarda cada bloque de
ticks; se puede reanudar. Los modelos son independientes por símbolo y usan
las 30 características OHLC de la v1. Los ticks reales solo etiquetan y
verifican saltos. Se muestrean dos bloques de 32 minutos al día por índice
Boom/Crash con horarios rotativos prefijados. No se imputan ticks ausentes.

Se usan 14 días para ajustar, siete para validar y siete para la prueba
reservada de cada modelo. Boom/Crash: del 21 de octubre al 17 de noviembre
de 2026. Volatility: del 18 de noviembre al 15 de diciembre de 2026, usando
solo la parte de entrenamiento de v2. Los cortes se aplican por índice y
excluyen etiquetas que crucen de fase (31 M1). El escalado y los pesos de
las regresiones logísticas se ajustan solo con entrenamiento. El salto de
cinco minutos combina la probabilidad del primer minuto con la de los cuatro
siguientes condicionada a que no se haya producido antes.

`config/paths_v1/evaluation.json` incluye la cobertura, los hashes, las métricas
por fase y una submuestra sin ventanas solapadas. Para spikes, `flagged` cuenta
las estimaciones que alcanzan el percentil 90 fijado en validación. Para
trayectos se usa el 50 %. `precision` indica la fracción de esos casos donde
se observó el evento, y `recall` la fracción de eventos detectados. Varias
ventanas pueden compartir un mismo salto. Toda modificación posterior a esta
evaluación necesita otra muestra independiente.

### Volatility v2: comprar, vender o abstenerse (simulación)

**Estado de la versión `volatility_v2_2026-12-30`: no validada.** Ninguna
política cumplió la cobertura mínima de ambos sentidos en validación. Se
conserva el primer candidato predefinido para observar su comportamiento.
En la semana de prueba produjo 262 decisiones BUY y cero SELL; tras limitar
solapamientos, 218 simulaciones sumaron +4,06 R brutas y −6,84 R con el coste
supuesto. Abstenerse siempre dio 0 R. No usar como recomendación de entrada.

La v2 se carga en paralelo al modelo original en **Options demo** con
`COMPATIBILITY_AUDIT_ENABLED=true` y `VOLATILITY_V2_SHADOW=true` (predeterminado).
Conserva `EXECUTE_ENABLED=false`, `DASHBOARD_MANUAL_EXECUTION=false` y
`DASHBOARD_ALLOW_REAL=false`. Para medir los 13 Volatility usa `RADAR_SYMBOLS=VOLATILITY`.
Mantén las 700 velas de historial por símbolo. Después de redeplegar, comprueba
`Volatility v2: solo simulación` en los logs. En Avisador, selecciona
**Volatility v2 · simulación**. Si se desactiva o falla el SHA, el radar
original sigue funcionando. La v2 no genera propuestas, compras, entradas
en el diario ni push. Las alertas existentes provienen de la v1.

Se ajustan tres regresiones logísticas independientes por objetivo, compartidas
por los 13 índices, con las 30 variables OHLC de siempre y escalado por símbolo.
Se evalúan ambas orientaciones sobre cada vela válida aunque el cuerpo sea
pequeño o la v1 la descarte. Las dos primeras estimaciones son de tocar TP antes
del SL para cada lado. La tercera estima que ninguna alcance TP primero.
No se fuerza que sumen 100 %. Sobre una misma apertura y con niveles simétricos,
la decisión contempla:

- abstenerse cuando la estimación de fallo conjunto supera el límite de veto;
- abstenerse si la diferencia entre lados es insuficiente o si la mejor
  estimación `p × 2,5 − 1 − 0,05` no supera el mínimo de la política;
- si pasa ambos filtros, elegir el lado con mayor estimación.

`R` es la distancia al SL en precio; se toma el máximo entre la mecha original
y 0,5 ATR. Se usa RR 1,5 y apertura teórica de la vela siguiente. Un doble
toque M1 ambiguo se conserva como tal en pantalla y se penaliza como SL en el
entrenamiento. El simulador aplica pérdidas por apertura más allá del stop y,
si no se toca ningún límite en 60 velas, marca al cierre final. El coste de
0,05 R por operación es una hipótesis, no una medición de comisiones, spread,
deslizamiento ni de la ejecución disponible al llegar el aviso.

En la terminal del contenedor, una vez transcurrida al menos una hora:

```sh
python scripts/report_direction.py --v2 --db /app/data/compatibility.sqlite3 --hours 24
```

`volatility_shadow` conserva decisiones separadas por cuenta, hash, símbolo y
vela. Las cifras en vivo cuentan todas las decisiones y pueden solaparse.
El informe offline aplica una posición simultánea por símbolo y mínimo cinco
minutos entre entradas. No impone un máximo de posiciones global de cartera.
No se deben interpretar las sumas de R como variación del saldo de Options.

#### Reproducir el entrenamiento fuera del VPS

```sh
python scripts/fetch_volatility.py --end 2026-12-30 --days 42
python scripts/train_volatility.py --output data/volatility_run
```

La descarga pública escribe `.npy` en `data/volatility` sin rellenar huecos.
La primera fase usa 28 días, la validación 7 y la prueba los últimos 7.
Se excluyen etiquetas que cruzarían cada corte y se exige historial continuo.
Solo entrenamiento fija recortes, escalas y pesos. La validación compara
12 políticas por R neta, con 100 operaciones y 20 por sentido como mínimo.
Sin candidatos suficientes se conserva la primera como referencia de investigación.
El artefacto queda congelado antes de evaluar la prueba. No sobrescribe
directorios existentes. Los hashes de los datos, comparación contra v1 y
abstención, sensibilidad al coste y resultados por índice están en
`config/volatility_v2/evaluation.json`. Probar más políticas sobre estas
mismas fechas requeriría otra muestra final independiente.

### Prueba de Volatility y diagnóstico de dirección

Con `COMPATIBILITY_AUDIT_ENABLED=true`, cuenta autenticada y
`DERIV_ENVIRONMENT=demo`, el radar incluye 13 índices Volatility experimentales
además de los cuatro Boom/Crash. Para probar solo los nuevos, usa
`RADAR_SYMBOLS=VOLATILITY`. Para un subconjunto usa códigos separados por comas,
por ejemplo `RADAR_SYMBOLS=R_50,R_100,1HZ75V`. Sin filtro se observan los 17.
Estándar: 10/25/50/75/100. De un segundo: 10/15/25/30/50/75/90/100.
Todas las velas siguen siendo M1. Conserva `EXECUTE_ENABLED=false`,
`DASHBOARD_MANUAL_EXECUTION=false` y `DASHBOARD_ALLOW_REAL=false`.

Solo para las propuestas experimentales se consulta `contracts_for` y se usa
el menor multiplicador anunciado para ese símbolo y sentido; puede ser superior
a 100. Sin multiplicador verificable no se cotiza. No hay órdenes de Volatility.
Se conserva el modelo congelado con umbral 0,29 y un filtro provisional de
cuerpo ≥ 0,20 ATR para Volatility. El valor del modelo es exploratorio fuera
de su población de entrenamiento. La app, los avisos compatibles y la web
identifican también las velas sin mecha de riesgo como experimentales:
el entrenamiento las excluyó. No pasan a ejecución. La ruta automática
además exige MEDIUM/HIGH, aunque se desactive el modo de medición.

La dirección original sigue el cuerpo de la última vela cerrada. El modelo
puntúa esa dirección, no el sentido del siguiente movimiento. En modo demo de
medición, `direction_trials` registra por separado los casos que superan el
filtro de cuerpo con riesgo positivo, incluidos los rechazados por el umbral.
Después de 60 M1 cerradas se comparan BUY y SELL con la misma distancia al
stop, RR 1,5 y entrada teórica en la apertura siguiente. En la terminal del
contenedor:

```sh
python scripts/report_direction.py --db /app/data/compatibility.sqlite3 --hours 24
```

`candle` indica la dirección original y `selected` si pasó el motor de señal
antes de cotizar. `pending` espera el horizonte; `gap` indica velas faltantes;
`ambiguous` indica que una M1 alcanzó ambos límites y se desconoce el orden.
Las ventanas se solapan y no incluyen latencia, spread ni costes de Options;
los conteos de TP y SL no miden rentabilidad. No se usan como entradas del
modelo ni se mezclan con el diario o la medición de compatibilidad.

Para analizar precios públicos recientes sin leer SQLite ni la cuenta:

```sh
python scripts/report_direction.py --bars 1440 --symbols CRASH500 CRASH1000 R_50 R_100
```

Sin `--symbols` se incluyen los 17. `before_next_m1_2atr` cuenta la dirección
elegida antes de una excursión de al menos dos ATR desde la apertura de la M1
siguiente. Es una aproximación por velas, no una detección de spikes por ticks.
La descarga reserva 60 velas posteriores para cerrar la evaluación. Usa
`--sl-floor` si el piso configurado difiere de 0,5 ATR.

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
| `DASHBOARD_ENABLED` | `true` | Sirve el panel web en el puerto interno `8080` |
| `DASHBOARD_HOST` | `0.0.0.0` | Interfaz de escucha dentro del contenedor |
| `DASHBOARD_PORT` | `8080` | Puerto interno del panel (Coolify lo mapea al dominio) |
| `DASHBOARD_USER` | `admin` | Usuario de acceso al panel |
| `DASHBOARD_PASSWORD` | (secreto) | **Obligatoria** para que el panel arranque; sin ella el radar sigue sin panel |
| `DASHBOARD_MANUAL_EXECUTION` | `false` | `true` = muestra botones para confirmar/rechazar señales; por defecto `false` |
| `DASHBOARD_ALLOW_REAL` | `false` | `false` = el panel bloquea cualquier orden en cuenta real |
| `SIGNAL_CONFIRM_TTL_SECONDS` | `120` | Caducidad de una señal pendiente de confirmación |
| `DASHBOARD_COOKIE_SECURE` | `false` | Fuerza cookie `Secure`; con proxy HTTPS de Coolify se detecta por `X-Forwarded-Proto` |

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
Si Deriv avisa `ServerClosing` o cierra el WebSocket durante un escaneo,
el radar marca el panel como desconectado y vuelve a pedir un OTP para la
misma cuenta. La reconexión conserva la base de medición y no reenvía compras
interrumpidas. Las velas que se pierdan durante el corte no se recuperan.

### Credenciales sensibles (no subir al repo)

Configura en Coolify (no en `.env`):
- `DERIV_TOKEN`
- `DASHBOARD_PASSWORD`
- `EMAIL_USER`, `EMAIL_PASSWORD`, `EMAIL_FROM`, `EMAIL_TO`
- `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_IDS`

Coolify las maneja de forma segura y no las expone en el código.

### Dashboard web con confirmación manual (opcional)

El mismo contenedor sirve un panel web (HTTP de la stdlib de Python, sin
dependencias nuevas) en el puerto interno **8080**:

1. En Coolify → servicio → **Environment Variables**, añade:
   - `DASHBOARD_PASSWORD` = contraseña larga y única (si falta, el panel no
     arranca y el radar sigue funcionando en modo seguro).
   - `DASHBOARD_USER` = usuario (por defecto `admin`).
   - `DASHBOARD_MANUAL_EXECUTION=true` para habilitar los botones de
     confirmar/rechazar señales demo. Con `false` (por defecto) el panel es
     solo de lectura: las señales se guardan como `safe_mode`.
   - `DERIV_ENVIRONMENT=demo` y `DASHBOARD_ALLOW_REAL=false` (no cambiar salvo
     decisión explícita).
   - `EXECUTE_ENABLED=false` (el auto-trade no es necesario para la
     confirmación manual).
   - Opcional: `SIGNAL_CONFIRM_TTL_SECONDS=120` (caducidad de la señal
     pendiente) y `DASHBOARD_COOKIE_SECURE=true` si siempre sirves por HTTPS.
2. En Coolify → servicio → **Domains** (o **General → Domains**), añade tu
   dominio/subdominio (por ejemplo `https://radar.tudominio.com`) apuntando
   al puerto **8080**. Si usas Docker Compose con `expose`, selecciona el
   puerto `8080`; si Coolify no detecta el puerto, añade en
   `docker-compose.yml` `ports: ["127.0.0.1:8080:8080"]` o usa el despliegue
   por Dockerfile (que ya declara `EXPOSE 8080`).
3. Haz **Redeploy**. En los logs verás
   `Dashboard web activo en http://0.0.0.0:8080 (usuario=admin, ejecución manual=ON|OFF)`.
   Si falta `DASHBOARD_PASSWORD` verás `DASHBOARD_PASSWORD no configurada:
   dashboard deshabilitado`.
4. Abre el dominio, inicia sesión y revisa estado, último escaneo, señales e
   historial. Con `DASHBOARD_MANUAL_EXECUTION=true`, cada señal pendiente se
   puede **Rechazar** o **Revisar y confirmar**: el modal muestra el contrato
   (stake, entrada, SL, TP, pérdida estimada, SL/TP del servidor) y solo al
   pulsar **Confirmar y enviar** se envía la orden a Deriv.
5. El panel también expone `GET /healthz` (sin autenticación) para healthchecks.

Notas de seguridad del panel:
- Login con `DASHBOARD_USER` / `DASHBOARD_PASSWORD`; cookie de sesión
  `HttpOnly` + `SameSite=Strict` (8 h), límite de 8 intentos de login por
  minuto y por IP.
- Las mutaciones (`confirm`/`reject`) exigen la cabecera
  `X-Requested-With: ranpros-dashboard`; CSP sin scripts/estilos inline.
- Cada señal pendiente se reclama de forma atómica y solo puede ejecutarse
  una vez; caduca a los `SIGNAL_CONFIRM_TTL_SECONDS`.
- Se respeta `MAX_OPEN_CONTRACTS`; si Deriv rechaza la orden (por ejemplo SL
  por debajo del mínimo), la señal queda como **Fallida** con el motivo
  visible en el panel.
- Las credenciales de Deriv nunca llegan al navegador; el panel no permite
  cambiar configuración ni activar auto-trade.
- La cuenta real queda bloqueada salvo `DASHBOARD_ALLOW_REAL=true`.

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

### Avisador y diario compartido

Requiere la medición de la sección siguiente, cuenta Options demo autenticada,
`DASHBOARD_ENABLED=true`, contraseña nueva en Coolify, dominio HTTPS y
`DASHBOARD_COOKIE_SECURE=true`. Mantén `DASHBOARD_ALLOW_REAL=false` y
`DERIV_ALLOW_LOCAL_STOP=false`. Compose arranca por defecto en medición;
con Dockerfile activa explícitamente `COMPATIBILITY_AUDIT_ENABLED=true`.

En **Avisador**, las observaciones anteriores de la cuenta aparecen sin
decisión. «Compatible» describe la propuesta en la hora indicada; verifica de
nuevo en Deriv los precios y límites. Puedes documentar una entrada manual
aunque difiera de la propuesta. La decisión, el precio real opcional, el
resultado y el contacto con TP se guardan en `journal` en la misma base
SQLite, sin alterar `observations` ni el informe. Cambiar a «No tomada»
borra los datos de cierre. «Sin cerrar» filtra tomadas sin resultado.

La [app Flutter](../avisador/README.md) y la web usan `GET /api/avisador`
con `view=all|compatible|volatility|boom_crash|shadow|paths|open|journal` y `before`
opcional (cursor `next`). El selector «Todos los índices» usa el catálogo
`symbols` de la respuesta. El parámetro opcional `symbol` filtra por nombre
exacto antes de paginar, por ejemplo `?view=shadow&symbol=Volatility+100+Index`.
El «Historial de señales» del radar tiene su propio filtro para la sesión.
Los filtros de pantalla no cambian `RADAR_SYMBOLS` ni las notificaciones.
`POST /api/avisador` recibe `key`, `revision`, `decision`, `entry`, `result`
y `touched` con la misma sesión y cabecera que el panel. Un 409 indica
edición simultánea: vuelve a abrir el registro antes de guardar. La clave
incluye cuenta, SHA del modelo, símbolo y vela; el entorno se fija a demo.
La hora mostrada es local. El diario no ejecuta operaciones.

### Notificaciones push Android

El servidor usa Firebase Cloud Messaging HTTP v1. En el proyecto Firebase de la
[app Android](../avisador/README.md#notificaciones-para-android), habilita esa API
y concede a una cuenta de servicio permiso para enviar mensajes FCM
(`cloudmessaging.messages.create`, por ejemplo con el rol
`roles/firebasecloudmessaging.admin`).

Monta el JSON privado de la cuenta de servicio como archivo de solo lectura
en el contenedor, fuera de Git y del APK. Ejemplo de ruta interna:
`/run/secrets/ranpros-fcm.json`. Configura en Coolify
`RANPROS_FCM_SERVICE_ACCOUNT_FILE=/run/secrets/ranpros-fcm.json`, conserva
`/app/data` y redepliega. Si usas Compose, añade el montaje de archivo al
servicio además de la variable. Sin esa variable el diario sigue funcionando.

Activa la campana desde el APK configurado. El servidor solo intenta enviar
observaciones nuevas **compatibles de la cuenta demo** dentro de dos minutos
de verificarlas, una vez por dispositivo y señal. No reenvía tras un timeout
de FCM para evitar duplicados. Para comprobarlo, pon la app en segundo plano
y espera una nueva compatible. El token de instalación FCM y las preferencias
se guardan en `push_devices` en la base persistente; no hay cambios en el
informe de compatibilidad ni se envían órdenes.

### Medición de compatibilidad sin órdenes

1. Configura `COMPATIBILITY_AUDIT_ENABLED=true`, `EXECUTE_ENABLED=false`,
   `DASHBOARD_MANUAL_EXECUTION=false` y `DERIV_ENVIRONMENT=demo`.
   El modo de medición bloquea ambas rutas de compra incluso si las dos
   variables de ejecución están activadas. No cambia SL/TP, stake ni modelo.
2. Persiste `/app/data` en Coolify si despliegas por Dockerfile; Compose ya
   declara un volumen. La base es `/app/data/compatibility.sqlite3`.
   Haz una copia de esa base con el proceso detenido antes de sustituir o
   eliminar almacenamiento. No borres el volumen al redeplegar.
3. Redeploy y comprueba el aviso `Medición de compatibilidad activa` y
   los registros `Compatibilidad ... (sin compra)`.
4. En la terminal del contenedor ejecuta:

   ```bash
   python scripts/report_compatibility.py --hours 24
   ```

   Opcional: `--account DOT95468495`, `--model-sha <SHA completo>` o `--db <ruta>`.
   Sin `--hours` incluye todo el historial. Devuelve JSON por cuenta, entorno,
   SHA del modelo y símbolo: compatibles, incompatibles, no verificables,
   primera/última observación y porcentaje. El porcentaje divide compatibles
   entre compatibles + incompatibles; las consultas fallidas quedan aparte.

Se registra una observación por cuenta/modelo/símbolo/vela cerrada, antes del
cooldown y del límite de posiciones, con señal completa, ATR, contrato y
mínimos. La deduplicación sobrevive a reinicios. Compatible exige mínimos
explícitos válidos y una propuesta completa aceptada en ese momento: no es
garantía de aceptación posterior ni de rentabilidad. Se hacen propuestas,
nunca compras. `unverifiable` no equivale a mínimo incumplido.

Esta primera fase mide únicamente la geometría actual. No amplía stops ni
prueba operaciones adaptadas. Tras recopilar datos, se elegirá una variante
congelada y un período posterior independiente para evaluarla en demo.
Mantén fijos stake, multiplicador, piso ATR y símbolos durante la muestra;
si cambias esos parámetros, usa otra ruta de base de datos para no mezclar
experimentos. Antes de redeplegar comprueba en Deriv si quedan posiciones
abiertas: este registro no sustituye la gestión de contratos existentes.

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
    ├── Executor (compra contratos, SL/TP servidor + monitor local)
    └── DashboardServer HTTP :8080 (login + panel + confirmación manual)
```

El contenedor conecta saliente a Deriv por WebSocket y expone el puerto interno
`8080` solo para el proxy de Coolify (el `docker-compose.yml` usa `expose`, no
publica el puerto en el host).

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
