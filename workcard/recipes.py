"""Recipes: repeatable game work (a quest, a creature, a zone, a nightly build) as parameterised
card trees. Expanding one costs no tokens and produces the same well-formed plan every time.

Search order (later wins on a name clash):
  1. built-in starters      workcard/templates/recipes/*.yml
  2. the game repo clone    <FOREMAN_HOME>/repos/<owner__repo>/.workcard/recipes/*.yml, as they are on its fetched
                            base branch (base_recipes), not in its working tree
  3. the current checkout   <git root of cwd>/.workcard/recipes/*.yml

In 2 and 3 a repo's recipes are read from `.foreman/recipes/`, where they lived before, when `.workcard/recipes/` holds
none (names.repo_paths). `.foreman/` is also a run's folder, which a worker's clone ignores: a card can change a recipe
only in the new place.

A recipe has `params`, then either `card` (one task) or `parent` + `children` (a tree; children may
nest like an `work plan` breakdown). Strings use {placeholders}; every param `p` also gets `p_slug`,
`p_snake`, `p_pascal` and `p_camel` variants. Write literal braces as {{ and }}.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from . import names
from .taskspec import CardError, TaskCard, render_body
from .util import run, today

BUILTIN_DIR = Path(__file__).parent / "templates" / "recipes"
CARD_LEVEL = ("milestone", "priority")          # applied to the top card, inherited by children


class RecipeError(Exception):
    pass


@dataclass
class Recipe:
    name: str
    description: str
    params: dict
    body: dict
    source: str
    meta: dict = field(default_factory=dict)

    def summary(self) -> dict:
        return {"name": self.name, "description": self.description, "source": self.source,
                "params": {k: {"required": bool(v.get("required")), "default": v.get("default"),
                               "help": v.get("help", "")} for k, v in self.params.items()}}


def _words(s: str) -> list[str]:
    return [w for w in re.split(r"[^A-Za-z0-9]+", str(s)) if w]


def variants(name: str, value) -> dict:
    words = _words(value)
    pascal = "".join(w[:1].upper() + w[1:] for w in words)
    return {name: value, f"{name}_slug": "-".join(w.lower() for w in words),
            f"{name}_snake": "_".join(w.lower() for w in words), f"{name}_pascal": pascal,
            f"{name}_camel": pascal[:1].lower() + pascal[1:]}


def load(path: Path, source: str, text: str | None = None) -> Recipe:
    """The recipe in the file `path`, or in `text` when the file was read from a commit (base_recipes)."""
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8") if text is None else text) or {}
    except yaml.YAMLError as e:
        raise RecipeError(f"{path}: invalid YAML ({e})") from e
    if not ("card" in data) ^ ("parent" in data and "children" in data):
        raise RecipeError(f"{path}: needs either `card` or `parent` + `children`")
    body = {k: data[k] for k in ("card", "parent", "children") if k in data}
    return Recipe(data.get("name") or Path(path).stem, data.get("description", ""), data.get("params") or {},
                  body, source)


def _git_root(cwd) -> Path | None:
    p = run(["git", "rev-parse", "--show-toplevel"], cwd=cwd, check=False, timeout=30)
    return Path(p.stdout.strip()) if p.returncode == 0 and p.stdout.strip() else None


def base_recipes(cfg, repo: str, clone: Path) -> list[tuple[str, str]] | None:
    """[(path, text)] of the recipe files on the fetched base branch (`origin/<base>`) of the worker's clone, or None
    when the clone has no such ref (its working tree is read then). The worker fetches that clone and never checks it
    out again, because worktrees hang off it, so its working tree stays at the commit of the first clone: before
    2026-11-28 a recipe added to the repo later was never found there."""
    import fnmatch
    if not (clone / ".git").exists():
        return None
    try:
        ref = f"origin/{cfg.repo(repo).base}"
    except Exception:
        ref = "origin/main"
    for folder in names.repo_paths("recipes"):          # the new place, else the old one
        listed = run(["git", "-c", "core.quotepath=false", "ls-tree", "--name-only", ref, folder + "/"], cwd=clone,
                     check=False, timeout=60)
        if listed.returncode != 0:
            return None
        out = []
        for path in sorted(l.strip() for l in listed.stdout.splitlines() if fnmatch.fnmatch(l.strip(), "*.y*ml")):
            shown = run(["git", "show", f"{ref}:{path}"], cwd=clone, check=False, timeout=60)
            if shown.returncode == 0:
                out.append((path, shown.stdout))
        if out:
            return out
    return []


def recipe_dir(root: Path) -> Path:
    """The folder of a checkout's own recipes: `.workcard/recipes`, or `.foreman/recipes` while only that one has any."""
    new, old = (Path(root) / p for p in names.repo_paths("recipes"))
    return old if not any(new.glob("*.y*ml")) and any(old.glob("*.y*ml")) else new


def find(cfg, repo: str | None = None, cwd=None) -> dict[str, Recipe]:
    dirs = [(BUILTIN_DIR, "built-in", None)]
    if repo:
        clone = cfg.home / "repos" / repo.replace("/", "__")
        dirs.append((recipe_dir(clone), f"{repo} clone", base_recipes(cfg, repo, clone)))
    root = _git_root(cwd or Path.cwd())
    if root:
        dirs.append((recipe_dir(root), f"{root.name} checkout", None))
    found: dict[str, Recipe] = {}
    for d, source, on_base in dirs:
        if on_base is None:                         # a folder; the worker's clone is read from its fetched base instead
            on_base = [(f, None) for f in sorted(d.glob("*.y*ml"))] if d.is_dir() else []
        for f, text in on_base:
            r = load(f, source, text)
            found[r.name] = r
    return found


def _fill(obj, values: dict):
    if isinstance(obj, str):
        try:
            return obj.format_map(values)
        except KeyError as e:
            raise RecipeError(f"unknown placeholder {{{e.args[0]}}} in {obj!r}") from None
        except (ValueError, IndexError) as e:
            raise RecipeError(f"bad placeholder in {obj!r}: {e}") from None
    if isinstance(obj, list):
        return [_fill(x, values) for x in obj]
    if isinstance(obj, dict):
        return {k: _fill(v, values) for k, v in obj.items()}
    return obj


def resolve_params(recipe: Recipe, given: dict) -> dict:
    unknown = sorted(set(given) - set(recipe.params) - set(CARD_LEVEL))
    if unknown:
        raise RecipeError(f"recipe {recipe.name} has no parameter(s) {', '.join(unknown)}; "
                          f"it takes: {', '.join(recipe.params) or 'none'}")
    values: dict = {"date": today()}
    missing = []
    for name, spec in recipe.params.items():
        spec = spec or {}
        if name in given and given[name] not in (None, ""):
            values.update(variants(name, given[name]))
        elif "default" in spec:
            values.update(variants(name, spec["default"]))
        elif spec.get("required", True):
            missing.append(name)
    if missing:
        raise RecipeError(f"recipe {recipe.name} needs: {', '.join('--' + m for m in missing)}")
    return values


def expand(recipe: Recipe, given: dict) -> dict:
    """Fill a recipe. Returns {"title", "card", "notes"} for a single card, or additionally
    {"children": [...]} (the `work plan` breakdown shape) for a tree."""
    values = resolve_params(recipe, given)
    top = _fill(recipe.body.get("card") or recipe.body["parent"], values)
    title = top.pop("title", None) or recipe.name
    notes = top.pop("notes", "")
    for k in CARD_LEVEL:
        if given.get(k):
            top[k] = given[k]
    out = {"title": title, "card": top, "notes": f"{notes}\n\nFrom recipe `{recipe.name}` ({recipe.source}).".strip()}
    if "children" in recipe.body:
        out["children"] = _fill(recipe.body["children"], values)
    return out


def file(cfg, queue, control, repo: str, recipes: dict[str, Recipe], name: str, given: dict,
         approve_by: str | None = None, scheduled: bool = False) -> tuple[int, list]:
    """Validate the whole expansion, then file it (proposed). Returns (top issue, child nodes). A team.toml schedule
    (`scheduled`, e.g. the nightly build) may run the full suite: `[cards] forbid_acceptance` is not applied to it."""
    from . import planner
    from .taskspec import filing_errors, split_joined
    if name not in recipes:
        raise RecipeError(f"no recipe {name!r}; available: {', '.join(sorted(recipes)) or 'none'}")
    x = expand(recipes[name], given)
    try:
        card = TaskCard.model_validate(split_joined(x["card"]))
        refused = filing_errors(card, cfg, repo, forbid=not scheduled)
        if refused:
            raise CardError(f"recipe {name}: " + "; ".join(refused))
        if "children" in x:                                         # nothing is filed unless all of it is valid
            planner.validate_tree(x["children"], card, cfg=cfg, repo=repo, forbid=not scheduled)
    except CardError:
        raise
    except Exception as e:
        raise CardError(f"recipe {name} produced an invalid card: {e}") from e
    n = queue.create(repo, x["title"], render_body(card, x["notes"]), ["fm:proposed"])
    nodes = planner.file_plan(queue, repo, n, x["children"], cfg, forbid=not scheduled) if "children" in x else []
    if approve_by:
        planner.approve(queue, repo, n, control, approve_by)
    return n, nodes
