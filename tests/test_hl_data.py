"""Hyperliquid data: public /info parsing, 0xArchive key handling, credit budget, retries, paging and fallback."""
import io
import json
import os
import urllib.error

import pytest

from trader import config, hl_data

KEY = "0xa_test_key_never_shown"


class Resp(io.BytesIO):
    def __init__(self, body, headers=None):
        super().__init__(json.dumps(body).encode())
        self.headers = headers or {}


class Net:
    """Stands in for the network: hands out queued responses and records every request."""

    def __init__(self, *responses):
        self.responses, self.requests = list(responses), []

    def __call__(self, req, timeout):
        self.requests.append(req)
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def http_error(status, body, headers=None):
    return urllib.error.HTTPError("https://api.0xarchive.io/v1/x", status, "err", headers or {},
                                  io.BytesIO(json.dumps(body).encode()))


@pytest.fixture
def net(monkeypatch):
    def install(*responses):
        n = Net(*responses)
        monkeypatch.setattr(hl_data, "_open", n)
        return n
    monkeypatch.setattr(hl_data.time, "sleep", lambda s: None)
    monkeypatch.delenv("OXARCHIVE_API_KEY", raising=False)
    return install


@pytest.fixture
def key(monkeypatch):
    monkeypatch.setenv("OXARCHIVE_API_KEY", KEY)


CREDITS = {"x-credits-limit": "50000", "x-credits-used": "120", "x-credits-remaining": "49880",
           "x-credits-reset": "1793491200"}


def test_book_parses_levels_and_spread(net):
    n = net(Resp({"coin": "BTC", "time": 1792685512442, "levels": [
        [{"px": "100.0", "sz": "2", "n": 1}, {"px": "99.5", "sz": "1", "n": 2}],
        [{"px": "100.2", "sz": "3", "n": 1}]]}))
    b = hl_data.book("BTC")
    assert (b["bid"], b["ask"], b["mid"]) == (100.0, 100.2, pytest.approx(100.1))
    assert b["spread_bps"] == pytest.approx(19.98, abs=0.01) and len(b["bids"]) == 2
    assert json.loads(n.requests[0].data) == {"type": "l2Book", "coin": "BTC"}


def test_perp_contexts_skip_delisted(net):
    net(Resp([{"universe": [{"name": "BTC", "szDecimals": 5, "maxLeverage": 40},
                            {"name": "OLD", "szDecimals": 0, "maxLeverage": 3, "isDelisted": True}]},
              [{"markPx": "81701.0", "funding": "0.0000125", "openInterest": "44274.1", "dayNtlVlm": "3.3e9"},
               {"markPx": "1"}]]))
    ctx = hl_data.perp_contexts()
    assert list(ctx) == ["BTC"]
    assert ctx["BTC"]["funding_hourly"] == 0.0000125 and ctx["BTC"]["max_leverage"] == 40


def test_no_key_refuses_without_calling_the_network(net):
    n = net()
    with pytest.raises(hl_data.ArchiveError) as e:
        hl_data.archive("hyperliquid/orderbook/BTC")
    assert e.value.code == "no_key" and n.requests == []
    assert hl_data.key_status() == "missing"


def test_key_goes_only_in_the_header_and_credits_are_recorded(net, key):
    n = net(Resp({"success": True, "data": {"mid_price": "100"}, "meta": {"request_id": "r1"}}, CREDITS))
    data, meta = hl_data.archive("hyperliquid/orderbook/BTC", {"depth": 1})
    req = n.requests[0]
    assert data == {"mid_price": "100"} and meta["request_id"] == "r1"
    assert req.get_header("X-api-key") == KEY and KEY not in req.full_url
    assert hl_data.usage()["remaining"] == 49880
    assert KEY not in (config.data_dir() / "oxarchive_usage.json").read_text()
    assert hl_data.key_status() == "set (environment)"


def test_key_from_secrets_file_must_be_private(net, data_dir):
    path = config.secrets_path()
    config.write_json(path, {"oxarchive_api_key": KEY}, secret=True)
    assert hl_data.archive_key() == KEY and hl_data.key_status() == "set (secrets.json)"
    os.chmod(path, 0o644)
    with pytest.raises(hl_data.ArchiveError) as e:
        hl_data.archive_key()
    assert e.value.code == "insecure_key_file" and KEY not in str(e.value)
    assert hl_data.key_status() == "refused (insecure_key_file)"


def test_budget_reserve_stops_calls_until_reset(net, key, clock):
    config.write_json(config.data_dir() / "oxarchive_usage.json",
                      {"remaining": 1500, "reset": int(clock().timestamp()) + 3600})
    n = net()
    with pytest.raises(hl_data.ArchiveError) as e:
        hl_data.archive("hyperliquid/orderbook/BTC")
    assert e.value.code == "budget" and n.requests == []
    clock.set(2026, 9, 24, 16, 0)          # past the reset time
    assert hl_data.budget_ok()


def test_rate_limit_retries_once_then_succeeds(net, key):
    n = net(http_error(429, {"error_code": "rate_limited", "error": "slow down", "retry_after": 1}),
            Resp({"success": True, "data": [], "meta": {}}))
    assert hl_data.archive("hyperliquid/orderbook/BTC") == ([], {})
    assert len(n.requests) == 2


def test_out_of_credits_is_not_retried_and_blocks_later_calls(net, key):
    n = net(http_error(429, {"error_code": "insufficient_credits", "error": "monthly credits used",
                             "request_id": "abc"}))
    with pytest.raises(hl_data.ArchiveError) as e:
        hl_data.archive("hyperliquid/trades/BTC")
    assert e.value.code == "insufficient_credits" and "abc" in str(e.value) and len(n.requests) == 1
    assert not hl_data.budget_ok()


def test_bad_key_is_not_retried_and_not_echoed(net, key):
    n = net(http_error(401, {"error_code": "unauthorized", "error": "Invalid API key"}))
    with pytest.raises(hl_data.ArchiveError) as e:
        hl_data.archive("hyperliquid/orderbook/BTC")
    assert e.value.code == "unauthorized" and len(n.requests) == 1 and KEY not in str(e.value)


def test_history_follows_cursor_and_stops_at_page_cap(net, key):
    page = lambda cur: Resp({"success": True, "data": [{"i": cur}], "meta": {"next_cursor": f"c{cur + 1}"}})
    n = net(page(0), page(1), page(2))
    rows = hl_data.archive_history("trades", "BTC", 1, 2, max_pages=3)
    assert rows == [{"i": 0}, {"i": 1}, {"i": 2}]
    assert "cursor=c1" in n.requests[1].full_url and "start=1" in n.requests[0].full_url


def test_candles_use_archive_when_keyed(net, key):
    net(Resp({"success": True, "meta": {"next_cursor": None}, "data": [
        {"timestamp": "2026-10-01T00:00:00Z", "open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": 10}]}))
    out = hl_data.candles("BTC", "1h", 0)
    assert out["source"] == "0xArchive" and out["bars"][0]["c"] == 1.5


def test_candles_fall_back_to_hyperliquid_without_key(net):
    n = net(Resp([{"t": 1792684800000, "T": 1792688399999, "o": "1", "h": "2", "l": "0.5", "c": "1.5",
                   "v": "10", "n": 7}]))
    out = hl_data.candles("BTC", "1h", 0, 1)
    assert out["source"] == "Hyperliquid public API" and out["fallback"] == "no_key"
    assert out["bars"][0] == {"t": "2026-10-22T16:00:00+00:00", "o": 1.0, "h": 2.0, "l": 0.5, "c": 1.5,
                              "v": 10.0, "trades": 7}
    assert json.loads(n.requests[0].data)["req"] == {"coin": "BTC", "interval": "1h", "startTime": 0, "endTime": 1}
