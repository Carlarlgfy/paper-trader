"""Scanner: filters, ranking, focus slots, holdings-first priority, and coin rotation."""
from trader import crypto, universe

COINS = {
    "BTC": {"total_volume": 4e10, "market_cap": 1.6e12, "price_change_percentage_1h_in_currency": 0.2,
            "price_change_percentage_24h_in_currency": 2.0, "price_change_percentage_7d_in_currency": 5.0},
    "PEPE": {"total_volume": 9e8, "market_cap": 4e9, "price_change_percentage_1h_in_currency": 1.5,
             "price_change_percentage_24h_in_currency": 14.0, "price_change_percentage_7d_in_currency": 30.0},
    "DOGE": {"total_volume": 2e9, "market_cap": 3e10, "price_change_percentage_1h_in_currency": -0.5,
             "price_change_percentage_24h_in_currency": -4.0, "price_change_percentage_7d_in_currency": -2.0},
    "TINY": {"total_volume": 1e5, "market_cap": 1e6, "price_change_percentage_1h_in_currency": 9,
             "price_change_percentage_24h_in_currency": 80, "price_change_percentage_7d_in_currency": 200},
    "USDC": {"total_volume": 9e9, "market_cap": 7e10, "price_change_percentage_1h_in_currency": 0,
             "price_change_percentage_24h_in_currency": 0, "price_change_percentage_7d_in_currency": 0},
}
STOCKS = [
    {"symbol": "ACME", "name": "Acme", "price": 20, "change_pct": 12.0, "volume": 5e6, "dollar_volume": 1e8, "market_cap": 2e9, "sector": ""},
    {"symbol": "BIGCO", "name": "Big", "price": 300, "change_pct": 1.0, "volume": 2e7, "dollar_volume": 6e9, "market_cap": 1e12, "sector": ""},
    {"symbol": "PENNY", "name": "Penny", "price": 0.5, "change_pct": 60.0, "volume": 1e8, "dollar_volume": 5e7, "market_cap": 3e7, "sector": ""},
    {"symbol": "DROP", "name": "Drop", "price": 40, "change_pct": -15.0, "volume": 3e6, "dollar_volume": 1.2e8, "market_cap": 5e9, "sector": ""},
]


def stub(monkeypatch):
    monkeypatch.setattr(universe.crypto_report, "recommendations", lambda max_age_hours=3.0: {})
    monkeypatch.setattr(crypto, "market", lambda force=False: COINS)
    monkeypatch.setattr(universe, "stock_snapshot", lambda: STOCKS)
    universe._rotation["i"] = 0


def test_scan_filters_and_ranks(monkeypatch):
    stub(monkeypatch)
    r = universe.scan("crypto", True, options_allowed=True)
    assert [c["symbol"] for c in r["crypto"]] == ["PEPE-USD", "BTC-USD", "DOGE-USD"]  # TINY illiquid, USDC stable
    assert r["stock_up"][0]["symbol"] == "ACME" and "PENNY" not in [c["symbol"] for c in r["stock_up"]]
    assert r["stock_down"][0]["symbol"] == "DROP"


def test_shortlist_priority_and_closed_market(monkeypatch):
    stub(monkeypatch)
    picked, info = universe.shortlist("crypto", True, True, ["SOL-USD", "AAPL"], ["MSFT"],
                                      held_values={"SOL-USD": 50, "AAPL": 500}, rotation_slots=0)
    assert picked[:3] == ["AAPL", "SOL-USD", "MSFT"]                 # holdings (largest first), then favorites
    assert "PEPE-USD" in picked and "ACME" in picked and "DROP" in picked
    closed, _ = universe.shortlist("crypto", False, False, ["AAPL"], ["MSFT"], rotation_slots=0)
    assert "ACME" not in closed and "MSFT" not in closed and "PEPE-USD" in closed


def test_rotation_reaches_every_coin(monkeypatch):
    stub(monkeypatch)
    seen = set()
    for _ in range(3):
        picked, _ = universe.shortlist("crypto", False, False, [], [], rotation_slots=1, limit=0)
        seen |= {s for s in picked if s.endswith("-USD")}
    assert seen == {"PEPE-USD", "BTC-USD", "DOGE-USD"}


def test_source_credibility_tiers():
    from trader import evidence
    assert evidence.credibility("Google News", "Fed holds rates - Reuters")[0] == 0.95
    assert evidence.credibility("Google News", "Stock soars - The Motley Fool")[0] == 0.35
    assert evidence.credibility("Google News", "XYZ announces partnership - GlobeNewswire")[1].startswith("company press")
    assert evidence.credibility("Reddit public RSS", "to the moon")[0] == 0.2
    assert evidence.credibility("Google News", "Something - Random Blog")[1] == "unknown publisher"
