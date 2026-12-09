"""All settings in one place. Edit config.json (created on first run) instead of this file."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path


@dataclass
class Config:
    # --- data ---
    db_path: str = "data/btc15.sqlite"
    kalshi_base: str = "https://external-api.kalshi.com/trade-api/v2"
    series_ticker: str = "KXBTC15M"
    kalshi_poll_seconds: float = 2.0
    spot_sources: list = field(default_factory=lambda: ["kraken", "coinbase"])
    coins: list = field(default_factory=lambda: ["BTC", "ETH", "SOL", "XRP", "DOGE"])   # paper-traded coins

    # --- model ---
    vol_halflife_seconds: float = 300.0      # how fast the volatility estimate adapts
    vol_floor_annual: float = 0.20           # never assume BTC is calmer than this (annualised)
    settle_average_seconds: float = 60.0     # Kalshi BTC settles on an average over the last N seconds?
                                             # Check the market rules; set 0 if it settles on one print.

    # --- strategy (paper trading) ---
    stake_dollars: float = 10.0              # money per bet
    min_edge: float = 0.04                   # model prob must beat price + fee by this much (4 points)
    entry_min_secs_in: int = 120             # earliest entry, seconds after the window opens
    entry_max_secs_in: int = 720             # latest entry (leave 3 min before close)
    min_price: float = 0.20                  # skip contracts cheaper than 20c
    max_price: float = 0.85                  # skip contracts dearer than 85c
    trade_hours_et: list = field(default_factory=lambda: [0, 24])  # e.g. [5, 19] for 5am-7pm ET
    max_bets_per_window: int = 1
    daily_loss_limit_dollars: float = 50.0   # stop opening bets for the day after this loss
    max_same_direction_per_window: int = 2   # risk manager: at most this many Up (or Down) bets across coins per window

    # --- app ---
    mode: str = "paper"                      # "paused", "paper" or "live" (live = real money)
    auto_tune: bool = True                   # use the trading rules the learner found best
    call_minute: int = 5                     # the minute each window's Up/Down call is recorded
    server_port: int = 8765
    learn_every_hours: float = 6.0
    news_stand_aside: bool = True            # skip windows near jobs, CPI, PPI and Fed releases (news bot)
    decide_each_minute: bool = True          # paper bets decide once a minute, at the minute mark (Dec 8: checking every
                                             # second picked momentary prices that the tape often never traded)

    # --- resting-order (maker) paper strategy: bid below fair value, no fee on fills ---
    maker_enabled: bool = False              # off since Dec 4: resting bids mostly filled just before the price ran against them
    maker_edge: float = 0.04                 # bid at least this far below the model's fair value
    maker_min_minute: int = 1
    maker_max_minute: int = 5
    maker_stake_dollars: float = 10.0
    maker_reprice: bool = True               # move resting bids as Bunji's fair value moves
    maker_keep_edge: float = 0.015           # lower or pull a bid once its edge drops under this
    maker_reprice_secs: float = 3.0          # how often a resting bid may be moved

    # --- real money (OFF by default; you turn it on yourself in config.json) ---
    live_trading: bool = False
    live_strategy: str = "taker"             # which strategy uses real money: "taker" (paper-bet rules) or "resting"
    live_max_bet_dollars: float = 1.0
    live_daily_loss_dollars: float = 3.0
    live_total_budget_dollars: float = 5.0
    live_coins: list = field(default_factory=lambda: ["BTC"])   # coins allowed to use real money
    live_requires_edge: bool = True          # real orders only for coins whose verdict is at least "Promising"
    live_requires_gate: bool = True          # ...and only once that coin passes the written-down decision rule (gate.py)
    live_loss_streak_halt: int = 5           # real money pauses for the day after this many losses in a row

    @classmethod
    def load(cls, path: str | Path = "config.json") -> "Config":
        p = Path(path)
        if not p.exists():
            cfg = cls()
            p.write_text(json.dumps(asdict(cfg), indent=2))
            return cfg
        data = json.loads(p.read_text())
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        cfg = cls(**known)
        if "mode" not in data:                    # older config files
            cfg.mode = "live" if data.get("live_trading") else "paper"
        cfg.live_trading = cfg.mode == "live"
        return cfg

    def save(self, path: str | Path = "config.json") -> None:
        Path(path).write_text(json.dumps(asdict(self), indent=2))
