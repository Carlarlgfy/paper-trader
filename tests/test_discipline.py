"""Discipline rules the code enforces on every bot step (added after live churn on Sep 25-26)."""
from datetime import timedelta

from fastapi.testclient import TestClient

from trader import config, db, discipline, engine, pipeline, web
from tests.test_pipeline_web import create, fakes  # noqa: F401  (fixture)

GOOD = {"long": {"low_confidence": False, "samples": 80}, "short": {"low_confidence": False, "samples": 80}}
THIN = {"long": {"low_confidence": True, "samples": 13}}


def run(step, **kw):
    args = dict(setup_brief=GOOD, evidence_compact={}, facts=[], equity=2500, buying_power=2500, held_value=None,
                locks={}, trims={})
    args.update(kw)
    return discipline.check(step, **args)


def test_thin_odds_block_buys_not_sells():
    assert "too few" in run({"action": "BUY", "symbol": "SENT-USD", "size_pct": 0.2}, setup_brief=THIN)
    assert run({"action": "SELL", "symbol": "SENT-USD"}, setup_brief=THIN) is None


def test_bad_news_must_be_about_the_asset():
    # The real case (Sep 26): a news search for "SENT" returned a general crypto-crime story.
    unrelated = {"symbols": {"SENT-USD": {"news": [{"title": "Man charged in $16 million crypto 'pig butchering' scam",
                                                     "credibility": 0.85, "publisher": "The Block"}]}}}
    buy = {"action": "BUY", "symbol": "SENT-USD", "size_pct": 0.2}
    assert run(buy, evidence_compact=unrelated, name="Sentient") is None
    by_name = {"symbols": {"SENT-USD": {"news": [{"title": "Sentient treasury drained in exploit", "credibility": 0.85}]}}}
    assert "credible bad news" in run(buy, evidence_compact=by_name, name="Sentient")
    lower = {"symbols": {"SENT-USD": {"news": [{"title": "Scam messages sent to users", "credibility": 0.85}]}}}
    assert run(buy, evidence_compact=lower, name="Sentient") is None      # "sent" the word, not SENT the coin


def test_credible_bad_news_blocks_buys_but_chatter_and_rumors_do_not():
    news = {"symbols": {"SENT-USD": {"news": [{"title": "SENT founders charged with fraud", "credibility": 0.85,
                                                "publisher": "CoinDesk"}]}}}
    chatter = {"symbols": {"SENT-USD": {"discussion": [{"title": "SENT is a scam!!", "credibility": 0.2}]}}}
    buy = {"action": "BUY", "symbol": "SENT-USD", "size_pct": 0.2}
    assert "credible bad news" in run(buy, evidence_compact=news) and "CoinDesk" in run(buy, evidence_compact=news)
    assert run(buy, evidence_compact=chatter) is None
    assert run(buy, facts=[{"symbol": "SENT-USD", "facts": ["Unconfirmed rumor of a hack"], "concerns": []}]) is None
    assert "credible bad news" in run(buy, facts=[{"symbol": "SENT-USD", "facts": [],
                                                   "concerns": ["Exchange reports SENT was exploited"]}])
    assert run(buy, facts=[{"symbol": "SENT-USD", "facts": [], "concerns": ["A man was charged in a crypto scam"]}]) is None
    assert run({"action": "SELL", "symbol": "SENT-USD"}, evidence_compact=news) is None      # selling is fine


def test_minimum_trade_size():
    assert "minimum trade" in run({"action": "BUY", "symbol": "X-USD", "size_pct": 0.005})     # $12.50
    assert "minimum trade" in run({"action": "BUY", "symbol": "X-USD", "size_pct": 0.2}, buying_power=10)
    assert "minimum trade" in run({"action": "TRIM", "symbol": "X-USD"}, held_value=40)          # half = $20
    assert run({"action": "SELL", "symbol": "X-USD"}, held_value=12) is None                     # leftovers can go


def test_hold_time_and_one_trim_a_day():
    assert "holding period" in run({"action": "SELL", "symbol": "NEAR-USD"}, locks={"NEAR-USD": 20.5})
    assert "holding period" in run({"action": "TRIM", "symbol": "NEAR-USD"}, locks={"NEAR-USD": 3}, held_value=500)
    assert run({"action": "SELL", "symbol": "LINK-USD"}, locks={"NEAR-USD": 3}) is None
    assert "already trimmed" in run({"action": "TRIM", "symbol": "SENT-USD"}, trims={"SENT-USD": 1}, held_value=500)


def test_bot_buys_and_starting_holdings_are_both_held_ten_days(fakes, clock):  # noqa: F811
    client = TestClient(web.app)
    create(client, locked=True, cash=2000, holdings=[{"symbol": "AAPL", "qty": 1, "avg_cost": 250}])
    fakes["answers"]["strategist"]["steps"] = [
        {"symbol": "MSFT", "action": "BUY", "confidence": 0.8, "reason": "Uptrend", "evidence_ids": []}]
    assert pipeline.run_cycle("manual")["plan"]["steps"][0]["status"] == "FILLED"
    clock.value += timedelta(hours=2)
    with db.session() as con:
        exp = engine.active_experiment(con)
        locks = discipline.hold_locks(con, exp["id"], ["MSFT", "AAPL"])
    hold = config.rules()["bot_discipline"]["min_hold_hours"]
    assert set(locks) == {"MSFT", "AAPL"} and hold - 3 < locks["MSFT"] < hold - 1.9
    fakes["answers"]["strategist"]["steps"] = [
        {"symbol": "MSFT", "action": "SELL", "confidence": 0.8, "reason": "Changed my mind", "evidence_ids": []},
        {"symbol": "AAPL", "action": "SELL", "confidence": 0.8, "reason": "Weak", "evidence_ids": []}]
    msft, aapl = pipeline.run_cycle("manual")["plan"]["steps"]
    assert msft["status"] == "SKIPPED" and "holding period" in msft["message"]
    assert aapl["status"] == "SKIPPED" and "holding period" in aapl["message"]
    clock.set(2026, 10, 12, 14, 0)         # two Mondays later, 10 am ET: past the 10-day hold, market open
    fakes["answers"]["strategist"]["steps"] = [
        {"symbol": "MSFT", "action": "SELL", "confidence": 0.8, "reason": "Target missed", "evidence_ids": []},
        {"symbol": "AAPL", "action": "SELL", "confidence": 0.8, "reason": "Weak", "evidence_ids": []}]
    assert [s["status"] for s in pipeline.run_cycle("manual")["plan"]["steps"]] == ["FILLED", "FILLED"]


def test_a_buy_is_held_for_the_period_it_picked_unless_it_reaches_the_target(fresh_db):
    with db.session() as con:
        discipline.set_hold(con, 1, "NEAR-USD", 20, 6.0, "bought as a 20-day hold")
        assert 479 < discipline.hold_locks(con, 1, ["NEAR-USD"], prices={"NEAR-USD": 5.0})["NEAR-USD"] <= 480
        assert discipline.hold_locks(con, 1, ["NEAR-USD"], prices={"NEAR-USD": 6.1}) == {}   # target reached


def test_ten_day_minimum_unless_five_days_is_exceptional():
    from trader import horizons
    base = {"hold_days": 5, "p_target": 0.30, "ev_pct": 6.0, "low_confidence": False}
    assert not horizons.allowed(base)
    assert horizons.allowed({**base, "p_target": 0.40})
    assert horizons.allowed({**base, "hold_days": 10})
    lad = {"5": {**base, "p_target": 0.40, "ev_per_day_pct": 2.0, "beats_cash": True, "allowed": True},
           "10": {**base, "hold_days": 10, "ev_per_day_pct": 1.0, "beats_cash": True, "allowed": True}}
    assert horizons.best_hold(lad)["hold_days"] == 5
    lad["5"]["allowed"] = False
    assert horizons.best_hold(lad)["hold_days"] == 10


def test_shorts_are_only_suggested():
    assert "never placed" in run({"action": "SHORT", "symbol": "SPY"})


def test_limits_come_from_the_rules_file():
    lim = config.rules()["bot_discipline"]
    assert lim == {"min_hold_hours": 240, "hold_days_choices": [5, 10, 20, 30], "min_hold_days": 10,
                   "suggest_shorts_only": True, "five_day_only_if": {"min_p_target": 0.35, "min_ev_pct": 5.0},
                   "rebuy_cooloff_hours": 72, "trims_per_symbol_per_day": 1,
                   "min_trade_dollars": 25, "block_thin_odds": True, "red_flag_min_credibility": 0.5,
                   "stop_from_odds": True, "max_stop_pct": 0.25}



def test_tabs_see_the_same_bad_news_the_bot_saw(fakes, clock):  # noqa: F811
    import json
    client = TestClient(web.app)
    create(client)
    with db.session() as con:
        exp = engine.active_experiment(con)
        ev = {"compact": {"symbols": {"RAY-USD": {"news": [{"title": "Exploit bleeds Raydium DEX of $1.3 million",
                                                            "credibility": 0.65, "publisher": "Yahoo Finance"}]}}}}
        con.execute("INSERT INTO cycles(id,started_at,status,experiment_id,evidence_snapshot) VALUES('c1',?,'OK',?,?)",
                    (config.now_iso(), exp["id"], json.dumps(ev)))
        assert discipline.recent_red_flags(con, exp["id"], "RAY-USD", "Raydium")
        assert discipline.recent_red_flags(con, exp["id"], "UNI-USD", "Uniswap") == []


def test_no_buying_back_within_a_day_of_a_sale_even_after_a_stop_loss(fakes, clock):  # noqa: F811
    client = TestClient(web.app)
    exp_id = create(client, cash=2000)
    with db.session() as con:                       # the real case: a stop-loss sold MSFT, then the bot wants it back
        con.execute("INSERT INTO orders(cycle_id,ts,symbol,side,qty,price,notional,status,reason,experiment_id,trigger,"
                    "filled_at) VALUES('x',?, 'MSFT','SELL',1,500,500,'FILLED','Stop-loss',?, 'stop_loss', ?)",
                    (config.now_iso(), exp_id, config.now_iso()))
    clock.value += timedelta(minutes=11)
    fakes["answers"]["strategist"]["steps"] = [
        {"symbol": "MSFT", "action": "BUY", "confidence": 0.8, "reason": "Still a good setup", "evidence_ids": []}]
    st = pipeline.run_cycle("manual")["plan"]["steps"][0]
    assert st["status"] == "SKIPPED" and "sold less than" in st["message"]
    assert config.rules()["bot_discipline"]["rebuy_cooloff_hours"] < 96
    clock.set(2026, 9, 28, 14, 0)          # the next Monday, 10 am ET: past the window, and the market is open
    assert pipeline.run_cycle("manual")["plan"]["steps"][0]["status"] == "FILLED"


def test_stops_follow_the_odds_and_cap_at_25_percent(fresh_db, clock):
    from trader import rules
    with db.session() as con:
        assert discipline.set_stop(con, 1, "NEAR-USD", 5.00, 16.3, "odds") == 4.185         # 16.3% under the buy
        assert discipline.set_stop(con, 1, "WILD-USD", 1.00, 60.0, "odds") == 0.75          # never looser than 25%
        pos = {"NEAR-USD": {"qty": 100, "avg_cost": 5.44}, "LINK-USD": {"qty": 10, "avg_cost": 14.0},
               "WILD-USD": {"qty": 0, "avg_cost": 1.0}}
        stops = discipline.stop_levels(con, 1, pos, 0.07)
        assert stops["NEAR-USD"]["stop"] == 4.185
        assert abs(stops["LINK-USD"]["stop"] - 14.0 * 0.93) < 1e-9                          # none set yet: flat %
        assert "WILD-USD" not in stops and not con.execute(
            "SELECT 1 FROM position_stops WHERE symbol='WILD-USD'").fetchone()                 # closed: forgotten
    quotes = {"NEAR-USD": {"price": 5.01}}                     # the real dip that used to trigger the flat 7% stop
    assert rules.protective_exits(pos, quotes, {"stop_loss_pct": 0.07}, stops) == []
    assert rules.protective_exits(pos, {"NEAR-USD": {"price": 4.10}}, {"stop_loss_pct": 0.07}, stops)[0]["stop"] == 4.185



def test_a_sale_only_meant_to_fund_a_blocked_buy_is_skipped(fakes, clock):  # noqa: F811
    # The real case (Sep 28): the bot sold all NEAR "to free a spot for SENT", then SENT was blocked (thin odds).
    client = TestClient(web.app)
    exp_id = create(client, cash=100, holdings=[{"symbol": "AAPL", "qty": 1, "avg_cost": 250}])
    with db.session() as con:                    # MSFT was sold an hour ago: code won't buy it back yet
        con.execute("INSERT INTO orders(cycle_id,ts,symbol,side,qty,price,notional,status,reason,experiment_id,trigger,"
                    "filled_at) VALUES('x',?, 'MSFT','SELL',1,500,500,'FILLED','earlier',?, 'model', ?)",
                    (config.now_iso(), exp_id, config.now_iso()))
    clock.value += timedelta(hours=1)
    fakes["answers"]["strategist"]["steps"] = [
        {"symbol": "AAPL", "action": "SELL", "confidence": 0.7, "reason": "Sell AAPL to free cash for MSFT",
         "evidence_ids": []},
        {"symbol": "MSFT", "action": "BUY", "confidence": 0.8, "reason": "Uptrend", "evidence_ids": []}]
    sell, buy = pipeline.run_cycle("manual")["plan"]["steps"]
    assert buy["status"] == "SKIPPED" and sell["status"] == "SKIPPED" and "was blocked" in sell["message"]


def test_starting_holdings_stop_is_under_todays_price_not_the_old_cost(fresh_db):
    """Sep 29: LINK bought at $15.23 and worth $14.51 at the rebuild was sold at once by a stop 4% under $15.23."""
    from trader import experiments, ledger
    with db.session() as con:
        quotes = {"LINK-USD": {"price": 14.51, "instrument_type": "CRYPTOCURRENCY", "quote_ts": config.now_iso(),
                               "exchange": "CCC", "name": "Chainlink"}}
        exp_id = experiments.create(con, {"name": "t", "cash": 25, "holdings": [
            {"symbol": "LINK-USD", "asset": "crypto", "qty": 22.8728, "avg_cost": 15.23}]}, quotes)
        pos = ledger.positions(con, exp_id)
        stop = discipline.stop_levels(con, exp_id, pos, 0.04)["LINK-USD"]
    assert stop["stop"] < 14.51 and "when you added it" in stop["basis"]


def test_shorts_that_only_drift_are_not_suggested():
    from trader import horizons
    x = {"hold_days": 30, "direction": "short", "p_target": 0.0, "p_stop": 0.42, "ev_pct": 9.2, "beats_cash": True,
         "low_confidence": False}
    board = horizons.board([{"symbol": "ORCA-USD", "ladder_short": {"30": x}}], key="ladder_short")
    assert board["30"] == [] and horizons.top_short(board) is None
    good = {**x, "p_target": 0.35, "p_stop": 0.2}
    board = horizons.board([{"symbol": "BTC-USD", "ladder_short": {"30": good}}], key="ladder_short")
    assert horizons.top_short(board)["symbol"] == "BTC-USD"
