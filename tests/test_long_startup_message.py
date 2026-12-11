import importlib.util
from pathlib import Path


def load_long_bot():
    path = Path(__file__).parents[1] / "main-pullback.py"
    spec = importlib.util.spec_from_file_location("long_startup_message_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_mean_reversion_startup_message_matches_live_exits_and_pause(monkeypatch):
    bot = load_long_bot()
    monkeypatch.setattr(bot, "MEAN_REV_MODE", True)
    monkeypatch.setattr(bot, "BREAKOUT_MODE", False)
    monkeypatch.setattr(bot, "LONG_ENTRIES_ENABLED", False)
    monkeypatch.setattr(bot, "load_live_config", lambda: {
        "target_r_multiple": 1.1,
        "max_hold_bars": 12,
    })

    message = bot.startup_status_message(31.5)

    assert "TP limit reduce-only a 1.1R" in message
    assert "time-stop 12 barre (48h)" in message
    assert "no ratchet/partial TP" in message
    assert "Nuovi ingressi: IN PAUSA" in message
    assert "Ratchet floor fissi" not in message
    assert "Partial 50%" not in message


def test_breakout_startup_message_describes_live_exits(monkeypatch):
    bot = load_long_bot()
    monkeypatch.setattr(bot, "BREAKOUT_MODE", True)
    monkeypatch.setattr(bot, "LONG_ENTRIES_ENABLED", True)

    message = bot.startup_status_message(31.5)

    assert "BREAKOUT LONG 4H" in message
    assert "trailing 2 ATR dopo 1R" in message
    assert "time-stop 24 barre" in message
    assert "Nuovi ingressi: ATTIVI" in message