"""The coins Bunji trades: each has a Kalshi 15-minute series and the CF Benchmarks index it settles on."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

COINS: dict[str, dict] = {
    "BTC": {"series": "KXBTC15M", "index": "BRTI", "name": "Bitcoin", "dp": 2,
            "spot": {"kraken": "XBT/USD", "coinbase": "BTC-USD"}},
    "ETH": {"series": "KXETH15M", "index": "ETHUSD_RTI", "name": "Ether", "dp": 2,
            "spot": {"kraken": "ETH/USD", "coinbase": "ETH-USD"}},
    "SOL": {"series": "KXSOL15M", "index": "SOLUSD_RTI", "name": "Solana", "dp": 3,
            "spot": {"kraken": "SOL/USD", "coinbase": "SOL-USD"}},
    "XRP": {"series": "KXXRP15M", "index": "XRPUSD_RTI", "name": "XRP", "dp": 4,
            "spot": {"kraken": "XRP/USD", "coinbase": "XRP-USD"}},
    "DOGE": {"series": "KXDOGE15M", "index": "DOGEUSD_RTI", "name": "Dogecoin", "dp": 5,
             "spot": {"kraken": "XDG/USD", "coinbase": "DOGE-USD"}},
}
ORDER = list(COINS)
BY_SERIES = {c["series"]: k for k, c in COINS.items()}
BY_INDEX = {c["index"]: k for k, c in COINS.items()}


def coin_of(ticker: str) -> str:
    return BY_SERIES.get((ticker or "").split("-")[0], "BTC")


def money(coin: str, x: float) -> str:
    """$51,623.59 for BTC, $0.05481 for DOGE."""
    dp = COINS.get(coin, COINS["BTC"])["dp"]
    return f"${x:,.{dp}f}"


def paths(coin: str) -> dict[str, Path]:
    """Where each coin's history, model and reports live. BTC keeps its original file names."""
    if coin == "BTC":
        return {"hist": ROOT / "data" / "history.sqlite", "model": ROOT / "models" / "current.json",
                "learn": ROOT / "data" / "learn_report.json", "maker": ROOT / "data" / "maker_report.json"}
    c = coin.upper()
    return {"hist": ROOT / "data" / f"history_{c}.sqlite", "model": ROOT / "models" / f"{c}.json",
            "learn": ROOT / "data" / f"learn_report_{c}.json", "maker": ROOT / "data" / f"maker_report_{c}.json"}
