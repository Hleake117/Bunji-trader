"""Bunji Trader: the organization layer around the Kalshi engine (btc15bot).

Phase 1 foundation, built beside the running engine and not yet wired into it:
  events     append-only event log (every agent message, task state, order event)
  agents     the twelve runtime agents, their permissions, and the structured message contract
  fees       Kalshi fee math in integer cents
  risk       the deterministic risk engine and the risk-limits file
  ledger     the paper account: orders, fills, positions, settlements, cash, in integer cents
  fills      the conservative fill model (order book for takers, trade tape for resting orders)
  paper      the paper broker: approval check, risk check, fill, ledger, events
  reconcile  replays the engine's old paper books through the ledger

Paper only. Nothing in this package can send anything to Kalshi; it has no network code at all.
Pure standard library, so it runs anywhere Python 3.10+ runs.
"""
