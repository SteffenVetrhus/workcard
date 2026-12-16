"""What a dollar figure means, per vendor. Every place Workcard shows money goes through here.

Vendors report cost very differently:

| adapter                                 | billing        | what its usd is                                         |
|-----------------------------------------|----------------|---------------------------------------------------------|
| `claude` on a Claude subscription       | subscription   | `total_cost_usd`: the API list-price EQUIVALENT, not billed |
| `claude` with an API key (env_from)     | api            | `total_cost_usd`: billed to the API account              |
| `managed` (Managed Agents)              | api            | `list_cost`: billed                                      |
| `codex` on a ChatGPT plan               | subscription   | none: plan usage, measured in tokens only                |
| `codex` with an OpenAI API key          | api            | none reported: billed, but Workcard cannot see the amount |
| `cloud` (Claude Code on the web)        | subscription   | none reported                                            |

So a sum over "usd" mixes money paid with list-price estimates of plan usage. Workcard keeps them apart: **billed**
(api vendors) counts against `monthly_usd` caps and mandate limits; **equivalent** (subscription vendors) is shown
as `≈$…` so you can compare effort, never as spend.

The billing of a vendor is inferred from its adapter (an API key in `env_from`/`env`, or kind `managed`, means api)
and can be set explicitly in team.toml: `[billing] claude = "subscription"`, `claude-api = "api"`.
"""
from __future__ import annotations

API_KEYS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY", "AZURE_OPENAI_API_KEY")
API, SUBSCRIPTION = "api", "subscription"
ALIASES = {"metered": API, "api": API, "credits": API, "subscription": SUBSCRIPTION, "plan": SUBSCRIPTION}


def billing(cfg, vendor: str | None) -> str:
    """"api" (dollars are billed) or "subscription" (dollars, if any, are a list-price equivalent)."""
    v = vendor or ""
    if not v:
        return API                                   # unknown (old records): count it, so limits stay conservative
    explicit = str((getattr(cfg, "billing", None) or {}).get(v, "")).strip().lower()
    if explicit in ALIASES:
        return ALIASES[explicit]
    a = (getattr(cfg, "adapters", None) or {}).get(v) or {}
    kind = a.get("kind") or v
    if kind == "managed":
        return API
    keys = set((a.get("env_from") or {}).keys()) | set((a.get("env") or {}).keys())
    if keys & set(API_KEYS):
        return API
    return SUBSCRIPTION


def reports_cost(cfg, vendor: str | None) -> bool:
    """Whether the vendor's runs carry a dollar figure at all (Codex and cloud sessions do not)."""
    a = (getattr(cfg, "adapters", None) or {}).get(vendor or "") or {}
    return (a.get("kind") or vendor or "") in ("claude", "managed")


def split(cfg, per_vendor: dict[str, float]) -> dict:
    """{billed, equivalent, by_vendor: {v: {usd, billing, reported}}} from {vendor: usd}."""
    out = {"billed": 0.0, "equivalent": 0.0, "by_vendor": {}}
    for v, usd in (per_vendor or {}).items():
        b = billing(cfg, v)
        out["billed" if b == API else "equivalent"] += float(usd or 0)
        out["by_vendor"][v] = {"usd": round(float(usd or 0), 2), "billing": b, "reported": reports_cost(cfg, v)}
    out["billed"], out["equivalent"] = round(out["billed"], 2), round(out["equivalent"], 2)
    return out


def split_results(cfg, results: list[dict]) -> dict:
    """The same split over run results ({vendor, cost_usd}); a result records its billing when it was made, which
    wins over today's settings (a vendor moved from API key to subscription keeps its history)."""
    out = {"billed": 0.0, "equivalent": 0.0, "unreported": 0}
    for r in results:
        usd = r.get("cost_usd")
        if usd is None:
            out["unreported"] += 1
            continue
        b = r.get("billing") or billing(cfg, r.get("vendor"))
        out["billed" if b == API else "equivalent"] += float(usd)
    out["billed"], out["equivalent"] = round(out["billed"], 2), round(out["equivalent"], 2)
    return out


def fmt(usd, bill: str, reported: bool = True) -> str:
    """`$12.34` for billed money, `≈$41.20 sub` for a plan's list-price equivalent, `no cost reported` when the
    vendor gives none."""
    if usd is None or (not reported and not usd):
        return "plan, tokens only" if bill == SUBSCRIPTION else "billed, cost not reported"
    return f"${float(usd):.2f}" if bill == API else f"≈${float(usd):.2f} sub"


def summary(cfg, per_vendor: dict[str, float]) -> str:
    """One line: `billed $12.34 · plan usage ≈$41.20 (not billed)`."""
    s = split(cfg, per_vendor)
    parts = [f"billed ${s['billed']:.2f}"]
    if s["equivalent"]:
        parts.append(f"plan usage ≈${s['equivalent']:.2f} (list-price equivalent, not billed)")
    return " · ".join(parts)
