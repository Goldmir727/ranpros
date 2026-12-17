# Especifición: traducción de señal del modelo causal a contrato Deriv

## Contexto

El modelo causal (`logistic_causal_v1`) genera señales con geometría MT5:
- `direction`: BUY / SELL
- `suggested_price`: precio de entrada sugerido
- `sl`: stop loss (precio absoluto)
- `tp`: take profit (precio absoluto)
- `probability`: P(win) del modelo
- `confidence`: LOW / MEDIUM / HIGH
- `risk_amount`: monto en dólares a riesgo
- `horizon`: barras esperadas hasta salida

> **Actualización API Deriv Options v1 (2026-12):**
> - Endpoint: `wss://api.derivws.com/trading/v1/options/ws/public` (datos/cotización)
>   y conexión autenticada vía OTP (`POST /trading/v1/options/accounts/{id}/otp`).
> - El campo de símbolo es `underlying_symbol` (no `symbol`).
> - Los índices **Boom/Crash ya no ofrecen CALL/PUT binario**; solo `ACCU`,
>   `MULTUP` y `MULTDOWN` (multiplicadores 100–400, sin duración).
> - CALL/PUT binario solo existe en índices de volatilidad (`R_*`, `1HZ*`).

Deriv no opera con órdenes de mercado + SL/TP del broker. Opera con **contratos**
(multiplicador o CALL/PUT, monto, duración). No existe stop loss automático del broker.

## Traducción campo a campo

| Campo señal (modelo) | Campo contrato Deriv | Valor / derivada |
|---|---|---|
| `direction` = "BUY" | `contract_type` | Boom/Crash: `"multup"`; volatilidad: `"call"` |
| `direction` = "SELL" | `contract_type` | Boom/Crash: `"multdown"`; volatilidad: `"put"` |
| `suggested_price` | `entry_spot` / `barrier` | Precio de referencia del contrato |
| `sl` | `stop_barrier` | Nivel de invalidación. El executor lo monitorea y cierra si se toca |
| `tp` | `target_barrier` | Nivel de objetivo. Si se toca, se cierra con ganancia |
| `horizon` (bars) | `duration` | Solo para CALL/PUT: `horizon * 60` segundos. MULTUP/MULTDOWN no llevan duración |
| `risk_amount` | `amount` | Monto de apuesta (stake). Ajustado por `point` y `contract_size` del símbolo Deriv |
| — | `multiplier` | Multiplicador para MULTUP/MULTDOWN (por defecto 100; rango 100–400) |
| `probability` | filtro de entrada | Solo ejecutar si `probability >= 0.29` (umbral validado) |
| `symbol` (ej. "Crash 500 Index") | `underlying_symbol` | `"CRASH500"` (mapeo necesario) |

## Lógica de ejecución en Deriv

1. **Entrada**: el executor abre un contrato CALL (BUY) o PUT (SELL) con `amount` y `duration` calculados.
2. **Gestión de stop (SL)**: no hay stop automático. El executor monitorea el precio en tiempo real. Si toca `sl`, cierra el contrato con pérdida (o deja expirar si está cerca del final).
3. **Gestión de objetivo (TP)**: si el precio toca `tp`, el executor cierra el contrato con ganancia.
4. **Expiración**: si llega al `duration` sin tocar ni `sl` ni `tp`, el contrato se resuelve según el precio final (puede ganar o perder según `contract_type`).

## Mapeo de símbolos MT5 → Deriv

| MT5 | Deriv (synthetic) | Nota |
|---|---|---|
| "Boom 500 Index" | "BOOM500" | |
| "Boom 1000 Index" | "BOOM1000" | |
| "Crash 500 Index" | "CRASH500" | |
| "Crash 1000 Index" | "CRASH1000" | |
| "Boom 300 Index" | "BOOM300" | Pendiente validación |
| "Crash 300 Index" | "CRASH300" | Pendiente validación |

## Cálculo del monto (`amount`)

```
sl_distance = abs(suggested_price - sl)  # en precio
point_value = valor por punto del símbolo Deriv
risk_per_unit = sl_distance * point_value * contract_size
amount = risk_amount / risk_per_unit
amount = round(amount, 2)
amount = clamp(amount, min_amount, max_amount)  # según límites de Deriv
```

## Ejemplo concreto

Señal real #7:
- symbol: "Crash 500 Index" → Deriv: "CRASH500"
- direction: BUY → contract_type: "call"
- suggested_price: 3027.503
- sl: 3027.334 (distancia 0.169)
- tp: 3027.7565 (distancia 0.2535)
- risk_amount: $50.00
- horizon: 60 (bars M1) → duration: 3600 segundos (o en ticks)

Resultado: contrato CALL en CRASH500, monto calculado para arriesgar ~$50 si toca 3027.334, objetivo 3027.7565, duración ~60 minutos.

## Reglas de seguridad

- Si `probability < 0.29`: no generar contrato.
- Si `sl >= suggested_price` (para BUY) o `sl <= suggested_price` (para SELL): señal inválida, rechazar.
- Si `tp <= sl` (rango inválido): rechazar.
- `amount` nunca exceder `max_amount` configurado (ej. $100 por contrato).
- El executor debe tener un "stop monitor" independiente que cierre contratos si toca `sl`.
