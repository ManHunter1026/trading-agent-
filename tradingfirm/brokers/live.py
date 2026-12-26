"""Live broker placeholder, locked behind the compliance gate.

No real broker is wired up yet. Even once one is, constructing a live broker
requires ALL of:
  1. a paper track record whose GateResult passed (see agents/compliance.py),
  2. the environment variable TRADINGFIRM_LIVE_ACK set to the exact phrase below,
  3. a human running the CLI with --live.
The bot never promotes itself to live trading.
"""
from __future__ import annotations

import os

from ..models import GateResult

ACK_PHRASE = "I understand this trades real money"


class LiveTradingBlocked(RuntimeError):
    pass


class LiveBroker:
    is_live = True

    def __init__(self, gate: GateResult):
        if not gate.passed:
            failed = ", ".join(c.name for c in gate.failures())
            raise LiveTradingBlocked(f"paper track record has not passed the gate: {failed}")
        if os.environ.get("TRADINGFIRM_LIVE_ACK") != ACK_PHRASE:
            raise LiveTradingBlocked(
                f'set TRADINGFIRM_LIVE_ACK="{ACK_PHRASE}" to acknowledge live trading')
        raise NotImplementedError(
            "no live broker integration yet - connect one (e.g. Alpaca, IBKR) here")
