import os
import yaml
from pathlib import Path
from typing import Any


_ENV_CARGADO = False


def load_env_file(path: Path | None = None) -> None:
    """Carga variables desde .env (raiz del proyecto) sin pisar las del entorno."""
    global _ENV_CARGADO
    if _ENV_CARGADO:
        return
    _ENV_CARGADO = True
    env_path = path or (Path(__file__).resolve().parent.parent / ".env")
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


class Config:
    def __init__(self, path: str = "config/settings.yaml"):
        load_env_file()
        self._path = Path(path)
        self._data = self._load()
        self._inject_env_credentials()
        self._validate()

    def _load(self) -> dict:
        if not self._path.exists():
            raise FileNotFoundError(f"Config no encontrada: {self._path}")
        with open(self._path, encoding="utf-8") as f:
            return yaml.safe_load(f)

    def _inject_env_credentials(self):
        self._data.setdefault("mt5", {})

        login_env = os.environ.get("MT5_LOGIN", "")
        if not login_env:
            raise ValueError("Variable de entorno MT5_LOGIN no está definida")
        try:
            self._data["mt5"]["login"] = int(login_env)
        except ValueError:
            raise ValueError(f"MT5_LOGIN debe ser un número, recibido: {login_env}")

        password_env = os.environ.get("MT5_PASSWORD", "")
        if not password_env:
            raise ValueError("Variable de entorno MT5_PASSWORD no está definida")
        self._data["mt5"]["password"] = password_env

        notif = self._data.setdefault("notifications", {})
        email_cfg = notif.setdefault("email", {})
        telegram_cfg = notif.setdefault("telegram", {})

        email_user = os.environ.get("EMAIL_USER", "")
        if email_user:
            email_cfg["user"] = email_user

        email_pw = os.environ.get("EMAIL_PASSWORD", "")
        if email_pw:
            email_cfg["password"] = email_pw

        email_from = os.environ.get("EMAIL_FROM", "")
        if email_from:
            email_cfg["from_addr"] = email_from
        elif email_user and not email_cfg.get("from_addr"):
            email_cfg["from_addr"] = email_user

        email_to = os.environ.get("EMAIL_TO", "")
        if email_to:
            email_cfg["to_addrs"] = [a.strip() for a in email_to.split(",") if a.strip()]

        tg_token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
        if tg_token:
            telegram_cfg["bot_token"] = tg_token

        tg_chats = os.environ.get("TELEGRAM_CHAT_IDS", "")
        if tg_chats:
            telegram_cfg["chat_ids"] = [c.strip() for c in tg_chats.split(",") if c.strip()]

    def _validate(self):
        required = [
            ("mt5.login",              "MT5_LOGIN vacío"),
            ("mt5.password",           "MT5_PASSWORD vacío"),
            ("mt5.server",             "mt5.server requerido"),
            ("symbols.active",         "symbols.active requerido"),
            ("signals.min_probability","signals.min_probability requerido"),
        ]
        for path, msg in required:
            if not self.get(path):
                raise ValueError(f"Configuración inválida: {msg}")

        if self.get("notifications.email.enabled", False):
            required_email = [
                ("notifications.email.user",      "EMAIL_USER"),
                ("notifications.email.password",  "EMAIL_PASSWORD"),
                ("notifications.email.from_addr", "EMAIL_FROM"),
                ("notifications.email.to_addrs",  "EMAIL_TO"),
            ]
            for path, env_name in required_email:
                if not self.get(path):
                    raise ValueError(
                        f"Configuración inválida: {path} vacío; definir {env_name} en .env"
                    )

        weights = self.get("probability.weights", {})
        if weights:
            total = sum(weights.values())
            if abs(total - 1.0) > 0.05:
                raise ValueError(
                    f"probability.weights suman {total:.2f}, deberían ser ~1.0"
                )

        hours = self.get("detection.allowed_hours_utc", [])
        if hours and not all(0 <= h <= 23 for h in hours):
            raise ValueError("allowed_hours_utc debe contener valores 0-23")

        risk_pct = self.get("safety.risk_per_trade_pct", 0.5)
        if not (0 < risk_pct <= 100):
            raise ValueError("risk_per_trade_pct debe estar entre 0 y 100")

    def get(self, path: str, default: Any = None) -> Any:
        keys = path.split(".")
        val = self._data
        for k in keys:
            if not isinstance(val, dict) or k not in val:
                return default
            val = val[k]
        if isinstance(val, str) and val.startswith("__env__") and val.endswith("__"):
            env_var = val[6:-2]
            return os.environ.get(env_var, default)
        return val

    def reload(self):
        self._data = self._load()
        self._inject_env_credentials()
        self._validate()
