# TheBrain Paper Trader (v2)

A local-AI **paper-trading** bot that runs on the Brain (Ubuntu mini PC). It follows Robinhood Agentic-account rules and is built so you can learn by watching it trade. Simulated money only: no brokerage credentials and no live-order path exist in this code (`tests/test_pipeline_web.py::test_paper_only_invariant`).

Roadmap and rationale: `../AI Paper Trader Implementation Plan/TheBrain_Paper_Trader_Roadmap_v2_Robinhood_Ready.pdf`.

## Daily use

- **Open it:** double-click the *TheBrain AI Paper Trader* icon on the Brain's desktop (http://127.0.0.1:8765). From the Mac, run `ssh -L 8765:127.0.0.1:8765 brain` and then open http://127.0.0.1:8765.
- **Start / Pause:** use the big button at the top right. Pausing stops new orders, and a cycle that is already running finishes without trading.
- **New experiment:** go to the Experiment tab and click *New experiment…* (pause first). Enter fake cash, optional holdings, a goal and one of three plans. The old experiment is archived read-only and nothing is deleted.
- **Why did it do that?** Tap any decision to see the analyst's thesis, the critic's verdict, every rules-engine check and the fill.
- **Phone alerts (optional):** in Pro → Settings, set an [ntfy](https://ntfy.sh) topic URL. It can be a self-hosted ntfy on the Brain or a hard-to-guess ntfy.sh topic. Note that ntfy.sh is a public third-party server.

## How a cycle works (every 30 min in market hours)

1. **Prices:** quotes and 15-minute bars from Yahoo's public endpoint (no account needed; data may be delayed).
2. **Evidence:** news (Google/Yahoo RSS), Reddit RSS, SEC EDGAR filings, VIX and the 10-year yield. Missing sources are marked unavailable.
3. **Models:** qwen3.5:9b extracts facts, gpt-oss:20b proposes BUY/SELL/HOLD with a confidence, and the critic (qwen2.5-coder:14b) reviews trades only and can veto them. Each model unloads before the next one loads (`keep_alive: 0`).
4. **Rules engine** (`trader/rules.py`, plain code): market hours and holidays, fresh quote, the $1 minimum and eligible instrument, long-only, cash-account settlement (T+1), your daily trade cap, the plan's confidence, position-size and max-position limits, and the daily loss breaker. Order size is computed here, never by a model.
5. **Paper broker** (`trader/engine.py`): fills at the quote plus 2–5 bps simulated spread/slippage. Orders placed after hours are queued for the open and re-checked. Stop-losses run every minute without any model.
6. **Benchmarks:** *SPY buy-and-hold* and a *simple no-AI rule* run with the same money, fill model and limits, so you can see whether the AI adds value.
7. **4:30 pm ET:** a daily report card that reconciles to the cent, plus a short lesson from the local coach model.

Robinhood facts live in `rules/robinhood_2026-09.json`. Re-verify them before any real-money step.

## Develop and deploy (from the Mac)

```bash
cd "~/Desktop/Trading Bot/paper-trader"
.venv/bin/python -m pytest -q        # all tests
scripts/deploy.sh                    # test, rsync to the Brain, test there, back up the DB, restart, health-check
```

Nightly backups run at 02:30 into `~/paper-trader/data/backups/` (30 kept), through `thebrain-paper-trader-backup.timer`.

Logs: `ssh brain 'journalctl --user -u thebrain-paper-trader.service -n 100 --no-pager'`

## Layout

| Path | What |
|---|---|
| `trader/market_calendar.py` | NYSE holidays and early closes (cross-checked against `exchange_calendars` for 2016–2030) |
| `trader/rules.py` | Robinhood parity rules and plan limits (pure functions) |
| `trader/ledger.py` | Cash ledger with settlement, FIFO lots, marks, snapshots |
| `trader/engine.py` | Order placement, queued orders, stop-losses (paper broker) |
| `trader/pipeline.py` | One analysis cycle (3 local models) |
| `trader/llm.py` | Ollama calls, JSON schemas, prompts |
| `trader/experiments.py`, `plans.py`, `goals.py` | Experiments, the three plans, goal math |
| `trader/benchmarks.py`, `reports.py` | SPY/simple-rule shadows, daily report card |
| `trader/scheduler.py`, `web.py`, `static/` | Background jobs, API, dashboard |

## Not built yet (Roadmap v2)

- M5: universe scanner beyond the watchlist; FinBERT headline scoring.
- M6: model bake-off for the critic (currently a coding model); calibration charts.
- M7: the Robinhood bridge (read-only → shadow → approve → small auto). It must be a separate, gated service, and only after 8+ weeks of clean paper results.
