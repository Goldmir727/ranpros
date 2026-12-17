# RanProS Linux / Deriv

Port del radar RanProS a Linux usando la API WebSocket de Deriv (Options API v1)
en lugar de MetaTrader5, con el modelo causal `logistic_causal_v1` real.

## Estructura

```
ranpros_linux/
├── spec_senal_a_contrato.md      # Especificación señal -> contrato Deriv
├── config/
│   ├── settings.yaml             # Configuración general (referencia)
│   ├── model_manifest.json       # Versión/SHA-256/umbral del modelo activo
│   ├── model_causal_v1.json      # Artefacto congelado del modelo (id=12)
│   └── radar_symbols.json        # Símbolos activos y umbral de cuerpo
├── modules/
│   ├── canonical_features.py     # 30 features OHLC causales (compartidas)
│   ├── causal_model.py           # Carga/verifica el modelo (SHA-256) y predice
│   ├── causal_signal_engine.py   # Velas Deriv -> features -> señal BUY/SELL
│   ├── deriv_signal_mapper.py    # Señal modelo -> contrato Deriv (MULTUP/DOWN)
│   ├── deriv_connector.py        # WebSocket Deriv API Options v1
│   ├── deriv_executor.py         # Ejecución + SL/TP servidor y monitor local
│   ├── radar_state.py            # Estado en memoria compartido radar <-> panel
│   ├── manual_execution.py       # Confirmación/rechazo manual de señales
│   └── web_dashboard.py          # Servidor HTTP del panel (stdlib)
├── web/
│   ├── index.html                # SPA del panel (login, señales, historial)
│   ├── styles.css                # Estética consola de radar (sin recursos externos)
│   ├── app.js                    # Polling 2s, modal de confirmación, DOM seguro
│   └── favicon.svg
├── scripts/
│   ├── run_deriv_radar.py        # Punto de entrada (radar M1 en bucle + panel)
│   └── test_deriv_connector.py   # Prueba viva contra el WS público
├── tests/
└── requirements.txt
```

## Dashboard web (confirmación manual)

El radar arranca un panel web en el puerto `8080` si existe
`DASHBOARD_PASSWORD`. Sin esa variable el radar sigue funcionando sin panel.

- `DASHBOARD_MANUAL_EXECUTION=false` (por defecto): panel de solo lectura; las
  señales se registran como `safe_mode`.
- `DASHBOARD_MANUAL_EXECUTION=true`: cada señal que supera el umbral queda
  **pendiente** durante `SIGNAL_CONFIRM_TTL_SECONDS` (120 s por defecto). Desde
  el panel se puede **Rechazar** o **Revisar y confirmar** (modal con stake,
  entrada, SL, TP, pérdida estimada y SL/TP del servidor). Solo al confirmar se
  envía la orden a Deriv.
- La cuenta real está bloqueada por defecto (`DASHBOARD_ALLOW_REAL=false`).
- Se respeta `MAX_OPEN_CONTRACTS`; doble confirmación y señales caducadas se
  rechazan; los errores de Deriv se muestran como señales **Fallidas**.
- Variables: `DASHBOARD_ENABLED`, `DASHBOARD_HOST`, `DASHBOARD_PORT`,
  `DASHBOARD_USER`, `DASHBOARD_PASSWORD`, `DASHBOARD_MANUAL_EXECUTION`,
  `DASHBOARD_ALLOW_REAL`, `SIGNAL_CONFIRM_TTL_SECONDS`,
  `DASHBOARD_COOKIE_SECURE`. Ver `README_COOLIFY.md` para exponerlo con
  dominio en Coolify.

## Modelo

- Modelo activo en `model_registry` id=12:
  `logistic_causal_v1_20261216_153715_9797e945`
- SHA-256 del artefacto: `9797e9452120ab9563d8c590c3ff3fc86d02fc51a055c9d355c32d5dba879ccc`
- Umbral único validado: `0.29` (el cargador rechaza otro umbral).
- 30 features OHLC-only (`canonical_features.py`); no usa ticks ni relleno.
- Geometría: `SL = risk_dist_atr * ATR M1`, `TP = SL * RR` (RR = 1.5),
  horizonte 60 barras.
- El artefacto y el manifiesto se verifican al arrancar; si el SHA-256 no
  coincide el proceso no arranca.

## Flujo por vela M1

1. Cada minuto se descargan ~700 velas M1 de Deriv para Boom/Crash 500/1000.
2. Se excluye la vela en formación y se calculan las features causales.
3. Si `body_atr_ratio >= umbral` y `P(WIN) >= 0.29` se emite señal BUY/SELL.
4. `SignalMapper` la traduce a contrato Deriv (`MULTUP`/`MULTDOWN`, mult 100).
5. Con `EXECUTE_ENABLED=false` (por defecto) solo se registra en el log.
   Con `EXECUTE_ENABLED=true` y cuenta autenticada se envía el contrato.

## Notas

- En API v1 con PAT, `Deriv-App-ID` es el App ID alfanumérico de tu app en
  `developers.deriv.com` (por defecto el del playground oficial
  `32hxfkzWYA2IiQoReM03s`); el antiguo `1089` devuelve
  `HTTP 401: Invalid application`.
- En la API v1 Boom/Crash solo ofrecen `ACCU`, `MULTUP`, `MULTDOWN`; CALL/PUT
  binario solo existe en índices de volatilidad.
- SL/TP en servidor vía `limit_order` (USD) cuando el mínimo de Deriv lo
  permite. Si el SL del modelo es más ajustado que el mínimo, el contrato se
  rechaza por defecto (`DERIV_ALLOW_LOCAL_STOP=false`); activar solo si se
  acepta depender del monitor local (riesgo de spikes).
- En velas Boom/Crash de Deriv v1 la mecha opuesta suele ser 0 (velas
  monótonas), por lo que `risk_dist_atr = 0` y el SL estricto no se puede
  calcular. `DERIV_SL_FALLBACK_ATR` (por defecto `0.5`) define un piso:
  `SL = max(risk_dist_atr, fallback) * ATR`. Solo afecta la geometría SL/TP;
  las 30 features que recibe el modelo no se alteran. Con `0` se vuelve al
  comportamiento estricto.
- Las probabilidades del modelo sobre velas de Deriv siguen siendo
  out-of-distribution respecto al entrenamiento MT5; no habilitar
  `EXECUTE_ENABLED=true` sin validar antes edge y costes con velas Deriv.
- El umbral de probabilidad se mantiene en `0.29` (validado).
