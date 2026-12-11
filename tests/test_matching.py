"""Two-way (OR) matching: name OR ticker triggers an alert, both -> one alert, neither -> none."""
import asyncio
import time

import pytest

from dabot.dispatcher import match_reason
from dabot.models import Deployment, Stage
from tests.test_chain_commands import cmd, say
from tests.test_workflow import boot, ctx_for, settle, shutdown

W = {"id": 1, "name": "Baby Peppin", "symbol": "PEPPIN", "chain": "any", "address": None, "deployer": None}


def dep(name, symbol, chain="bsc", addr="0x" + "aa" * 20, deployer="0x" + "de" * 20):
    return Deployment(chain=chain, address=addr, tx_hash="0x" + addr[-4:] * 16, deployer=deployer, stage=Stage.INCLUDED,
                      block_number=1, timestamp=int(time.time()), name=name, symbol=symbol, is_token=True, source="direct")


@pytest.mark.parametrize("name,symbol,expected", [
    ("Baby Peppin", "ABC", "Name match"),
    ("Different Name", "PEPPIN", "Ticker match"),
    ("Baby Peppin", "PEPPIN", "Name match + Ticker match"),
    ("Different Name", "XYZ", None),
    # normalisation: case, spaces, $ and punctuation
    ("  baby   PEPPIN ", "abc", "Name match"),
    ("BabyPeppin", "x", "Name match"),
    ("Other", " $peppin ", "Ticker match"),
    ("Baby Peppin Inu", "BPI", "Name match"),          # longer name containing the watched name
    # missing fields never crash and never match by themselves
    (None, "PEPPIN", "Ticker match"),
    ("Baby Peppin", None, "Name match"),
    (None, None, None),
    ("", "", None),
    ("Peppi", "PEPPI", None),                          # near-miss ticker / short partial name
])
def test_or_rule_table(name, symbol, expected):
    assert match_reason(W, dep(name, symbol)) == expected


def test_chain_and_deployer_locks_still_apply():
    assert match_reason({**W, "chain": "core"}, dep("Baby Peppin", "ABC", chain="bsc")) is None
    assert match_reason({**W, "chain": "core"}, dep("Baby Peppin", "ABC", chain="core")) == "Name match"
    locked = {**W, "deployer": "0x" + "11" * 20}
    assert match_reason(locked, dep("Different", "PEPPIN")) is None
    assert match_reason(locked, dep("Different", "PEPPIN", deployer="0x" + "11" * 20)) == "Ticker match"
    assert match_reason({**W, "symbol": None}, dep("x", "PEPPIN")) is None   # incomplete watch entry: no crash


async def test_end_to_end_on_every_chain(tmp_path):
    path = str(tmp_path / "m.db")
    app, bot = await boot(path)
    app.cfg.admin_ids = [42]
    ctx, log = ctx_for(app), []
    try:
        chains = {"corewatch": "core", "bscwatch": "bsc", "ethwatch": "ethereum", "solwatch": "solana", "rhwatch": "robinhood"}
        for c in chains:
            await cmd(app, ctx, log, c)
            await say(ctx, log, "Baby Peppin")
            await say(ctx, log, "PEPPIN")
        n = 0
        for i, chain in enumerate(chains.values()):
            base = (i + 1) * 10
            addr = (lambda k: f"Mint{chain}{k}") if chain == "solana" else (lambda k: "0x" + f"{k:02x}" * 20)
            cases = [("Baby Peppin", "ABC", "Name match"), ("Different Name", "PEPPIN", "Ticker match"),
                     ("Baby Peppin", "PEPPIN", "Name match + Ticker match"), ("Different Name", "XYZ", None)]
            for j, (nm, sym, reason) in enumerate(cases):
                await app.disp.on_deployment(dep(nm, sym, chain=chain, addr=addr(base + j)))
                await settle() if j == 3 else None
                if reason:
                    n += 1
            t0 = time.time()   # the sender is rate-limited per chat (burst 5, then 1/s), so wait for the queue
            while len(bot.sent) < n and time.time() - t0 < 10:
                await asyncio.sleep(0.1)
            await settle()
            assert len(bot.sent) == n, chain
            got = [s["text"] for s in bot.sent[-3:]]
            assert "Matching Reason:</b> Name match\n" in got[0]
            assert "Matching Reason:</b> Ticker match" in got[1]
            assert "Name match + Ticker match" in got[2]
            for t in got:
                for part in ("Watched Token Name:</b> Baby Peppin", "Watched Token Ticker:</b> $PEPPIN", "Detected Token Name",
                             "Detected Token Ticker", "Network:", "Deployment Transaction", "Deployer Wallet", "Detection Time"):
                    assert part in t, part
        assert n == 15
        # the same deployment again (e.g. confirmation) is not alerted twice
        await app.disp.on_deployment(dep("Baby Peppin", "PEPPIN", chain="bsc", addr="0x" + f"{22:02x}" * 20))
        await settle()
        assert len(bot.sent) == 15
    finally:
        await shutdown(app)
    # restart keeps the watchlist and the OR rule
    app, bot = await boot(path)
    app.cfg.admin_ids = [42]
    try:
        assert len(await app.db.list_watch(user_id=42)) == 5
        await app.disp.on_deployment(dep("Unrelated", "PEPPIN", chain="ethereum", addr="0x" + "f1" * 20))
        await settle()
        assert len(bot.sent) == 1 and "Ticker match" in bot.sent[0]["text"]
    finally:
        await shutdown(app)
