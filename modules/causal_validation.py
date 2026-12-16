"""Etiquetado y evaluacion economicos del radar con reglas conservadoras."""

from __future__ import annotations

from collections import defaultdict

import numpy as np


def label_candidates(
    t: np.ndarray,
    o: np.ndarray,
    h: np.ndarray,
    l: np.ndarray,
    c: np.ndarray,
    spread: np.ndarray,
    atr: np.ndarray,
    direction: np.ndarray,
    risk_dist_atr: np.ndarray,
    idx: np.ndarray,
    *,
    rr: float,
    horizon: int = 60,
    point: float = 0.001,
) -> dict[str, np.ndarray]:
    """Simula entrada en la apertura siguiente con salida conservadora.

    Si una vela toca SL y TP se contabiliza SL. Una apertura mas alla del
    nivel se ejecuta a la apertura (hueco), no al nivel ideal. El spread se
    descuenta como coste de ida y vuelta; no se aplican comisiones ocultas.
    """
    m = len(idx)
    win = np.zeros(m, dtype=bool)
    net_r = np.full(m, np.nan, dtype=np.float64)
    exit_idx = np.full(m, -1, dtype=np.int64)
    reasons = np.empty(m, dtype=object)
    reasons[:] = "NO_DATA"
    n = len(t)

    for k, i in enumerate(idx):
        j0 = int(i) + 1
        risk = float(risk_dist_atr[i]) * float(atr[i])
        if j0 >= n or not np.isfinite(risk) or risk <= 0:
            continue
        entry = float(o[j0])
        d = float(direction[i])
        if d == 0:
            continue
        if d > 0:
            sl, tp = entry - risk, entry + rr * risk
        else:
            sl, tp = entry + risk, entry - rr * risk

        exit_price = None
        reason = "TIME"
        last_j = j0
        for j in range(j0, min(j0 + horizon, n)):
            last_j = j
            oj, hj, lj = float(o[j]), float(h[j]), float(l[j])
            if d > 0:
                if oj <= sl:
                    exit_price, reason = oj, "SL_GAP"
                    break
                if oj >= tp:
                    exit_price, reason = oj, "TP_GAP"
                    break
                if lj <= sl:
                    exit_price, reason = sl, "SL"
                    break
                if hj >= tp:
                    exit_price, reason = tp, "TP"
                    break
            else:
                if oj >= sl:
                    exit_price, reason = oj, "SL_GAP"
                    break
                if oj <= tp:
                    exit_price, reason = oj, "TP_GAP"
                    break
                if hj >= sl:
                    exit_price, reason = sl, "SL"
                    break
                if lj <= tp:
                    exit_price, reason = tp, "TP"
                    break
        if exit_price is None:
            exit_price = float(c[last_j])

        cost = max(0.0, float(spread[j0])) * point
        r = d * (exit_price - entry) / risk - cost / risk
        net_r[k] = r
        win[k] = r > 0
        exit_idx[k] = last_j
        reasons[k] = reason

    return {"win": win, "net_r": net_r, "exit_idx": exit_idx, "exit_reason": reasons}


def independent_metrics(win: np.ndarray, net_r: np.ndarray, times: np.ndarray) -> dict:
    """Metricas por senal, sin limites de cartera, ordenadas por tiempo."""
    ok = np.isfinite(net_r)
    net_r = net_r[ok]
    win = win[ok]
    times = times[ok]
    order = np.argsort(times, kind="stable")
    net_r = net_r[order]
    win = win[order]
    n = len(net_r)
    if n == 0:
        return {"trades": 0, "winrate_pct": 0.0, "total_r": 0.0, "avg_r": 0.0,
                "profit_factor": 0.0, "max_drawdown_r": 0.0}
    gp = float(np.sum(net_r[net_r > 0]))
    gl = float(abs(np.sum(net_r[net_r < 0])))
    cum = np.cumsum(net_r)
    peak = np.maximum.accumulate(np.r_[0.0, cum])[1:] if len(cum) else np.array([0.0])
    dd = float(np.max(peak - cum)) if len(cum) else 0.0
    return {
        "trades": int(n),
        "winrate_pct": round(float(np.mean(win)) * 100, 2),
        "total_r": round(float(np.sum(net_r)), 3),
        "avg_r": round(float(np.mean(net_r)), 5),
        "profit_factor": round(gp / gl, 3) if gl > 0 else (float("inf") if gp > 0 else 0.0),
        "max_drawdown_r": round(dd, 3),
    }


def portfolio_metrics(
    signal_times: np.ndarray,
    symbols: np.ndarray,
    exit_idx: np.ndarray,
    net_r: np.ndarray,
    bar_times: dict[str, np.ndarray],
    *,
    initial_balance: float,
    risk_pct: float,
    cooldown_sec: int = 300,
    max_signals_per_hour: int = 4,
    daily_loss_limit_pct: float = 5.0,
    max_drawdown_pct: float = 15.0,
) -> dict:
    """Cartera secuencial: una posicion global y riesgo sobre equity actual."""
    ok = np.isfinite(net_r) & (exit_idx >= 0)
    order = np.argsort(signal_times[ok], kind="stable")
    st = signal_times[ok][order]
    sy = symbols[ok][order]
    ex = exit_idx[ok][order]
    rs = net_r[ok][order]

    equity = float(initial_balance)
    peak = equity
    free_at = -1.0
    last_symbol_signal: dict[str, float] = {}
    hour_counts: dict[tuple[str, int], int] = defaultdict(int)
    day_start_equity: dict[int, float] = {}
    rejected_overlap = 0
    rejected_limits = 0
    stopped = False
    accepted = 0
    wins = 0
    gross_profit = 0.0
    gross_loss = 0.0
    max_dd_pct = 0.0

    for k in range(len(st)):
        sig_time = float(st[k])
        sym = str(sy[k])
        bt = bar_times[sym]
        j = int(ex[k])
        if j < 0 or j >= len(bt):
            continue
        entry_at = sig_time + 60.0  # apertura de la siguiente vela M1
        exit_at = float(bt[j]) + 60.0
        if entry_at < free_at:
            rejected_overlap += 1
            continue
        if sig_time - last_symbol_signal.get(sym, -1e18) < cooldown_sec:
            rejected_limits += 1
            continue
        hour_key = int(sig_time // 3600)
        if hour_counts[(sym, hour_key)] >= max_signals_per_hour:
            rejected_limits += 1
            continue
        day = int(sig_time // 86400)
        if day not in day_start_equity:
            day_start_equity[day] = equity
        if day_start_equity[day] - equity >= day_start_equity[day] * daily_loss_limit_pct / 100.0:
            rejected_limits += 1
            continue
        if peak - equity >= peak * max_drawdown_pct / 100.0:
            stopped = True
            rejected_limits += 1
            continue

        risk = equity * risk_pct / 100.0
        pnl = risk * float(rs[k])
        equity += pnl
        accepted += 1
        if pnl > 0:
            wins += 1
            gross_profit += pnl
        else:
            gross_loss += abs(pnl)
        peak = max(peak, equity)
        max_dd_pct = max(max_dd_pct, (peak - equity) / peak * 100.0 if peak > 0 else 0.0)
        free_at = exit_at
        last_symbol_signal[sym] = sig_time
        hour_counts[(sym, hour_key)] += 1

    return {
        "accepted_trades": accepted,
        "winrate_pct": round(wins / accepted * 100, 2) if accepted else 0.0,
        "net_pnl": round(equity - initial_balance, 2),
        "return_pct": round((equity / initial_balance - 1) * 100, 2),
        "final_balance": round(equity, 2),
        "profit_factor": round(gross_profit / gross_loss, 3) if gross_loss > 0 else 0.0,
        "max_drawdown_pct": round(max_dd_pct, 2),
        "rejected_overlap": int(rejected_overlap),
        "rejected_limits": int(rejected_limits),
        "stopped_by_drawdown": bool(stopped),
    }
