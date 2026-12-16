import os
import smtplib
import threading
from email.message import EmailMessage
from typing import Any, Optional
from modules.logger import Logger


class Notifier:
    def __init__(self, config: Any):
        self.cfg = config
        self.log = Logger.get_logger("notifier")
        self._email_enabled: bool = config.get("notifications.email.enabled", False)
        self._email_smtp: str = config.get("notifications.email.smtp_host", "smtp.gmail.com")
        self._email_port: int = config.get("notifications.email.smtp_port", 587)
        self._email_user: str = config.get("notifications.email.user", "")
        self._email_pass: str = config.get("notifications.email.password", "")
        self._email_from: str = config.get("notifications.email.from_addr", "")
        self._email_to: list = config.get("notifications.email.to_addrs", [])

        self._telegram_enabled: bool = config.get("notifications.telegram.enabled", False)
        self._telegram_token: str = config.get("notifications.telegram.bot_token", "")
        self._telegram_chat_ids: list = config.get("notifications.telegram.chat_ids", [])

    def send_alert(self, signal: dict) -> None:
        subject = f"Radar Signal: {signal['symbol']} {signal['direction']} ({signal['probability']:.0f}%)"
        body = (
            f"Symbol:       {signal['symbol']}\n"
            f"Direction:    {signal['direction']}\n"
            f"Probability:  {signal['probability']:.1f}%\n"
            f"Confidence:   {signal['confidence']}\n"
            f"Price:        {signal.get('suggested_price', 'N/A')}\n"
            f"SL:           {signal.get('sl', 'N/A')}\n"
            f"TP:           {signal.get('tp', 'N/A')}\n"
            f"R:R:          {signal.get('rr_ratio', 'N/A')}:1\n"
            f"Risk:         {signal.get('risk_percent', 'N/A')}%\n"
            f"Scores:       {signal.get('scores', {})}\n"
        )

        if self._email_enabled:
            threading.Thread(target=self._send_email, args=(subject, body), daemon=True).start()

        if self._telegram_enabled:
            threading.Thread(target=self._send_telegram, args=(subject, body), daemon=True).start()

    def send_notification(self, title: str, message: str) -> None:
        if self._email_enabled:
            threading.Thread(target=self._send_email, args=(title, message), daemon=True).start()
        if self._telegram_enabled:
            threading.Thread(target=self._send_telegram, args=(title, message), daemon=True).start()

    def _send_email(self, subject: str, body: str) -> None:
        if not self._email_to:
            return
        try:
            msg = EmailMessage()
            msg.set_content(body)
            msg["Subject"] = subject
            msg["From"] = self._email_from
            msg["To"] = ", ".join(self._email_to)

            with smtplib.SMTP(self._email_smtp, self._email_port, timeout=10) as server:
                server.starttls()
                server.login(self._email_user, self._email_pass)
                server.send_message(msg)
            self.log.info(f"Email alert sent to {self._email_to}")
        except Exception as e:
            self.log.warning(f"Email alert failed: {e}")

    def _send_telegram(self, title: str, body: str) -> None:
        if not self._telegram_token or not self._telegram_chat_ids:
            return
        text = f"<b>{title}</b>\n<pre>{body}</pre>"
        try:
            import requests
            for chat_id in self._telegram_chat_ids:
                url = f"https://api.telegram.org/bot{self._telegram_token}/sendMessage"
                requests.post(
                    url,
                    json={
                        "chat_id": chat_id,
                        "text": text,
                        "parse_mode": "HTML",
                    },
                    timeout=10,
                )
            self.log.info(f"Telegram alert sent to {self._telegram_chat_ids}")
        except ImportError:
            self.log.warning("requests library not available for Telegram")
        except Exception as e:
            self.log.warning(f"Telegram alert failed: {e}")
