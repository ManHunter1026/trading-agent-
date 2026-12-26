"""Firm-wide configuration. Every number that changes behaviour lives here."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields, is_dataclass
from pathlib import Path


@dataclass
class BrokerConfig:
    starting_cash: float = 100_000.0
    commission_per_share: float = 0.005
    slippage_bps: float = 2.0          # adverse slippage on market and stop fills


@dataclass
class StrategyConfig:
    ema_fast: int = 9
    ema_slow: int = 21
    mr_window: int = 20
    mr_z_entry: float = 2.0
    opening_range_bars: int = 15
    atr_period: int = 14
    # Portfolio manager
    analyst_weights: dict[str, float] = field(default_factory=lambda: {
        "momentum": 1.0, "mean_reversion": 1.0, "opening_range": 1.0,
    })
    entry_threshold: float = 0.4       # weighted consensus needed to open
    exit_threshold: float = 0.4        # opposing consensus needed to close early
    stop_atr: float = 1.5
    target_atr: float = 3.0


@dataclass
class RiskConfig:
    risk_per_trade_pct: float = 0.5    # % of equity lost if the stop is hit
    max_position_pct: float = 20.0     # max notional of one position, % of equity
    max_gross_exposure_pct: float = 100.0
    max_open_positions: int = 3
    daily_loss_limit_pct: float = 2.0  # halt and flatten for the day past this
    no_new_entries_last_bars: int = 15
    min_price: float = 1.0
    allow_short: bool = True           # False: long-only (e.g. Indian residents under LRS)
    cash_account: bool = False         # True: no margin; a day's buys are capped at settled cash


@dataclass
class GuardConfig:
    """Last line of defence at the execution desk, independent of the risk manager."""
    kill_switch_file: str = "KILL_SWITCH"   # if this file exists: halt and flatten everything
    max_order_notional_pct: float = 25.0    # no single new order above this % of equity
    max_order_qty: int = 10_000             # hard share cap per order ("fat finger" check)
    max_orders_per_minute: int = 20         # runaway-loop brake (well below SEBI's 10/sec)


@dataclass
class GateConfig:
    """Criteria the paper track record must meet before live trading is even possible."""
    min_win_rate: float = 0.95         # the "accuracy" target
    min_trades: int = 200
    min_trading_days: int = 20
    min_profit_factor: float = 1.5
    min_expectancy: float = 0.0        # average net $ per trade must exceed this
    max_drawdown_pct: float = 10.0


@dataclass
class FirmConfig:
    broker: BrokerConfig = field(default_factory=BrokerConfig)
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    gate: GateConfig = field(default_factory=GateConfig)
    guard: GuardConfig = field(default_factory=GuardConfig)

    @classmethod
    def for_profile(cls, name: str) -> "FirmConfig":
        """Start from an account profile (see PROFILES)."""
        if name not in PROFILES:
            raise KeyError(f"unknown profile {name!r}; choose from {', '.join(PROFILES)}")
        cfg = cls()
        for section, values in PROFILES[name]["settings"].items():
            for key, value in values.items():
                setattr(getattr(cfg, section), key, value)
        return cfg

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def load(cls, path: str | Path, profile: str | None = None) -> "FirmConfig":
        """Load a JSON file on top of a profile (or the defaults)."""
        data = json.loads(Path(path).read_text())
        cfg = cls.for_profile(profile) if profile else cls()
        for section in fields(cls):
            target = getattr(cfg, section.name)
            for key, value in data.get(section.name, {}).items():
                if not hasattr(target, key):
                    raise KeyError(f"unknown config key {section.name}.{key}")
                setattr(target, key, value)
        assert all(is_dataclass(getattr(cfg, f.name)) for f in fields(cls))
        return cfg


# Account profiles: what the account is legally/practically allowed to do.
# Not tax or legal advice - confirm with a broker and adviser before going live.
PROFILES: dict[str, dict] = {
    "uk_us": {
        "description": "UK resident trading US stocks through a margin account: longs and shorts.",
        "settings": {},
    },
    "india_lrs": {
        "description": ("Indian resident trading US stocks under the Liberalised Remittance "
                        "Scheme: no short selling, no margin (cash account)."),
        "settings": {"risk": {"allow_short": False, "cash_account": True,
                              "max_gross_exposure_pct": 100.0}},
    },
}
