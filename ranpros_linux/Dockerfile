# Dockerfile para RanProS Linux / Deriv (despliegue en Coolify)
FROM python:3.12-slim

WORKDIR /app

# Instalar dependencias del sistema necesarias para websockets y certificados SSL
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Copiar requirements e instalar dependencias Python
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copiar código de la aplicación
COPY . .

# Variables de entorno por defecto (sobrescribibles en Coolify)
ENV DERIV_APP_ID=32hxfkzWYA2IiQoReM03s
ENV DERIV_WS_URL=wss://api.derivws.com/trading/v1/options/ws/public
ENV DERIV_MULTIPLIER=100
ENV MIN_PROBABILITY=0.29
ENV MAX_AMOUNT=100.0
ENV MIN_AMOUNT=1.0
ENV DERIV_ENVIRONMENT=demo
ENV DERIV_USE_SERVER_SL=true
ENV DERIV_ALLOW_LOCAL_STOP=false
ENV DERIV_SL_FALLBACK_ATR=0.5
ENV RISK_AMOUNT_USD=50.0
ENV HISTORY_BARS=700
ENV SIGNAL_COOLDOWN_SECONDS=300
ENV DEFAULT_DURATION_MINUTES=60
ENV STOP_POLL_SECONDS=2
ENV RISK_PER_TRADE_PCT=0.5
ENV MAX_OPEN_CONTRACTS=1
ENV EXECUTE_ENABLED=false
ENV RECONNECT_SECONDS=30
ENV LOG_LEVEL=INFO

# No exponer puerto: es un bot que corre en segundo plano
# Si en el futuro se añade una API o GUI web, se puede exponer aquí.

CMD ["python", "scripts/run_deriv_radar.py"]
