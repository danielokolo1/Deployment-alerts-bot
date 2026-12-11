# Infrastructure, RPC providers and expected latency

This is the pre-build briefing. It explains, chain by chain, how the bot detects
new deployments, which RPC infrastructure it needs, how fast an alert can arrive,
and where a chain cannot support the ideal method.

## Alert stages (used on every chain)

Every alert carries one stage. The bot sends one Telegram message per deployment and
edits it in place as the stage advances, so a pending transaction is never shown as
a confirmed deployment.

| Stage | Meaning |
|---|---|
| ⏳ **PENDING** | Seen in a public mempool. Not in any block. It may fail, be replaced or never be mined. The contract address shown is *predicted* from the deployer's nonce. |
| 📦 **IN BLOCK** | Included in a block and the receipt says it succeeded. It can still be reorganised out on chains without instant finality. |
| ✅ **CONFIRMED** | Passed the chain's confirmation rule (below). |
| ⚠️ **DROPPED** | A pending or included deployment that disappeared (reorg, replaced, never mined). |

Confirmation rule per chain (all configurable in `config.toml`):

| Chain | "Confirmed" means | Typical time after inclusion |
|---|---|---|
| BSC | Block is at or below the `finalized` tag (fast finality) | ~1 to 2 s |
| Ethereum | 2 blocks deep (set `tag = "finalized"` for full finality, ~13 min) | ~24 s |
| Solana | `confirmed` commitment (supermajority of stake voted) | ~0.4 to 1 s |
| Robinhood Chain | Block is at or below the `safe` tag (batch posted to Ethereum) | minutes; sequencer soft-confirmation is instant |
| Core | 6 blocks deep | ~18 s |

## How detection works

### EVM chains (BSC, Ethereum, Robinhood Chain, Core)

**Lean mode (default, free-tier friendly).** One WebSocket `logs` subscription for ERC-20/721
`Transfer` events minted from the zero address. When a contract mints for the first time, one
`eth_getCode` at the previous block proves it didn't exist yet, so it was created in this block.
Practically every token mints its supply at creation, so this catches both direct deploys and
launchpad/factory tokens, and the node *pushes* them: no per-block polling, only a handful of calls
per new token (code check, transaction, metadata). Missed blocks are back-filled with one
`eth_getLogs` after a reconnect. Chains without WebSocket use one batched `eth_getLogs` per poll.

**Full mode (`mode = "full"`, paid plans).** Adds the steps below, which also catch contracts that
never mint (non-token contracts) at the cost of fetching every block:

1. A WebSocket `eth_subscribe("newHeads")` delivers each new block the moment the node sees it. Chains without a WebSocket endpoint fall back to fast HTTP polling with batched requests.
2. For each block the bot fetches the full block and one `eth_getLogs` call in parallel:
   * **Direct deployments**: transactions with `to = null`. The receipt gives the contract address and success status.
   * **Factory deployments** (launchpads such as meme-token factories, which never produce a `to = null` transaction): ERC-20/721 `Transfer` events minted from the zero address by a contract the bot has not seen before. One `eth_getCode` at the previous block proves the contract did not exist yet, so it was created in this block.
   * **Optional full tracing** (`trace_internal_creates = true`): `debug_traceBlockByNumber` with the call tracer finds every internal CREATE/CREATE2, including non-token contracts. This needs a paid provider that exposes the debug namespace.
3. New contracts are probed with `name()`, `symbol()`, `decimals()` and `totalSupply()`. A contract that answers is classified as a token. Missing metadata is retried in the background and the alert is edited when it arrives.
4. **Pending stage**: `eth_subscribe("newPendingTransactions", true)` where the provider supports full pending transactions. Only public-mempool transactions are visible (see limits).
5. Missed blocks after a reconnect are back-filled (up to `max_catchup_blocks`), so a dropped connection does not mean a missed token.

### Solana

Solana has no "contract deployment" in the EVM sense. A new token is a new **SPL mint**.

**Launchpads mode (default, free-tier friendly).** Two `logsSubscribe` subscriptions (at `processed`
and `confirmed`) on pump.fun's mint-authority account `TSLvdd1pWpHVjahSpsvCXUbgwsL3JAcvokwaKt1eokM`,
which only appears in pump.fun token-creation transactions. The `CreateEvent` in the logs gives mint,
name, symbol and creator, so each launch is alerted at `processed` (📦 IN BLOCK) and upgraded at
`confirmed` (✅ CONFIRMED) with **zero RPC calls**. An optional PumpPortal WebSocket feed
(`wss://pumpportal.fun/api/data`, free) runs alongside as a second source; the database de-duplicates them.

**All-mints mode (`mode = "all_mints"`, paid plans):**

1. `logsSubscribe` on the SPL Token and Token-2022 programs at `processed` commitment. Any successful transaction whose logs contain `InitializeMint`/`InitializeMint2` is a new mint.
2. **pump.fun fast path**: pump.fun's `CreateEvent` is decoded straight from the log, giving mint, name, symbol and creator at `processed` commitment, before the transaction can even be fetched. That alert goes out as 📦 IN BLOCK.
3. Everything else is resolved with `getTransaction` (jsonParsed), which Solana only serves at `confirmed`, so non-pump.fun mints arrive already ✅ CONFIRMED.
4. Name/symbol come from Metaplex metadata or the Token-2022 metadata extension, retried and edited in if they are created a moment later.
5. NFT mints (decimals 0) are skipped by default so they don't flood the chat.

## Per-chain infrastructure and expected latency

Latency here is **block observable at the RPC node → Telegram message sent**. Telegram delivery itself usually adds 100 to 300 ms.

### 1. BNB Smart Chain (chain id 56)

* **Block time**: 0.45 s since the Fermi hard fork (January 2026), with fast finality about a second later.
* **Default endpoint**: `wss://bsc-rpc.publicnode.com` (free, WebSocket, rate-limited).
* **Recommended**: QuickNode, NodeReal, Chainstack, Ankr or a self-hosted node with WebSocket. With 2 blocks per second, free endpoints will drop subscriptions under load.
* **Expected alert latency**: 0.3 to 1.0 s after the block, about 1 to 2 s to CONFIRMED.
* **Limits**: most BSC order flow goes through private builders, so the PENDING stage only catches the small share of deployments sent to the public mempool. In-block detection is the reliable first signal.

### 2. Solana

* **Slot time**: ~400 ms.
* **Default (free)**: Helius Free WebSocket, with `wss://api.mainnet-beta.solana.com` as automatic backup, plus the PumpPortal feed. Launchpads mode only subscribes to pump.fun creations, so free endpoints handle it.
* **All mints**: needs a paid Helius / QuickNode / Triton plan, because the Token program produces thousands of log messages per second. For the lowest possible latency, a Yellowstone gRPC (Geyser) stream is the next step and can be added as another monitor without changing the rest of the bot.
* **Expected alert latency**: pump.fun tokens 0.2 to 1.0 s after the slot (processed), other mints 0.6 to 1.5 s (confirmed).
* **Limits**: Solana has no public mempool, so there is no PENDING stage. Jito bundles are invisible until they land.

### 3. Ethereum (chain id 1)

* **Block time**: 12 s slots.
* **Default endpoint**: `wss://ethereum-rpc.publicnode.com`.
* **Recommended**: Alchemy, QuickNode, Infura or Chainstack WebSocket. Alchemy and QuickNode both support full pending transactions.
* **Expected alert latency**: 0.3 to 1.5 s after the block is propagated; PENDING alerts can arrive seconds before the block for public-mempool deployments.
* **Limits**: a large share of Ethereum transactions go through private relays (Flashbots Protect, MEV Blocker) and are never in the public mempool. Those are first seen IN BLOCK.

### 4. Robinhood Chain (chain id 4663) — verified separately

Verified facts:

* Mainnet went live on 1 July 2026. It is an **Arbitrum Orbit (Nitro) Layer 2** on Ethereum with ETH as gas, not an Ethereum L1 clone.
* Official RPC: `https://rpc.mainnet.chain.robinhood.com`, **HTTP only and rate-limited**, no published limits or SLA. The only official `wss://` address (`wss://feed.mainnet.chain.robinhood.com`) is the Nitro **sequencer feed**, which is input for Arbitrum nodes, not an `eth_subscribe` endpoint.
* Explorer: `https://robinhoodchain.blockscout.com`.
* There is **no public mempool**: the sequencer orders transactions first come, first served and publishes blocks roughly every 100 to 250 ms.
* WebSocket `eth_subscribe` (`newHeads`, `logs`) is available from third-party providers such as Alchemy, QuickNode, Dwellir and Chainstack.

What that means for the bot:

* **Default mode**: HTTP polling of the official RPC every 0.5 s with batched calls. Expected latency 0.3 to 1.0 s after the block, but subject to the public rate limit.
* **Recommended**: a provider WebSocket URL in `config.toml`, giving 0.1 to 0.5 s.
* **No PENDING stage is possible** (no mempool). "IN BLOCK" here means the sequencer has executed it, which is a strong soft confirmation; CONFIRMED waits for the batch to be posted to Ethereum (`safe` tag, a few minutes).
* **Closest alternative to a mempool**: running a Nitro full node that reads the sequencer feed directly would shave the RPC hop (tens of milliseconds). That is an infrastructure upgrade, not needed for second-level alerts.

### 5. Core Chain (chain id 1116) — verified separately

* EVM-compatible (Satoshi Plus consensus), ~3 s blocks, CORE as gas.
* Official endpoints: `https://rpc.coredao.org` and `wss://ws.coredao.org`. Other providers: dRPC (`wss://core.drpc.org`), Ankr, 1RPC, ZAN, GetBlock, QuickNode.
* Explorer: `https://scan.coredao.org`.
* **Expected alert latency**: 0.3 to 1.0 s after the block, about 18 s to CONFIRMED (6 blocks).
* **Limits**: public mempool support for full pending transactions varies by provider; the bot turns PENDING off automatically for an endpoint that rejects it.

## Reliability design

* Each chain runs in its own task with its own connection, so one chain going down never affects another.
* Automatic reconnect with exponential backoff (1 s → 30 s), rotation across multiple endpoints per chain, and a stall watchdog that reconnects when no block arrives for too long.
* Chain id is verified on every connect, so a misconfigured URL can't feed the wrong chain.
* Duplicate alerts are prevented by a unique `(chain, address)` key in the database; stage changes edit the existing message.
* SQLite in WAL mode stores deployments, alert messages, watchlist, launchpads, settings and errors. It handles this load comfortably and the data layer is isolated so it can be moved to Postgres.
* Telegram sending is queued and rate-limited (new alerts first, edits coalesced) so bursts don't hit Telegram's flood limits.
* Runs 24/7 under systemd or Docker with `restart: always`.

## Sources

* Robinhood Chain: [Bitquery chain reference](https://docs.bitquery.io/docs/blockchain/robinhood/robinhood-chain-rpc-chain-id/), [Supanode RPC & WebSocket guide](https://supanode.xyz/blog/robinhood-chain-rpc-websocket), [The Block mainnet launch](https://www.theblock.co/post/406918/robinhood-chain-goes-live-mainnet-alongside-24-7-tokenized-stocks-lighter-perps-planned-crypto-agentic-trading), [Arbitrum DAO factsheet](https://forum.arbitrum.foundation/t/arbitrumdao-factsheet-robinhood-chain-mainnet-launch/31041)
* Core: [DIA Core RPC list](https://www.diadata.org/map/web3-builder-hub/core-rpcs/), [dRPC Core](https://drpc.org/chainlist/core-mainnet-rpc)
* BSC: [BNB Chain Fermi hard fork](https://www.bnbchain.org/en/blog/fermi-hard-fork-accelerates-bsc-to-0-45-second-block-times)
