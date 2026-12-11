# Multi-Chain Deployment Alert Bot

A private Telegram bot that alerts you within seconds when new tokens are deployed on
**BNB Smart Chain, Solana, Ethereum, Robinhood Chain and Core Chain**, with a token
watchlist, an upcoming-launchpad tracker and a live monitoring dashboard.

See [INFRASTRUCTURE.md](INFRASTRUCTURE.md) for how detection works, the RPC providers and
expected latency per chain.

## What you get

* 🚀 **New deployment alerts** with name, ticker, chain, tap-to-copy address, deployer, tx link,
  deploy time and detection delay. One message per token, edited in place as it moves
  ⏳ Pending → 📦 In block → ✅ Confirmed (or ⚠️ Dropped). Pending is never shown as confirmed.
* 👀 **Token watchlist**: add/edit/remove tokens. With an address you get on-chain activity
  summaries. Without one, you get a "watchlist match" alert when a token with that ticker/name deploys.
  Every alert also has a 👀 Watch button.
* 🎯 **Upcoming launchpads**: name, chain, website, X link, launch date, status, notes. Reminders
  24h and 1h before and at launch time. Optional "auto-detect address": when it deploys, the
  launchpad flips to Live automatically.
* ⛓️ Supported blockchains, ⚙️ settings and 📊 monitoring status (Online / Reconnecting / Offline,
  last block, detection delay, errors).
* Admin-only: only the Telegram user ids in `TELEGRAM_ADMIN_IDS` can use it.

## Cheapest setup (free RPC plans)

| Chain | Provider | Cost |
|---|---|---|
| Solana | Helius Free (+ public endpoint backup, + PumpPortal free feed) | free |
| Ethereum | Alchemy Free (+ PublicNode backup) | free |
| Robinhood Chain | Alchemy Free (+ official RPC backup) | free |
| BSC | PublicNode (no signup) | free |
| Core | Official Core endpoint (+ dRPC backup) | free |
| Server | Hetzner smallest VPS, or Oracle Cloud Always Free | ~$5/mo or $0 |

The default **lean** mode is built for free plans: new tokens are *pushed* to the bot through
WebSocket subscriptions, so it uses almost no requests per block.

* EVM chains in lean mode alert on new **tokens** (anything that mints supply at creation, which is
  practically every token, including launchpad/factory tokens). Set `mode = "full"` for a chain to also
  catch non-token contracts (needs a paid plan).
* Solana in `launchpads` mode alerts on **pump.fun launches** (the large majority of new Solana tokens)
  with zero RPC calls per token. Set `mode = "all_mints"` to catch every SPL/Token-2022 mint (needs a
  paid plan).

## Easiest install (one command, works from a phone)

Open your server's web console (Vultr: your server → **View Console**, log in as `root`) and paste:

```bash
curl -fsSL https://raw.githubusercontent.com/danielokolo1/Deployment-alerts-bot/main/install.sh | sudo bash
```

It installs Docker if needed, asks for your Telegram token, your Telegram user id, your Helius key and
your Alchemy key one at a time, saves them privately on the server, and starts the bot. It only uses
`/opt/deploy-alert-bot` and its own container, so other programs on the server are not touched.
Run the same command again later to update the bot (your keys are kept).

## Manual install

### 1. Telegram

1. In Telegram open **@BotFather** → `/newbot` → choose a name. Copy the **bot token**.
2. Open **@userinfobot** and copy your numeric **user id**.
3. Open your new bot and press **Start** (a bot can't message you until you do).

### 2. RPC keys (free)

* **Helius** (helius.dev) → sign up → copy your mainnet **RPC URL** (`https://mainnet.helius-rpc.com/?api-key=…`)
  and the **WebSocket URL** (`wss://mainnet.helius-rpc.com/?api-key=…`).
* **Alchemy** (alchemy.com) → create an app → enable **Ethereum Mainnet** and **Robinhood Chain Mainnet**
  → copy the **WebSocket** (`wss://…`) and **HTTPS** URLs for each network.

### 3. Server

Create an Ubuntu 24.04 server (Hetzner: smallest shared-CPU plan, location **Ashburn, US East**).
Then connect from your computer:

```bash
ssh root@YOUR_SERVER_IP
```

Install Docker:

```bash
curl -fsSL https://get.docker.com | sh
```

### 4. Upload and configure the bot

From your computer (in the folder where you downloaded `deploy-alert-bot.zip`):

```bash
scp deploy-alert-bot.zip root@YOUR_SERVER_IP:/opt/
```

On the server:

```bash
cd /opt && apt-get install -y unzip && unzip deploy-alert-bot.zip && cd deploy-alert-bot
cp config.example.toml config.toml
cp .env.example .env
nano .env
```

Fill in `.env` (save with Ctrl+O, Enter, exit with Ctrl+X):

```
TELEGRAM_BOT_TOKEN=<token from BotFather>
TELEGRAM_ADMIN_IDS=<your user id>
SOLANA_WSS_URL=<Helius wss URL>
SOLANA_HTTP_URL=<Helius https URL>
ETH_WSS_URL=<Alchemy Ethereum wss URL>
ETH_HTTP_URL=<Alchemy Ethereum https URL>
ROBINHOOD_WSS_URL=<Alchemy Robinhood Chain wss URL>
ROBINHOOD_HTTP_URL=<Alchemy Robinhood Chain https URL>
```

Leave the BSC and Core lines empty to use the free public endpoints. Never share this file.

### 5. Start it

```bash
chmod 600 .env
docker compose up -d --build
docker compose logs -f      # watch it start; Ctrl+C to stop watching (the bot keeps running)
```

You'll get "✅ Deployment alert bot started" in Telegram. Send `/menu`.

It restarts automatically if it crashes or the server reboots.

### Everyday commands (on the server)

```bash
docker compose logs --tail 100     # recent logs
docker compose restart             # restart after editing config.toml or .env
docker compose down                # stop
docker compose up -d --build       # start / update after uploading a new version
```

Data (deployment history, watchlist, launchpads, settings) lives in `./data/bot.db` and survives restarts.

## Telegram commands

`/menu` · `/alerts` · `/watchlist` · `/addtoken` · `/launchpads` · `/addlaunchpad` · `/chains` ·
`/settings` · `/status` · `/help` · `/cancel`

## Tuning

* Too many alerts? Settings → keep **Tokens only** on, switch off chains you don't care about
  (🚀 New Deployment Alerts → per-chain toggles), or turn off Pending alerts.
* Upgrading a chain to a paid plan later: put the new URL in `.env`, optionally set `mode = "full"`
  (EVM) / `"all_mints"` (Solana) and `pending = true` in `config.toml`, then `docker compose restart`.
* Adding a new EVM chain: copy a `[chains.xxx]` block in `config.toml`, set its chain id, endpoints and
  explorer, restart. No code change needed.

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pytest pytest-asyncio
.venv/bin/pytest -q
```

The tests run every monitor against simulated EVM and Solana nodes (pending → in block → confirmed,
factory tokens, reconnect + back-fill, HTTP polling, reorg-safe confirmation, PumpPortal dedupe) and
exercise every Telegram menu and add/edit/delete flow.
