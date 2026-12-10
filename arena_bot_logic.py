"""Pure settings and stake calculation helpers for the Arena virtual opponent."""
import random

ARENA_BOT_DEFAULTS = {
    "enabled": True,
    "wait_seconds": 300,
    "upgrade_chance": 0,
    "max_multiplier": 2.0,
    "min_bet": 1,
    "max_bet": 100000,
    "min_percent": 60,
    "max_percent": 150,
}


def normalize_arena_bot_settings(saved=None):
    saved = saved if isinstance(saved, dict) else {}
    cfg = {**ARENA_BOT_DEFAULTS, **saved}
    aliases = {
        "raise_chance": "upgrade_chance",
        "chance_upgrade": "upgrade_chance",
        "max_mult": "max_multiplier",
        "min_stars": "min_bet",
        "max_stars": "max_bet",
    }
    for old_key, new_key in aliases.items():
        if new_key not in saved and old_key in saved:
            cfg[new_key] = saved[old_key]
    cfg["enabled"] = bool(cfg["enabled"])
    cfg["wait_seconds"] = max(1, min(3600, int(cfg["wait_seconds"])))
    cfg["upgrade_chance"] = max(0, min(100, int(cfg["upgrade_chance"])))
    cfg["max_multiplier"] = max(1.0, min(100.0, float(cfg["max_multiplier"])))
    cfg["min_bet"] = max(1, min(100000000, int(cfg["min_bet"])))
    cfg["max_bet"] = max(cfg["min_bet"], min(100000000, int(cfg["max_bet"])))
    cfg["min_percent"] = max(1, min(1000, int(cfg["min_percent"])))
    cfg["max_percent"] = max(cfg["min_percent"], min(1000, int(cfg["max_percent"])))
    return cfg


def arena_bot_calculate_bet(player_amount, cfg, rng=random):
    """Return a virtual bot stake respecting all percentage, star and multiplier caps."""
    player_amount = max(1, int(player_amount))
    pct = rng.randint(cfg["min_percent"], cfg["max_percent"])
    amount = max(1, int(round(player_amount * pct / 100)))
    if cfg["upgrade_chance"] > 0 and rng.randint(1, 100) <= cfg["upgrade_chance"]:
        amount = int(round(amount * rng.uniform(1, cfg["max_multiplier"])))
    upper = min(cfg["max_bet"], int(player_amount * cfg["max_multiplier"]))
    if upper < cfg["min_bet"]:
        return 0
    return max(cfg["min_bet"], min(upper, amount))
