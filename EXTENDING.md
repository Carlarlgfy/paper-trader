# Extending the paper trader

Each concern lives in its own module under `trader/`, so most changes touch one file plus a test.

| I want to… | Edit | Notes |
|---|---|---|
| Add a technical indicator | `trader/ta.py`: write the function, call it in `analyze()`, then expose it in `brief()` | `brief()` is what the models see; keep it compact |
| Add or re-weight a strategy signal | `trader/ta.py` → `strategies()` | Add a signal in [-1, 1] with a one-line `why`, and give it a weight in each regime |
| Change the odds model (targets, stops, horizon) | `trader/setups.py` → `K_TARGET`, `K_STOP`, `HORIZON` | Everything downstream uses the setup output |
| Add a data source (sentiment, on-chain, etc.) | `trader/context.py` → `market_context()` | Cache it, and put failures in `unavailable` instead of guessing |
| Change how much a news source is trusted | `trader/evidence.py` → `CREDIBILITY` | Scores run from 0 to 1 |
| Add a whole new analysis tool | Register it in `trader/tools.py` → `TOOLS`, then call it in `trader/pipeline.py` behind `tools.enabled("name")` | It shows up as a switch in Pro → Analysis tools |
| Change what a model is asked | `trader/llm.py` → the `*_PROMPT` strings and `*_schema()` | Schemas bound the output, so models can't ramble or loop |
| Swap which model runs a step | Pro → Models (no code needed) | `scripts/model_bakeoff.py` scores candidate critics |
| Change risk behavior | `trader/plans.py` → `DIAL` (Auto) and `TEMPLATES` | The rules engine enforces whatever the plan says |
| Change a Robinhood rule, fee or list | `rules/robinhood_2026-09.json` | Coins, fees, margin, futures contracts, prediction categories |
| Add a tradable instrument type | Rules JSON, then `trader/rules.py` (checks), `trader/engine.py` (fill), `trader/ledger.py` (accounting) | Copy the futures or prediction-market pattern |
| Change what the bot remembers during the day | `trader/memory.py` → `remember_cycle()` (what's filed) and `recall()` (what's reread) | Notes are capped at 300 characters; recall has a character budget |
| Change how much a model may be sent | `trader/llm.py` → `STAGE_OPTIONS` (`num_ctx`, `num_predict`), `CTX_CAP`, `DROPPABLE`, `PROTECTED` | `fit()` grows the window, then trims the lowest-ranked items; trims are logged as CONTEXT events |
| Change the Crypto Report (coverage, recommendation rules, hindsight window) | `trader/crypto_report.py` → `recommend()`, `hindsight()`, `build()`; the write-up prompt is `CRYPTO_REPORT_PROMPT` in `llm.py` | Rebuild interval: `crypto_report_minutes` in the config |
| Change Buzz (sources, coin names, scoring) | `trader/buzz.py` → `REDDIT`, `NEWS`, `ALIASES`, `GENERIC_NAMES`, `NO_BARE_TICKER`, `build()` | Interval: `buzz_minutes` in the config. Test it against prices with `scripts/buzz_check.py` |
| Change how the AI reads the chatter | Prompt `BUZZ_READ_PROMPT` and `BuzzRead` in `llm.py`; which coins (`READ_TOP`, `READ_RISING`, `READ_MAX`), the "already ran" limits (`RAN`) and the rules code enforces on the call in `buzz.read_coin()` | The strategist and critic get it as `features.<symbol>.buzz_read` (`pipeline.py`) |
| Change what is collected all day, or the nightly boil-down | `trader/harvest.py` (streams, `WHALE_USD`, `SAMPLE_*`, `process()`); runs as `systemd/thebrain-paper-trader-harvest.service` | Raw files live in `data/raw/<UTC day>/` only until that day is processed |
| Change the daily deep read | `trader/deep.py`; prompt `DEEP_READ_PROMPT` and `DeepRead` in `llm.py` (stage `deep_reader`, the analyst model) | Runs between cycles when at least `DEEP_READ_ROOM_MINUTES` remain (`scheduler.py`) |
| Try a coin-picking rule on years of history | `scripts/backtest_quiet.py` (rule thresholds: `quiet_coins` in the rules JSON; `--set key=value` to try others) | Uses the bot's own target/stop and costs; compare with buying Bitcoin and holding |
| Time a new job and show estimates | `trader/timing.py` → `record(job, seconds, conditions)` and `estimate(job, conditions, match=..., per=...)` | Add a first guess to `DEFAULT_SECONDS`; it appears in Pro → How long things take once listed in `/api/timings` |
| Change the Daily wrap (news feeds, story ranking, time of day) | `trader/daily_wrap.py` → `FEEDS`, `relevance()`, `rank()`, `RECAP`; prompt `DAILY_WRAP_PROMPT` in `llm.py` | Time of day: `daily_wrap_hour_et` in the config |
| Change Top trades RN (sizing, what counts as blocked) | `trader/top_trades.py`; the buy/short call itself is `crypto_report.recommend()` and each row is `daily.trade_row()` | One call and one row builder keep every tab consistent |
| Change how hand edits are accounted | `trader/experiments.py` → `adjust_holdings()`, `ledger.transfer_asset()/transfer_cash()/flows()` | Transfers adjust day-open equity, reports, goal and benchmarks |
| Change screenshot import (image size, what counts as a mismatch) | `trader/image_import.py` → `MAX_SIDE`, `check()`; the reading prompt is `IMAGE_PORTFOLIO_PROMPT` in `llm.py` | Test with real screenshots: at 1024 px a real one read all 7 holdings exactly in under a minute |
| Change the discipline rules (hold time, trims, minimum trade, thin odds, bad-news words) | `rules/robinhood_2026-09.json` → `bot_discipline`; logic in `trader/discipline.py` | The daily trade limit is `daily_trade_limit` in the config (Pro → Settings); a portfolio's own limit wins |
| Change the screen | `trader/static/index.html`, `app.js`, `app.css` | Colors and text size are CSS variables at the top of `app.css` |
| Change simulated Hyperliquid perps (fees, leverage caps, stops, liquidation, funding) | `rules/robinhood_2026-09.json` → `hyperliquid`; positions and funding in `trader/perps.py`; checks in `rules.evaluate_perp()`; fills and exits in `engine.place_perp()` / `run_perp_exits()` | A portfolio with focus `hyperliquid` runs the usual coin analysis and `pipeline._execute_step` turns each step into an `HL:<COIN>` perp order. Discipline is filed under the perp symbol |
| Pull Hyperliquid data or backtest perp rules | `trader/hl_data.py` (Hyperliquid's free API, plus 0xArchive with a credit budget); `scripts/backtest_hl.py` / `trader/hl_backtest.py` | `scripts/hl_smoke.py` checks the connection and the 0xArchive key without printing it |

## The cycle (`trader/pipeline.py` → `run_cycle`)

1. Scan (`universe.py`): every US stock plus all 89 Robinhood coins, holdings first.
2. Technicals (`ta.py`) and measured odds (`setups.py`) on about 20 candidates; the best ~10 continue.
3. Evidence (`evidence.py`) and market context (`context.py`).
4. Facts: the extractor model.
5. Chart images (`charts.py`), read by the vision model.
6. Strategy: the strategist model, with today's memory notes (`memory.py`); the risk dial comes from `plans.py`.
7. Critic: reviews each step.
8. Execute: `rules.py` → `engine.py` / `orders.py` → `ledger.py`. Then the cycle is filed into memory.

Every step is bounded (fixed schema, output length, timeout and one retry), and every model input goes through `llm.fit()` so it fits the model's context window. A failed optional tool is simply skipped.

## Workflow

```bash
.venv/bin/python -m pytest -q     # run all tests
scripts/deploy.sh                 # test, copy to the Brain, test there, back up, restart
```
