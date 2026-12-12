"""Base is added automatically to an existing config.toml (made before Base existed) on update."""
from pathlib import Path

from dabot.config import load_config
from dabot.launchpads import launchpad_name

ROOT = Path(__file__).resolve().parent.parent


def test_old_config_gets_base_from_example(tmp_path, monkeypatch):
    old = (ROOT / "config.example.toml").read_text().split("[chains.base]")[0]
    p = tmp_path / "config.toml"
    p.write_text(old)
    monkeypatch.setenv("BASE_WSS_URL", "")
    cfg = load_config(p)
    assert set(cfg.chains) == {"bsc", "solana", "ethereum", "robinhood", "core", "base"}
    b = cfg.chains["base"]
    assert b.chain_id == 8453 and b.short == "BASE" and b.type == "evm" and b.mode == "lean"
    assert b.wss and b.http and len(b.http) >= 2           # failover endpoints, empty env entries dropped
    assert b.explorer_tx("0xab") == "https://basescan.org/tx/0xab"
    assert launchpad_name(b, "0xE85A59c628F7d27878ACeB4bf3b35733630083a9") == "Clanker"


def test_user_settings_for_existing_chains_are_kept(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text('[telegram]\ntoken="t"\nadmin_ids="1"\n[chains.bsc]\ntype="evm"\nname="My BSC"\nshort="BSC"\n'
                 'explorer="https://bscscan.com"\nchain_id=56\n[chains.base]\ntype="evm"\nname="Base"\nshort="BASE"\n'
                 'explorer="https://basescan.org"\nchain_id=8453\nenabled=false\n')
    cfg = load_config(p)
    assert cfg.chains["bsc"].name == "My BSC"
    assert cfg.chains["base"].enabled is False             # a user who turned Base off keeps it off
    assert "core" in cfg.chains
