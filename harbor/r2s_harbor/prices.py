"""List prices for tokens and cost (harbor/README.md, "Tokens and cost").

Harbor prices a run through LiteLLM's price table, after the run, from the token counts in the agent's own logs; the
Terminal-Bench leaderboard sums those per-trial costs. LiteLLM downloads that table from GitHub when first imported, and
if the download fails it silently uses the copy inside the package, which may not list the newest models (litellm
1.111.1 has no GPT-6.x: Codex runs then get no cost). So this module, imported with the r2s_harbor package (every
`-e r2s_harbor...` environment and `-a r2s_harbor.agents...` agent), turns the download off and loads harbor/prices.json,
our pinned copy of LiteLLM's entries for the models we run, into LiteLLM. Stock agents (-a codex, -a claude-code) are
then priced from it too, as long as the run uses one of our environments.
"""
import json
import os
import re
from pathlib import Path

# A thinking level some CLIs append to the model name (agy: gemini-4-carbon-high, gemini-4-neon-xhigh).
EFFORT_SUFFIX = re.compile(r"-(?:minimal|low|medium|high|xhigh|max)$")


def price_keys(model):
    """LiteLLM price-table keys to try for a model name, most specific first. The table lists Gemini models as
    gemini/<name>, without a thinking level."""
    if not model:
        return []
    bare = model.split("/", 1)[-1]
    base = EFFORT_SUFFIX.sub("", bare)
    keys = [model, bare, base] + [f"{p}/{n}" for p in ("gemini", "vertex_ai") for n in (bare, base)]
    return list(dict.fromkeys(keys))


PRICES = Path(__file__).resolve().parents[1] / "prices.json"
# LiteLLM downloads its price table from GitHub when first imported. If that fails it silently uses the copy inside
# the package, which may not list the newest models (litellm 1.111.1 has no GPT-6.x: Codex runs then get no cost), and
# when it works the prices are whatever the table says that day. So: no download, and our pinned entries on top.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")


def load_prices():
    """Put harbor/prices.json's entries into LiteLLM's table (Harbor prices Codex and Claude Code through it). Returns
    a label for the table, or None without LiteLLM."""
    try:
        import litellm
        data = json.loads(PRICES.read_text())
    except (ImportError, OSError, ValueError):
        return None
    # register_model also files the model under its provider, which LiteLLM's cost function needs to find it
    quiet = litellm.suppress_debug_info
    litellm.suppress_debug_info = True                 # it prints a provider list for models it files by their entry
    try:
        litellm.register_model({k: {**litellm.model_cost.get(k, {}), **v} for k, v in data["models"].items()})
    finally:
        litellm.suppress_debug_info = quiet
    return f"harbor/prices.json, read {data['_read']} from LiteLLM's table"


PRICE_TABLE = load_prices()


def litellm_price(model):
    """(key, entry) of the first LiteLLM price entry for this model, or (None, None)."""
    try:
        import litellm
    except ImportError:
        return None, None
    for k in price_keys(model):
        e = litellm.model_cost.get(k)
        if isinstance(e, dict) and e.get("input_cost_per_token") is not None:
            return k, e
    return None, None


def litellm_version():
    """The price table in use, for the record."""
    try:
        from importlib.metadata import version
        return f"{PRICE_TABLE} (litellm {version('litellm')})" if PRICE_TABLE else f"litellm {version('litellm')}"
    except Exception:                               # noqa: BLE001
        return PRICE_TABLE


