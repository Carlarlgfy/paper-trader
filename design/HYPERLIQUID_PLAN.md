# Hyperliquid + 0xArchive: step-by-step plan

*Written 22 October 2026 from the handwritten to-do list:*
*1. Set up the free API from 0xArchive. 2. Figure out how it works. 3. Set up a wallet. 4. Automate Hyperliquid trading.*

Each phase has two columns: what **Claude** can do, and what **only you** can do. Claude never creates accounts, handles seed phrases, private keys or API keys, moves money, or places real trades. This is a plan, not financial advice.

---

## Read this first: Hyperliquid's terms bar U.S. persons

Hyperliquid's Terms of Use exclude people who live in, are located in, or are incorporated in the **United States** (and Ontario, Canada, and sanctioned places). The app blocks U.S. IP addresses, and the terms also forbid using a VPN to get around it. Hyperliquid's CEO repeated this on 15 October 2026. There has been talk of a compliant U.S. route (August 2026), but nothing has been filed or approved. [5][6][7]

**What that means for this plan**

| Phase | Allowed for a U.S. person? |
|---|---|
| 1–2: 0xArchive data, learning, backtesting | Yes. 0xArchive is a separate data company, and reading market data isn't trading. |
| 3: Simulated Hyperliquid trading inside TheBrain | Yes. Paper money only, same as today. |
| 4–6: Wallet, testnet, real automated trading | Only if you're **not** a U.S. person under the terms, or Hyperliquid becomes legally available to you. Even testnet needs a prior real mainnet deposit [8]. |

**Your decision (Phase 0):** confirm whether you're eligible. Claude won't help work around the restriction. Phases 1–3 are worth doing either way: they answer "would this have made money?" before any real money is involved.

---

## Key facts

### 0xArchive (free plan) [1][2][3][4]

| Item | Detail |
|---|---|
| What it is | Historical and live market data for **Hyperliquid** (perps, spot, HIP-3 builder markets, HIP-4 outcome markets) and **Lighter** (including Lighter on Robinhood Chain) |
| Sign-up | `https://0xarchive.io/dashboard`, no credit card, 1 API key (starts with `0xa_`) |
| Auth | Header `X-API-Key`, base URL `https://api.0xarchive.io/v1` |
| History | **Only the most recent 30 days**, max 30-day span per request |
| Capacity | 15 requests/sec, 3 at once, **50,000 credits/month**, 10 WebSocket subscriptions × 2 connections, 10x replay |
| Credit cost | Billed by rows returned, minimum 1 credit per request. Most data 1 credit per 1,000 rows, candles 1 per 10,000, L4 books 1 per 5,000, each WebSocket message 1 credit |
| Main routes | `/hyperliquid/candles/{sym}`, `/trades/{sym}`, `/funding/{sym}` (+`/current`), `/openinterest/{sym}` (+`/current`), `/liquidations/{sym}`, `/orderbook/{sym}` (+`/history`, `/l2/history`, `/l4/history`), `/instruments`, `/wallets/{addr}/profile`, `/breadth/above-vwap` |
| Not on free | Older history, export credits, webhooks, mempool stream |
| Python SDK | `pip install oxarchive==1.12.0`, then `from oxarchive import Client` |
| Errors | `401` bad key; `429 rate_limited` (wait `retry_after`); `insufficient_credits` means stop until the monthly reset |

**The budget catch:** 50,000 credits disappear fast if you *poll*. Asking for candles on 20 coins every 15 minutes is about 57,600 requests a month, which is over the limit even though each call is tiny. So use 0xArchive for **batched history pulls** (trades, liquidations, order-book snapshots, funding), and use Hyperliquid's own free public API for live prices.

### Hyperliquid API [9][10][11][12][13][14]

| Item | Detail |
|---|---|
| Two endpoints | `POST /info` reads public and account data, with no key needed for public data. `POST /exchange` holds signed actions: orders, cancels, leverage, withdrawals |
| Base URLs | Mainnet `https://api.hyperliquid.xyz`, testnet `https://api.hyperliquid-testnet.xyz` |
| Free history | `candleSnapshot`: last 5,000 candles per interval (1m to 1M). At 1h that's about 7 months; at 1d it's many years. Also `allMids`, `l2Book` (20 levels), `fundingHistory`, `userFills` (last 2,000) |
| Rate limits | 1,200 weight/min per IP (most info calls weigh 20, light ones 2; exchange calls weigh 1 + batch/40). Per address: 1 request per $1 traded, plus a 10,000-request starting buffer |
| Order types | Limit with Gtc / Ioc / Alo (post-only); "market" means an aggressive Ioc limit; stop and take-profit triggers; reduce-only; TWAP (minimum $100, from 5 min to 7 days) |
| Price/size rules | Up to 5 significant figures; decimals ≤ 6 − `szDecimals` for perps (8 for spot); size rounded to `szDecimals` |
| Minimum order | About **$10** per order (the API's rejection message; confirm on testnet) |
| Fees (base tier) | Perps 0.045% taker / 0.015% maker; spot 0.070% / 0.040%. Discounts come from volume tiers (above $5M over 14 days) and HYPE staking |
| Funding | Paid or received hourly on perps (part of every position's cost) |
| Python SDK | `pip install hyperliquid-python-sdk`. `Info(constants.TESTNET_API_URL)` for testnet. Config: `account_address` = **main** wallet address, `secret_key` = **API wallet** key |
| API (agent) wallets | Created at `app.hyperliquid.xyz/API` and approved by the main wallet's signature. They can **trade and cancel but not withdraw or send funds**. Use one per bot process, never reuse an address, and expect them to expire or be pruned |
| Nonces | Millisecond timestamps within (now − 2 days, now + 1 day), unique per signer |

### Wallet and money flow [8][13][15][16]

| Item | Detail |
|---|---|
| Wallets | Any EVM wallet: Rabby, MetaMask, Coinbase Wallet or WalletConnect. Email login (Privy) also works, but gives a **different testnet address**, so you'd have to export it into Rabby or MetaMask for testnet |
| Collateral | Native **USDC on Arbitrum**, plus a little **ETH on Arbitrum** for the deposit gas. Trading itself is gasless |
| Deposit | At least **5 USDC**; smaller deposits are lost for good. Credited in under a minute. CCTP is now the preferred route; the old bridge is deprecated |
| Withdraw | About 3–4 minutes, about a 1 USDC fee, and it needs the **main** wallet's signature |
| Testnet | 1,000 mock USDC at `app.hyperliquid-testnet.xyz/drip`, **only for an address that has already deposited on mainnet** |

---

## The plan

### Phase 0: Eligibility (you, about 5 minutes)

| Claude | You |
|---|---|
| Nothing to do here. | Read Hyperliquid's Terms of Use and decide whether Phases 4–6 are open to you. If not, stop after Phase 3. |

### Phase 1: Free 0xArchive API (to-do 1)

| Claude can do | Only you can do |
|---|---|
| Write `trader/hl_data.py` in the same style as `marketdata.py` (stdlib `urllib`, cached, freshness recorded). It reads the key from the environment, never logs it, and tracks the `x-credits-remaining` header with a hard monthly budget. When credits run low it falls back to Hyperliquid's free `/info` API. | Sign up at `0xarchive.io/dashboard` (free, no card) and create the one API key. |
| Add `OXARCHIVE_API_KEY=` (blank) to an example env file and to `.gitignore` notes. Add a check that refuses to start if the key file can be read by anyone but you. | Paste the key yourself into `data/secrets.json` on the Brain as `{"oxarchive_api_key": "0xa_..."}` and run `chmod 600` on it, or export `OXARCHIVE_API_KEY`. Don't paste it into chat. *(Built 22 Oct 2026: `trader/hl_data.py`, `scripts/hl_smoke.py`, `tests/test_hl_data.py`.)* |
| Write a smoke test: one `orderbook/BTC?depth=1` call that prints only `success`, `mid_price` and the credits left. | Run it once, or tell Claude it's in place so Claude can run it. |

### Phase 2: Figure out how it works (to-do 2)

| Claude can do | Only you can do |
|---|---|
| Write `scripts/hl_explore.py`: list instruments, then pull 30 days of BTC/ETH/SOL candles, trades, funding, open interest and liquidations. Report the rows and credits each pull cost. | Decide which coins and questions matter to you. |
| Write a one-page "what each dataset is good for" note, with a monthly credit estimate. | Read it and pick what's worth keeping. |
| Build a harvest-style nightly job that stores daily summaries locally (buyer/seller aggression, liquidation clusters, funding, OI change), so history builds up past the 30-day free window. Same pattern as `trader/harvest.py`. | Approve the extra disk and job on the Brain (`scripts/deploy.sh`). |
| Backtest a few simple Hyperliquid perp rules with real costs (fees, funding, slippage from L2 books) against **buying BTC and holding**, in the style of `scripts/backtest_quiet.py`. Use 0xArchive for 30-day detail and Hyperliquid `candleSnapshot` for longer daily/hourly history. | Judge the results. Remember the last backtest found buying Bitcoin and holding beat every coin-picking rule tested. |

**First results (22 Oct 2026, `scripts/backtest_hl.py`, `trader/hl_backtest.py`).** 8 long-listed majors (BTC ETH SOL XRP DOGE AVAX LINK BNB), 1x, after fees, funding and slippage. One fixed set of settings, nothing tuned:

| Rule | 178 days, 1h bars | 803 days, 4h bars |
|---|---|---|
| Trend 7/30-day EMA, long or short | **+33.8%** (max drop −13.5%) | **+53.8%** (−34.4%) |
| Trend, long only | +18.6% | +36.6% (−40.5%) |
| 20-day breakout | +18.2% | −13.9% |
| Funding fade | +3.8% | −53.7% (4 coins liquidated) |
| RSI reversion | −18.4% | −12.9% |
| Hold all 8 as long perps | +2.5% | −23.8% (funding cost −34.9%) |
| Buy BTC and hold (spot) | +4.9% | +35.0% |
| Hold BTC as a long perp | +1.6% | +0.4% (funding ate −34.6%) |

What it says:
- Only the trend rule beat buying BTC and holding in both windows and made money in every third of each. It still wins only about 30% of its trades and fell 34% at worst.
- **Funding is the big hidden cost.** Holding long perps for 2 years lost about a third of the account to funding. Spot BTC beat the same BTC as a perp by 35 points.
- Using today's most-traded coins (ZEC, HYPE, PUMP and so on) flatters every rule: they're popular *because* they ran. On those coins, just holding them beat every rule.
- Caveats: one parameter set, coins listed today only, today's spread used for the past.

### Phase 3: Paper-trade Hyperliquid inside TheBrain (safe for everyone)

*Built 22 Oct 2026. You're a U.S. person, so this is where the plan stops: Phases 4–6 stay off.* To use it, create a portfolio with the focus **Hyperliquid perps (simulated)**. It starts from cash only. The bot runs its usual coin analysis on every coin Hyperliquid lists, and each BUY, SELL or TRIM becomes a 1x perp order filled at the real Hyperliquid bid/ask plus the 0.045% fee. Positions pay or earn real hourly funding, and stops and liquidation run every minute, even while the bot is paused. The Trade ticket has a **Hyperliquid** tab for your own long or short orders, at up to 5x.

Follow the "add a tradable instrument type" recipe in `EXTENDING.md`, copying the futures pattern (`trader/futures.py`).

| Claude can do | Only you can do |
|---|---|
| Add a `hyperliquid` block to the rules JSON: perp list from `meta`, fees, about $10 minimum, max leverage, `szDecimals`, and tick rules. | Pick the paper portfolio's leverage cap and goal. |
| New `trader/perps.py`: long/short positions, isolated margin, hourly funding accrual (hook into `engine.accrue_daily` or the scheduler), liquidation price checks, fills at L2 book prices plus fees. Covered by tests in `tests/test_perps.py`. | — |
| Live paper quotes come from Hyperliquid's free `allMids` and `l2Book`, with no key needed. | — |
| Give the strategist and critic Hyperliquid features (funding, OI change, liquidation clusters) through `context.py`. Every existing discipline rule still applies: 4 trades a day, hold times, stops. | — |
| Show it on Home, in the Trade log and on the report card, with BTC buy-and-hold as the benchmark. | Watch it for **at least several weeks**, the same bar the overview sets before any real money. |

### Phase 4: Wallet (to-do 3, only if Phase 0 says you're eligible)

| Claude can do | Only you can do |
|---|---|
| Write a printable checklist for this phase, with official download links only. | Install **Rabby** or **MetaMask** from the official site, or better, use a **hardware wallet** (Ledger/Trezor) as the main wallet. |
| Explain each prompt you'll see before you sign it. | Write the seed phrase on paper and store it offline. Never photograph it, type it into a computer, or share it, including with Claude. |
| — | Get native USDC plus a few dollars of ETH onto Arbitrum (for example, from an exchange you already use), and deposit at least 5 USDC on `app.hyperliquid.xyz`. Use only money you can afford to lose. |
| — | Claim testnet USDC at `app.hyperliquid-testnet.xyz/drip`. |
| — | Create **two API wallets**, one for testnet and later one for mainnet, at `/API`. Name them (for example `thebrain-testnet`) and note the expiry. Save each key straight into a `chmod 600` file on the Brain. |

### Phase 5: Automated testnet trading (to-do 4, part 1)

The paper trader's handoff rules say it must never get a live-money route. So real execution lives in a **separate, gated service** (`hl-executor/`), as the overview already planned for Robinhood.

| Claude can do | Only you can do |
|---|---|
| Build `hl-executor/` on `hyperliquid-python-sdk`. It reads the paper trader's approved decisions and checks them against **hard limits in code**: max order and position size, max leverage, max trades a day, a daily-loss kill switch, reduce-only stops placed with every entry, and a whitelist of coins. | Set those limits. |
| Default to **testnet + dry-run**. Mainnet needs a config flag *and* a separate key file that only you create. | — |
| Keep key handling safe: the key is loaded from a file, held in memory only, never logged or sent to a model. The models never see keys or size orders (an existing project rule). | — |
| Once you've placed the testnet API key, run it on testnet: place and cancel orders, check fills against `userFills`, test the kill switch, nonce handling, rate limits and reconnects. | Approve moving on after **a few weeks** of clean testnet results. |

### Phase 6: Real-money automation (to-do 4, part 2, your call only)

| Claude can do | Only you can do |
|---|---|
| A readiness review: paper vs testnet vs backtest results, slippage, funding drag, and every incident. | Decide whether to go live, and how much. |
| Monitoring: Mac notifications for every fill, a daily P/L reconciliation against `userFills`, and alerts when the kill switch trips. | Create the mainnet API wallet, save its key, and flip the live flag yourself. |
| Keep improving the strategy on paper. Changes go to live only after another paper and testnet pass. | Approve each change before it reaches the live service. Revoke the API wallet any time from `/API`. |

---

## Security: the risks of a bot holding keys

| Risk | Mitigation |
|---|---|
| Stolen **main** wallet key or seed means everything is lost | The main key never touches the Brain. Use a hardware wallet, and keep the seed on paper only. |
| Stolen **API wallet** key | It can't withdraw [14], but it *can* trade your account into losses. So: small balance, hard limits in the executor, revoke from `/API`, a fresh key per process, rotate keys regularly. |
| Key leaks via git, logs, screenshots, backups or chat | Keep keys outside the repo in `chmod 600` files, filter them from logs, exclude them from `scripts/backup.py`, and never paste one into chat. Note that the Brain syncs Shared Images, so never save key screenshots there. |
| Replayed signed actions after an agent is pruned | Never reuse an agent address; generate a new one each time [10]. |
| Phishing sites and fake wallet extensions | Bookmark `app.hyperliquid.xyz` and install wallets only from official sites. Read every signature request. |
| Bugs that trade wildly | Dry-run first, then testnet, a tiny live size, code limits a model can't override, and a kill switch. |
| Leverage and liquidation | Low leverage caps, isolated margin, and a stop with every entry. Watch funding costs. |
| Losing access (expired agent, pruned nonces) | The executor checks agent status at startup and alerts you instead of retrying blindly. |

## Costs

| Item | Cost |
|---|---|
| 0xArchive free | $0 (paid plans start at $49/month for full history) |
| Hyperliquid public data | $0 |
| Trading (Phases 5–6) | 0.045% taker / 0.015% maker per side, plus funding, about $1 per withdrawal, and Arbitrum gas for the deposit |

## Sources

1. 0xArchive home: https://0xarchive.io
2. 0xArchive pricing: https://0xarchive.io/pricing
3. 0xArchive docs (quickstart, rate limits, SDKs, Hyperliquid API reference): https://docs.0xarchive.io/quickstart, https://docs.0xarchive.io/rate-limits, https://docs.0xarchive.io/sdks, https://docs.0xarchive.io/api-reference/hyperliquid
4. 0xArchive free-plan summary (mirror): https://mcpservers.org/servers/0xarchive-io
5. Hyperliquid restricted countries: https://cipher-intelligence.io/blog/hyperliquid-restricted-countries/
6. U.S. availability: https://hyperliquidguide.com/privacy/hyperliquid-us-availability and https://www.datawallet.com/crypto/is-hyperliquid-available-in-the-usa
7. U.S. outlook: https://hyperliquidguide.com/privacy/is-hyperliquid-coming-to-the-us
8. Hyperliquid testnet faucet: https://hyperliquid.gitbook.io/hyperliquid-docs/onboarding/testnet-faucet
9. Hyperliquid rate limits: https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/rate-limits-and-user-limits
10. Hyperliquid nonces and API wallets: https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/nonces-and-api-wallets
11. Hyperliquid fees: https://hyperliquid.gitbook.io/hyperliquid-docs/trading/fees
12. Hyperliquid order types: https://hyperliquid.gitbook.io/hyperliquid-docs/trading/order-types and tick/lot size: https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/tick-and-lot-size
13. Hyperliquid info endpoint: https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint ; Python SDK: https://github.com/hyperliquid-dex/hyperliquid-python-sdk
14. Agent wallets can't withdraw: https://www.dwellir.com/docs/hyperliquid/approveAgent and https://docs.chainstack.com/reference/hyperliquid-exchange-approve-agent
15. Onboarding and wallets: https://hyperliquid.gitbook.io/hyperliquid-docs/onboarding/how-to-start-trading ; bridge: https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/bridge2
16. Withdrawal fee: https://docs.chainstack.com/reference/hyperliquid-exchange-withdraw

*Unconfirmed: the $10 minimum order (confirm on testnet) and the exact withdrawal fee (third-party sources say 1 USDC).*
