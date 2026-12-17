# RanProS Linux / Deriv

Port del radar RanProS a Linux usando la API WebSocket de Deriv en lugar de MetaTrader5.

## Estructura

```
ranpros_linux/
├── spec_senal_a_contrato.md   # Especificación señal -> contrato Deriv
├── config/
│   └── settings.yaml           # Configuración (umbrales, símbolos, email)
├── modules/
│   ├── __init__.py
│   ├── deriv_signal_mapper.py  # Traducción señal MT5 -> contrato Deriv
│   ├── deriv_connector.py      # WebSocket a Deriv (ticks, candles, compra/venta)
│   └── deriv_executor.py       # Ejecutor con monitoreo de SL/TP
├── scripts/
│   └── run_deriv_radar.py      # Punto de entrada
├── tests/
├── requirements.txt
└── README.md
```

## Requisitos

- Python 3.10+
- `pip install -r requirements.txt`
- Cuenta Deriv con API token (app_id 1089 por defecto)

## Flujo de señal

1. El modelo causal genera una señal (BUY/SELL con SL/TP).
2. `SignalMapper` traduce la señal a un `DerivContract` (call/put, barrera, monto, duración).
3. `DerivConnector` pide una `proposal` a Deriv y compra el contrato.
4. `DerivExecutor` monitorea el precio en tiempo real y cierra si toca `sl` o `tp`.

## Notas

- Deriv no tiene stop loss automático del broker. El stop se gestiona por software (`_monitor_stops`).
- Los símbolos MT5 se mapean a identificadores Deriv en `SYMBOL_MAP_DERIV`.
- El umbral de probabilidad se mantiene en `0.29` (validado).
