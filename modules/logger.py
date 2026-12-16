import logging
import logging.handlers
import sys
from pathlib import Path

class Logger:
    _instances = {}

    @classmethod
    def get_logger(cls, name: str, level: str = "INFO",
                   file_path: str = "logs/radar.log",
                   max_mb: int = 10, backup_count: int = 3):
        if name in cls._instances:
            return cls._instances[name]

        logger = logging.getLogger(name)
        logger.setLevel(getattr(logging, level.upper(), logging.INFO))
        logger.handlers.clear()

        formatter = logging.Formatter(
            "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S"
        )

        console = logging.StreamHandler(sys.stdout)
        console.setFormatter(formatter)
        logger.addHandler(console)

        if file_path:
            Path(file_path).parent.mkdir(parents=True, exist_ok=True)
            fh = logging.handlers.RotatingFileHandler(
                file_path, maxBytes=max_mb * 1024 * 1024,
                backupCount=backup_count, encoding="utf-8"
            )
            fh.setFormatter(formatter)
            logger.addHandler(fh)

        cls._instances[name] = logger
        return logger
