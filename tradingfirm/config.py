"""Firm-wide configuration. Every number that changes behaviour lives here."""
from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import asdict, dataclass, field, fields, is_dataclass
from pathlib import Path


@dataclass
class BrokerConfig:
    starting_cash: float = 100_000.0
    commission_per_share: float = 0.005
    slippage_bps: float = 2.0          # adverse slippage on market and stop fills
    slippage_spreads: float = 0.0      # plus this many bid/ask gaps, where the gap is known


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
    exit_when_signal_ends: bool = False  # also leave once the reason to be in the trade is gone
    stop_atr: float = 1.5
    target_atr: float = 3.0            # 0 = no target: hold until the stop or the close
    # Slow strategy (see STRATEGIES)
    decision_every_bars: int = 1       # the PM only acts every N minutes
    stop_on_daily_atr: bool = False    # stop/target in DAILY ATRs instead of 1-minute ATRs
    daily_lookback: int = 14           # completed sessions behind day_atr and typical_move
    trend_days: int = 20
    gap_min_atr: float = 0.25          # smallest overnight gap worth fading, in daily ATRs


@dataclass
class RiskConfig:
    risk_per_trade_pct: float = 0.5    # % of equity lost if the stop is hit
    max_position_pct: float = 20.0     # max notional of one position, % of equity
    max_gross_exposure_pct: float = 100.0
    max_open_positions: int = 3
    daily_loss_limit_pct: float = 2.0  # halt and flatten for the day past this
    no_new_entries_last_bars: int = 15
    max_entries_per_symbol_per_day: int = 0   # 0 = unlimited
    min_price: float = 1.0
    allow_short: bool = True           # False: long-only (e.g. Indian residents under LRS)
    cash_account: bool = False         # True: no margin; a day's buys are capped at settled cash


@dataclass
class SwingConfig:
    """Multi-day strategy on daily bars (--strategy swing, see swing.py)."""
    signal_weights: dict[str, float] = field(default_factory=lambda: {"momentum_12_1": 1.0})
    holdings: int = 20                 # equal-sized positions
    keep_rank: int = 40                # sell only once a stock falls below this rank
    rebalance: str = "monthly"         # or "weekly"
    market_filter: bool = False        # hold cash while the whole list is below its 200-day average
    max_position_pct: float = 10.0     # trim a winner that grows past this % of equity
    disaster_stop_pct: float = 25.0    # per-position stop below the entry decision price
    max_drawdown_pct: float = 25.0     # sell everything and halt past this loss from the peak
    cash_buffer_pct: float = 3.0       # cash held back per buy in case it opens higher


@dataclass
class InPlayConfig:
    """Stocks-in-play day trading (tradingfirm.inplay). The defaults are the published rules of
    Zarattini, Barbon & Aziz, "A Profitable Day Trading Strategy For The U.S. Equity Market" (2024)."""
    min_price: float = 5.0
    min_avg_volume: float = 1_000_000  # shares a day, average of the last `lookback` sessions
    min_atr: float = 0.50              # average daily range in dollars
    lookback: int = 14
    range_minutes: int = 5             # the opening range that sets direction and entry price
    min_relative_volume: float = 1.0   # opening volume vs its own recent average
    picks: int = 20                    # stocks traded per day
    depth: int = 50                    # ranked stocks to keep data for, so desks can say no
    stop_atr: float = 0.10             # stop distance in average daily ranges; 0 = no stop
    cash_buffer_pct: float = 2.0       # held back per trade in case it fills above the trigger
    max_volume_share_pct: float = 1.0  # an order is at most this share of the opening volume
    forecast: str = ""                 # file with a learned model (inplay/learn.py); "" = published ranking
    # Facts a trade must satisfy, as {fact: [lowest, highest]} (null = no bound). See inplay/desks.py.
    limits: dict[str, list[float | None]] = field(default_factory=dict)


@dataclass
class ClosingConfig:
    """Rules that trade only in the closing auction and hold for days (tradingfirm.closing).
    The defaults are the published settings. Each rule gets an equal part of the money."""
    rules: list[str] = field(default_factory=lambda: ["panic", "panic_rsi", "rsi25", "month_end_bonds"])
    minutes_before_close: int = 15     # when the rules look at the day and send their orders
    panic_position: float = 0.20       # panic: at most this high in the day's range (0 = low, 1 = high)
    panic_rsi_buy: float = 10.0        # panic_rsi: 3-day RSI below this to buy ...
    panic_rsi_keep: float = 40.0       # ... kept while it is at most this ...
    panic_rsi_position: float = 0.50   # ... and only in the lower half of the day's range
    trend_days: int = 200              # rsi25: only funds above this average ...
    rsi25_buy: float = 25.0            # ... half a position when the 4-day RSI is below this ...
    rsi25_add: float = 20.0            # ... the other half below this ...
    rsi25_sell: float = 55.0           # ... all sold above this
    bond_sessions: int = 3             # month_end_bonds: held for the month's last sessions
    cash_buffer_pct: float = 1.0       # held back per buy in case the auction prints higher
    max_drawdown_pct: float = 15.0     # sell everything and halt past this loss from the peak
    bills: bool = True                 # money no rule wants waits in Treasury bills ...
    bills_min_yield_pct: float = 1.0   # ... while they have paid at least this much a year ...
    bills_days: int = 63               # ... over this many sessions ...
    bills_cost_bps: float = 1.0        # ... at this cost per dollar moved in or out (half the gap is 0.5)


@dataclass
class BargainConfig:
    """Wild stocks bought in the closing auction when it pushes them down, sold the next morning
    (tradingfirm.bargains)."""
    most_traded: int = 500             # the companies with the most dollars traded ...
    wildest: int = 100                 # ... and among them the most volatile: one order each
    lookback: int = 21                 # sessions behind both rankings ...
    min_sessions: int = 18             # ... on this many of which it must have traded
    min_price: float = 5.0
    discount: float = 0.10             # buy only this part of a usual day's move below the last price
    minutes_before_close: int = 12     # brokers take orders for the closing auction until 10 minutes before
    cash_buffer_pct: float = 0.5       # held back for costs in case every order fills
    max_drawdown_pct: float = 15.0     # stop for good past this loss from the peak
    gone_after: int = 10               # sessions without a price before a stock counts as worthless


@dataclass
class DayModelConfig:
    """Large stocks that a trained model rates best before the open, bought in the opening auction and sold in
    the closing auction of the same day (tradingfirm.daymodel)."""
    model: str = "daymodel_2016_2026.json.gz"      # the trained model, next to the code
    most_traded: int = 1000            # the companies with the most dollars traded are compared with each other ...
    tradable: int = 500                # ... and it may buy the first of them ...
    best_share: float = 0.10           # ... in equal parts, if they are in the best tenth of its forecasts
    lookback: int = 21                 # sessions behind the ranking by dollars traded ...
    min_sessions: int = 18             # ... on this many of which it must have traded
    min_price: float = 5.0
    min_premarket_volume: int = 100    # shares traded from 9:00 to 9:25: without a fresh price, no forecast
    minutes_before_open: int = 5       # brokers take orders for the opening auction until 9:28
    size: float = 0.5                  # share of the money used: at full size its worst drop was 27%
    cash_buffer_pct: float = 2.0       # never spent, in case the stocks open higher than their last price
    max_drawdown_pct: float = 20.0     # stop for good past this loss from the peak
    gone_after: int = 10               # sessions without a price before a stock counts as worthless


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
    beat_benchmark: bool = False       # also require a higher return and a smaller drop than SPY


@dataclass
class FirmConfig:
    broker: BrokerConfig = field(default_factory=BrokerConfig)
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    gate: GateConfig = field(default_factory=GateConfig)
    guard: GuardConfig = field(default_factory=GuardConfig)
    swing: SwingConfig = field(default_factory=SwingConfig)
    inplay: InPlayConfig = field(default_factory=InPlayConfig)
    closing: ClosingConfig = field(default_factory=ClosingConfig)
    bargains: BargainConfig = field(default_factory=BargainConfig)
    daymodel: DayModelConfig = field(default_factory=DayModelConfig)

    @classmethod
    def for_profile(cls, name: str, strategy: str = "fast") -> "FirmConfig":
        """Start from a strategy (see STRATEGIES) and an account profile (see PROFILES).
        The profile is applied last: account rules always win."""
        if strategy not in STRATEGIES:
            raise KeyError(f"unknown strategy {strategy!r}; choose from {', '.join(STRATEGIES)}")
        if name not in PROFILES:
            raise KeyError(f"unknown profile {name!r}; choose from {', '.join(PROFILES)}")
        cfg = cls()
        for preset in (STRATEGIES[strategy], PROFILES[name]):
            for section, values in preset["settings"].items():
                for key, value in values.items():
                    setattr(getattr(cfg, section), key, deepcopy(value))
        return cfg

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def load(cls, path: str | Path, profile: str | None = None,
             strategy: str = "fast") -> "FirmConfig":
        """Load a JSON file on top of a profile (or the defaults)."""
        data = json.loads(Path(path).read_text())
        cfg = cls.for_profile(profile or "uk_us", strategy)
        for section in fields(cls):
            target = getattr(cfg, section.name)
            for key, value in data.get(section.name, {}).items():
                if not hasattr(target, key):
                    raise KeyError(f"unknown config key {section.name}.{key}")
                setattr(target, key, value)
        assert all(is_dataclass(getattr(cfg, f.name)) for f in fields(cls))
        return cfg


# Trading styles. "fast" is the original: every setting at its default.
STRATEGIES: dict[str, dict] = {
    "fast": {"description": "Minute-by-minute signals, tight stops, many trades.", "settings": {}},
    "swing": {"description": "Daily bars, a wide list of stocks, held for weeks (see SwingConfig).",
              "settings": {"swing": {"signal_weights": {"low_volatility": 1.0},
                                     "market_filter": True},
                           # A win rate says little about positions held for months. Beating
                           # SPY over at least a year is what matters.
                           "gate": {"beat_benchmark": True, "min_win_rate": 0.0,
                                    "min_trades": 20, "min_trading_days": 252}}},
    "inplay": {"description": ("Each morning, the few stocks trading on unusual volume: buy or sell the "
                               "break of their opening range, flat by the close (see InPlayConfig)."),
               "settings": {
                   "inplay": {"stop_atr": 1.0,
                              "limits": {"spread_bps": [0.0, None]},      # no visible bid/ask gap, no trade
                              "forecast": "model_2021_2023.json"},        # learned from those three years only
                   # Every fill pays half the stock's own quoted gap. Measured on 672 real breakouts: 0.37 of it.
                   "broker": {"slippage_bps": 0.0, "slippage_spreads": 0.5}}},
    "index": {
        "description": ("SPY and QQQ only, where trading costs almost nothing: follow unusually large moves "
                        "of the day, checked every 30 minutes, flat by the close."),
        "symbols": ["SPY", "QQQ"],
        "settings": {
            "strategy": {
                "analyst_weights": {"noise_area": 1.0}, "entry_threshold": 1.0, "exit_threshold": 1.0,
                "exit_when_signal_ends": True, "decision_every_bars": 30, "daily_lookback": 14,
                # Not part of the published rule: a far-away stop in case of a crash between two checks
                "stop_on_daily_atr": True, "stop_atr": 2.0, "target_atr": 0.0,
            },
            "risk": {"max_open_positions": 2, "max_position_pct": 50.0, "risk_per_trade_pct": 2.0},
            "guard": {"max_order_notional_pct": 55.0},
            "broker": {"slippage_bps": 0.5},       # 2-3 cents a share; the usual gap is 1 cent
        },
    },
    "closing": {
        "description": ("Funds bought in the closing auction after a bad day or before month end, held one to "
                        "five days (see ClosingConfig). Runs with python3 -m tradingfirm.paper_close."),
        "settings": {"broker": {"slippage_bps": 1.0},              # the auction has one price; this is for bad luck
                     "guard": {"max_order_notional_pct": 55.0}},   # month_end_bonds puts half of its part in each fund
    },
    "bargains": {
        "description": ("Volatile stocks bought in the closing auction when it pushes them down, sold in the next "
                        "opening auction (see BargainConfig). Runs with python3 -m tradingfirm.paper_bargains."),
        "settings": {"broker": {"slippage_bps": 1.0},
                     "guard": {"max_order_notional_pct": 1.5, "max_orders_per_minute": 100}},   # 100 orders of 1%
    },
    "daymodel": {
        "description": ("Large stocks a trained model rates best before the open, bought in the opening auction and "
                        "sold in the closing auction (see DayModelConfig). Runs with python3 -m tradingfirm.paper_daymodel."),
        "settings": {"broker": {"slippage_bps": 1.0},
                     "guard": {"max_order_notional_pct": 11.0, "max_orders_per_minute": 100}},  # at least 5 stocks a day
    },
    "slow": {
        "description": ("One entry per stock per day at most, decided every 30 minutes, "
                        "wide stop, held until the close."),
        "settings": {
            "strategy": {
                "analyst_weights": {"noise_breakout": 1.0, "wide_range": 1.0, "daily_trend": 1.0},
                "entry_threshold": 0.6, "exit_threshold": 0.6,      # two of three must agree
                "opening_range_bars": 30, "decision_every_bars": 30,
                "stop_on_daily_atr": True, "stop_atr": 0.5, "target_atr": 0.0,
            },
            "risk": {"max_entries_per_symbol_per_day": 1, "max_open_positions": 5,
                     "no_new_entries_last_bars": 120},
        },
    },
}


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
