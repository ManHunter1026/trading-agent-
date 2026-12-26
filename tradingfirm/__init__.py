"""A multi-agent day-trading firm. Paper trading only until the compliance gate passes."""
from .config import FirmConfig
from .firm import TradingFirm

__all__ = ["FirmConfig", "TradingFirm"]
