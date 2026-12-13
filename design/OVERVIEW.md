# TheBrain Paper Trader: high-level overview

*Living design document. Last updated 20 October 2026.*

## What this is

A **Robinhood paper-trading simulator run by AI models on my own computer** ("the Brain", an Ubuntu mini PC). It trades fake money under Robinhood's real rules so I can:

1. **Learn to invest** by watching a disciplined bot analyze, decide and explain every trade.
2. **Test whether local AI models can run a trading bot**, measured against simple benchmarks.
3. **Prepare for a later step:** the same decision pipeline could drive a real Robinhood account through Robinhood's official AI-agent connection (the Agentic Trading MCP). That only happens after weeks of clean paper results, as a separate, gated service.

Everything runs locally: open-source models through Ollama, free public market data, and no paid APIs or cloud AI. Paper money only.

## What it can trade (Robinhood's menu only)

| Asset | How it's simulated |
|---|---|
| US stocks and ETFs (including bond, leveraged and inverse ETFs) | Fractional, market/limit/stop/stop-limit/trailing-stop orders, T+1 settlement |
| Crypto (Robinhood's 89 US coins) | 24/7, fractional, spread-based cost |
| Options on stocks/ETFs, and SPX/XSP/NDX/RUT index options | Long calls and puts, whole contracts, model prices (Black-Scholes), fees, expiration |
| Futures (a subset of Robinhood's CME lineup, including micro Bitcoin and Ether) | Margin, 1-tick slippage, fees, CME session hours |
| Margin and short selling (Robinhood Gold terms) | 2x buying power, maintenance, margin calls, interest, borrow fees |
| Prediction markets (Kalshi, in Robinhood's categories) | Manual only; also used as an analysis signal |
| Recurring buys | Daily, weekly, biweekly or monthly |

Rules, fees and lists live in one editable file: `rules/robinhood_2026-09.json`.

## How I use it

1. Open the desktop icon. It asks **which portfolio to run**.
2. Build or pick a portfolio: cash, stocks, bonds and crypto, plus a **goal and a date**, and a focus (crypto, balanced or stocks). The fastest way is **Fill from Robinhood screenshots**:
   - the Brain's own vision model reads the pictures (about a minute each);
   - code checks every symbol and price against live quotes, and checks that everything adds up to the total shown;
   - I review it all before it's used.

   The easy way is the **Shared Images** folder: *Trading Bot/Shared Images* on the Mac and *Shared Images* on the Brain's desktop stay in sync automatically, both ways. Files are only ever added or updated, never deleted by the sync. New Robinhood screenshots dropped there become a checked portfolio (read once each), and a Mac notification reports the result. Screenshots can also be dragged into the builder (*Open Paper Trader on this Mac*).
3. Press **Start**. The bot runs by itself: a new analysis starts every 15 minutes by default (settable in Pro), during market hours and around the clock for crypto. One analysis takes about 7–8 minutes on the Brain.
4. Watch the **Home** plan card, **Top trades RN**, **Daily trades**, **Daily analysis**, the **Crypto report**, **Buzz**, the **Trade log**, and the evening **report card**. I can also trade by hand from the **Trade** ticket.
5. To change things mid-run:
   - **Change goal** moves the target without restarting.
   - **Edit holdings** (the button on Home pauses the bot for you; **Save and analyze now** resumes it and starts a fresh cycle) adds or removes stocks, bonds, crypto or cash. These count as transfers in or out at today's prices, not trades: they never show up as the bot's profit or loss, and the goal keeps the same percentage. The bot re-analyzes as soon as I press Start.

## How it decides: four rounds, eight fixed steps

| Round | Steps | Who | Narrows to |
|---|---|---|---|
| 1. Scan everything | Score every US stock and every Robinhood coin for movement and liquidity; holdings first | Code | ~20 |
| 2. Measure | Technicals (RSI, MACD, ADX, Bollinger, Donchian, patterns, regimes, 5 strategies) and measured odds from each asset's own history | Code | ~10 |
| 3. Understand | News and filings weighted by source credibility, prediction-market odds, funding, Fear & Greed; the fact-reader model; chart images read by a vision model | Local AI | ~10, summarized |
| 4. Decide | The strategist picks up to 4 steps versus holding cash; the critic reviews each one; code sizes with half-Kelly and enforces every rule | Local AI + code | 0-4 trades |

**Principles**
- Code does the math, and the models do the judgment. Models never size orders or touch money.
- Every step is bounded: fixed output shape, length limit, timeout and one retry. If a step still fails, the bot holds.
- Cash is an asset: a trade must beat what cash earns after costs.
- The **risk dial** (Auto strategy) rises when time is short or the account is behind, and falls when the goal is reached. At high risk it concentrates: fewer positions, larger ones, and futures only when there's cash for the margin.
- The critic reviews every step that adds risk (buys, shorts, options). Exits go straight to the rules engine.
- **Discipline rules, enforced by code** (added after two days of live paper trading showed too much in-and-out trading):
  - At most **4 bot trades a day**, buys and sells together; stop-losses are always allowed.
  - **Trade as little as possible** (every crypto trade loses about 0.3% to the spread each way): holding is the default.
  - The bot can't sell what it bought itself in the last **3 days**, and can't buy back what it sold for **3 days**.
  - Each position's stop-loss sits where its odds assumed (about two normal daily moves below the buy, at most 25%).
  - The planner is told which coins it can't buy right now, and a sale meant only to fund a blocked buy is skipped.
  - At most **one trim per holding per day**.
  - No buys on odds with **fewer than 20 past examples**.
  - No buys when **credible sources report a scam, fraud, charges, a hack or a delisting**.
  - No buys or trims **under $25**.
- Everything is logged and explainable ("Why?" on every decision).

## The Crypto Report (every coin, every 2 hours)

Code analyzes **every Robinhood coin**, not just the ~10 the trading cycle focuses on. For each coin it computes:
- technicals, measured odds and expected value;
- how closely it follows Bitcoin;
- the best buy and the best short that were possible in the last 24 hours, after costs, in hindsight.

A coin can't be shorted on Robinhood; Bitcoin and Ether can, through micro futures. Each coin gets a call (buy, short via futures, sell/avoid, or watch) under the same rules the bot uses. One small-model call writes the day's summary from the compressed numbers.

The bot's scan then gives its analysis seats to coins with real setups first, instead of just the biggest movers.

**Daily wrap (every evening at 8 PM Eastern).** This covers the last 24 hours: the best and worst coins, the best moves in hindsight, and the up-to-5 news stories that most likely moved the market, each summarized in one sentence. The stories are ranked by code, not picked by the AI's gut:
1. It reads ~230 headlines from crypto newsrooms and Google News (crypto and U.S. macro).
2. It merges the same story across outlets.
3. It measures the extra price move right after each story: the move after minus the move before, so a steady all-day slide earns no story credit.
4. It weights each story by source credibility and relevance to crypto, and marks down price recaps and opinion pieces.

The AI then picks from that ranked list by ID, so it can't invent a story. It must say "likely", because timing suggests cause but doesn't prove it.

## Buzz (every coin, every 2 hours)

Crypto news and pumps often start on X (Twitter), but X has no free access. So the **Buzz** tab measures what Crypto Twitter excitement leaves behind, for every Robinhood coin, with no account or key:
- **chatter:** Reddit posts on the crypto boards, plus how many different Bluesky accounts posted about it (a spam bot counts once);
- **news:** headlines on CoinDesk, Cointelegraph, Decrypt, The Block and Watcher.Guru (which relays breaking X news);
- **searches:** its place on CoinGecko's trending list;
- **volume:** 24-hour volume versus its own past week;
- **leverage:** the 24-hour change in futures open interest (OKX), plus the funding rate.

Each part is ranked against all the other coins (0 to 100), and Buzz is their average.

**The AI reads the chatter, it doesn't just count it.** For the coins that matter (holdings, the most talked-about, the fastest-rising; up to 18 per round), the local model reads every post and headline together with the coin's technicals and measured odds, and works through: what people say, the real catalyst, hype signs (bots, promotion, posts that only repeat the price), red flags, whether the move is already priced in, and whether the technicals agree. It ends with a call: consider buying, watch, don't chase, or avoid. **Popular or already pumped is never a reason to buy by itself**, and code holds the model to that: "consider buying" needs organic or news-driven chatter, a real catalyst, an early or building stage and technicals that aren't against it, and a coin that already ran (up 20% in a day, 40% in a week, 50% in 20 days, or overbought) becomes "don't chase" when the move is priced in or its odds don't beat cash. Reads run between trading cycles, a few coins at a time (about 30 seconds each).

The strategist and the critic see each shortlisted coin's read, the critic vetoes buys that rest on a past pump or hype, and coins read as "consider buying" get a seat on the shortlist. Everything is logged, and `scripts/buzz_check.py` tests whether high or rising buzz really comes before moves that beat Bitcoin.

**Daily deep read: maximum information, every coin, every day.** A separate service (`trader/harvest.py`) runs all day and takes in about 20 GB a day for free, with no accounts:
- every trade and every order-book change on Coinbase for the 80 Robinhood coins it lists (OKX for the other 6);
- the whole Bluesky firehose (about 4.5 million posts a day), keeping every post that names a coin;
- Reddit posts and comments, crypto newsrooms and Watcher.Guru, and futures open interest and funding.

Shortly after each UTC day ends, it boils the day down per coin: buyer versus seller aggression, whale trades ($10k+), liquidity and order-book imbalance, the futures change, chatter counts (and how much a few accounts dominated), and a diverse sample of up to 220 texts. Then it **deletes the raw files**. The strongest local model (gpt-oss:20b, medium thinking) reads **every** coin's whole day, a few minutes each between trading cycles, and gives the same kind of call with an order-flow verdict and an outlook, held to the same rules. The strategist and critic see it as `deep_read`.

**Tested and shelved: "quiet coins."** Buying coins that haven't pumped yet (flat for 20 and 60 days, calm, volume returning) was backtested on 75 Robinhood coins, April 2024 to October 2026 (`scripts/backtest_quiet.py`). It lost money, and so did blocking buys of coins that already ran: in this data, chasing was no worse than average. Buying Bitcoin and holding beat every coin-picking rule tested.

## Running local models smoothly

- **One model in memory at a time.** Each is loaded, used and unloaded automatically (`keep_alive: 0`), and a global lock prevents overlap between the trading cycle and the report writer.
- **Right model for each job**, picked by a bake-off, not by reputation:
  - qwen3.5:9b reads the news and filings and looks at the charts (it's a vision model);
  - gpt-oss:20b plans the strategy and critiques each step (11 of 11 in the critic bake-off);
  - qwen3.5:9b writes the daily reports.
- **Context budgeting.** Models only see compact summaries, never raw data dumps. Every input is measured before it's sent; if it's too big, the window grows (up to 16k tokens), and then the lowest-ranked items are trimmed. The account, goal, plan and proposed steps are never cut. Actual token use is logged for every model call.
- **The day's second brain (memory).** After every cycle, code (not a model) files one short note (at most 300 characters) per compartment:
  - each asset analyzed: price, move, technicals, odds, chart read, news tone;
  - each asset class (crypto, stocks): what the scan found;
  - the market backdrop: Fear & Greed and prediction-market odds;
  - the decision journal: what the bot did and why.

  The strategist and the report writer reread only the notes relevant to what they're looking at (about 2,500 characters at most), so they can see what changed since earlier without re-reading everything. The Daily analysis tab shows this as **Today's notebook**.
- **Why this shape suits small local models.** Small models do best with short, focused inputs. So each model gets one job, and code does the counting and the summarizing. Memory is stored as short labeled notes, not long transcripts, and the size of every input is capped.

- **Everything is timed.** Each trading cycle, report and AI summary records how long it took and under what conditions (first report of the day, trading cycle running, which model). The app shows time left while something runs and estimates the next run from similar past runs: median, average, usual range and slowest. See Pro → How long things take.

## How I'll know it works

- A daily report card that reconciles to the cent.
- Comparison against SPY buy-and-hold and a simple no-AI rule.
- Calibration: were its 70% calls right about 70% of the time?
- Weeks of paper history before any thought of real money.

## Where things live

- Code: `paper-trader/trader/`. Each concern is its own module; see `EXTENDING.md`.
- Roadmap and research: `AI Paper Trader Implementation Plan/`.
- Runs on the Brain as a background service. Deploy with `scripts/deploy.sh`.

*Education and experimentation only. Not financial advice.*
