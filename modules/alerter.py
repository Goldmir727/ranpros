import os
import threading
import winsound
from typing import Any
from modules.logger import Logger
from modules.notifier import Notifier


class Alerter:
    def __init__(self, config: Any):
        self.cfg = config
        self.log = Logger.get_logger("alerter")
        alerts = config.get("alerts")
        self._sound_enabled: bool = alerts.get("sound_enabled", True)
        self._sound_file: str = alerts.get("sound_file", "assets/alert.wav")
        self._sound_high_only: bool = alerts.get("sound_on_high_confidence_only", False)
        self._last_alerts: dict = {}
        self.notifier = Notifier(config)

    def alert(self, signal: dict):
        symbol = signal["symbol"]
        direction = signal["direction"]
        probability = signal["probability"]
        confidence = signal["confidence"]

        self._visual_alert(signal)

        if self._sound_enabled:
            if self._sound_high_only and confidence != "HIGH":
                pass
            else:
                self._sound_alert()

        threading.Thread(target=self.notifier.send_alert, args=(signal,), daemon=True).start()

    def send_message(self, title: str, message: str):
        self.notifier.send_notification(title, message)

    def _visual_alert(self, signal: dict):
        bar = self._probability_bar(signal["probability"])
        self.log.info(
            f"\n{'='*60}"
            f"\n🔔 SEÑAL DETECTADA"
            f"\n{'='*60}"
            f"\n  Símbolo:     {signal['symbol']}"
            f"\n  Dirección:   {signal['direction']}"
            f"\n  Probabilidad: {signal['probability']:.1f}% {bar}"
            f"\n  Confianza:   {signal['confidence']}"
            f"\n  Precio:      {signal.get('suggested_price', 'N/A')}"
            f"\n  SL:          {signal.get('sl', 'N/A')}"
            f"\n  TP:          {signal.get('tp', 'N/A')}"
            f"\n  Riesgo:      {signal.get('risk_percent', 'N/A')}%"
            f"\n  R:R:         {signal.get('rr_ratio', 'N/A')}:1"
            f"\n  Scores:      {signal.get('scores', {})}"
            f"\n{'='*60}"
        )

    def _sound_alert(self):
        def play():
            try:
                if os.path.exists(self._sound_file):
                    winsound.PlaySound(self._sound_file, winsound.SND_FILENAME)
                else:
                    winsound.Beep(800, 300)
                    winsound.Beep(1000, 200)
            except Exception as e:
                self.log.warning(f"Sound alert failed: {e}")

        threading.Thread(target=play, daemon=True).start()

    def _probability_bar(self, prob: float, width: int = 20) -> str:
        filled = int(prob / 100 * width)
        bar = "█" * filled + "░" * (width - filled)
        return f"[{bar}]"
