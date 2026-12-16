"""Tests de carga de secretos desde .env via config.Config.

No salen a la red ni usan credenciales reales: crean un settings.yaml temporal
y controlan os.environ.
"""
import copy
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from config.config import Config

ROOT = Path(__file__).resolve().parent.parent

BASE_SETTINGS = {
    "mt5": {"server": "Deriv-Demo"},
    "symbols": {"active": ["Boom 500 Index"]},
    "signals": {"min_probability": 0.29},
    "notifications": {
        "email": {
            "enabled": True,
            "smtp_host": "smtp.gmail.com",
            "smtp_port": 587,
            "user": "",
            "password": "",
            "from_addr": "",
            "to_addrs": [],
        },
        "telegram": {"enabled": False, "bot_token": "", "chat_ids": []},
    },
}


def base_env(**extra):
    env = {
        "MT5_LOGIN": "12345678",
        "MT5_PASSWORD": "demo-pass",
        "EMAIL_USER": "bot@example.com",
        "EMAIL_PASSWORD": "app-password",
        "EMAIL_FROM": "bot@example.com",
        "EMAIL_TO": "one@example.com, two@example.com",
    }
    env.update(extra)
    return env


class ConfigEmailEnvTests(unittest.TestCase):
    def _write(self, data):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "settings.yaml"
        path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
        return str(path)

    def _load(self, env, data=None):
        path = self._write(data or BASE_SETTINGS)
        with mock.patch("config.config.load_env_file"), \
                mock.patch.dict(os.environ, env, clear=True):
            return Config(path)

    def test_email_credentials_injected_from_env(self):
        cfg = self._load(base_env())
        self.assertEqual(cfg.get("notifications.email.user"), "bot@example.com")
        self.assertEqual(cfg.get("notifications.email.password"), "app-password")
        self.assertEqual(cfg.get("notifications.email.from_addr"), "bot@example.com")
        self.assertEqual(cfg.get("notifications.email.to_addrs"),
                         ["one@example.com", "two@example.com"])
        self.assertEqual(cfg.get("notifications.email.smtp_host"), "smtp.gmail.com")

    def test_from_addr_falls_back_to_email_user(self):
        env = base_env()
        env.pop("EMAIL_FROM")
        cfg = self._load(env)
        self.assertEqual(cfg.get("notifications.email.from_addr"), "bot@example.com")

    def test_missing_email_password_raises_when_enabled(self):
        env = base_env()
        env.pop("EMAIL_PASSWORD")
        with self.assertRaises(ValueError) as ctx:
            self._load(env)
        self.assertIn("EMAIL_PASSWORD", str(ctx.exception))

    def test_missing_email_to_raises_when_enabled(self):
        env = base_env()
        env.pop("EMAIL_TO")
        with self.assertRaises(ValueError) as ctx:
            self._load(env)
        self.assertIn("EMAIL_TO", str(ctx.exception))

    def test_email_disabled_does_not_require_credentials(self):
        data = copy.deepcopy(BASE_SETTINGS)
        data["notifications"]["email"]["enabled"] = False
        cfg = self._load({"MT5_LOGIN": "12345678", "MT5_PASSWORD": "demo-pass"}, data)
        self.assertEqual(cfg.get("notifications.email.user"), "")
        self.assertEqual(cfg.get("notifications.email.password"), "")

    def test_telegram_credentials_injected_from_env(self):
        env = base_env(TELEGRAM_BOT_TOKEN="tok-123", TELEGRAM_CHAT_IDS="111, 222")
        cfg = self._load(env)
        self.assertEqual(cfg.get("notifications.telegram.bot_token"), "tok-123")
        self.assertEqual(cfg.get("notifications.telegram.chat_ids"), ["111", "222"])

    def test_repo_settings_has_no_email_secret(self):
        real = yaml.safe_load((ROOT / "config" / "settings.yaml")
                              .read_text(encoding="utf-8"))
        email = real.get("notifications", {}).get("email", {})
        self.assertIn(email.get("password", ""), ("", None))
        self.assertEqual(email.get("user", ""), "")
        self.assertEqual(email.get("to_addrs", []), [])


if __name__ == "__main__":
    unittest.main()
