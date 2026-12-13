"""Event contracts: buy at ask, fees, mark at bid, sell early, settle $1/$0."""
import pytest

from trader import db, ledger, predictions

M = {"ticker": "KXTEST-26", "title": "Will it rain?", "choice": "", "yes_bid": 0.40, "yes_ask": 0.42, "no_bid": 0.57,
     "no_ask": 0.59, "volume": 1000, "volume_24h": 100, "close_time": None, "status": "active", "result": ""}


def acct(con, clock, cash=100):
    from tests.test_ledger_rules import make_experiment
    return make_experiment(con, clock, cash)


def test_buy_yes_then_settle_win(fresh_db, clock, monkeypatch):
    state = dict(M)
    monkeypatch.setattr(predictions, "market", lambda t: dict(state))
    with db.session() as con:
        exp, plan = acct(con, clock)
        sym = predictions.make_symbol("KXTEST-26", "YES")
        o = predictions.order(con, exp, plan, sym, "BUY", 10)
        pf = ledger.portfolio(con, exp["id"])
        assert o["status"] == "FILLED" and pf["cash"] == pytest.approx(100 - 4.20 - 0.20)
        state.update(result="yes", status="finalized")
        predictions._settle_checked.clear()
        out = predictions.refresh(con, exp, plan)
        pf = ledger.portfolio(con, exp["id"])
    assert out[0]["result"] == "yes" and pf["positions"] == []
    assert pf["cash"] == pytest.approx(100 - 4.20 - 0.20 + 10.00)


def test_sell_early_and_losing_side(fresh_db, clock, monkeypatch):
    state = dict(M)
    monkeypatch.setattr(predictions, "market", lambda t: dict(state))
    with db.session() as con:
        exp, plan = acct(con, clock)
        no = predictions.make_symbol("KXTEST-26", "NO")
        predictions.order(con, exp, plan, no, "BUY", 5)
        state.update(no_bid=0.70)
        s = predictions.order(con, exp, plan, no, "SELL", None)
        assert s["status"] == "FILLED" and s["realized_pnl"] == pytest.approx(5 * (0.70 - 0.59), abs=0.01)
        too_many = predictions.order(con, exp, plan, predictions.make_symbol("KXTEST-26", "YES"), "BUY", 1000)
    assert too_many["status"] == "REJECTED" and "Cash available" in too_many["message"]
