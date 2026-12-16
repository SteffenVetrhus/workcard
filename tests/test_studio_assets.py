"""Game-studio round, part 1: recipes, binary-safe defaults, locks and cross-machine scope leases."""
import subprocess

import pytest

from workcard import recipes
from workcard.config import Config
from workcard.control import ControlRepo
from workcard.ledger import Ledger
from workcard.queue import FileQueue
from workcard.taskspec import CardError, parse_card


class LocalControl(ControlRepo):
    """Real claim/lock rules over a local folder; each transaction just runs against it."""

    def refresh(self):
        pass

    def ensure(self):
        pass

    def transact(self, mutate, message, attempts=1):
        return mutate(self.root)

    def file_on_origin(self, relpath):
        f = self.root / relpath
        return f.read_text(encoding="utf-8") if f.exists() else None


@pytest.fixture
def ctl(tmp_path):
    cfg = Config(home=tmp_path / "home", host="lap1")
    (cfg.control_dir / "claims").mkdir(parents=True)
    (cfg.control_dir / "locks").mkdir(parents=True)
    return LocalControl(cfg)


BUILTINS = {"quest": {"name": "The Drowned Lantern", "zone": "Ashen Marsh"},
            "creature": {"name": "Bog Lurker", "zone": "Ashen Marsh"}, "ui-screen": {"name": "Quest Journal"},
            "zone": {"name": "Ashen Marsh"}, "nightly-build": {}, "playtest-bot": {"zone": "Ashen Marsh"}}


# -- recipes ------------------------------------------------------------------------------------------
def test_every_builtin_recipe_expands_to_valid_cards(tmp_path):
    from workcard import planner
    from workcard.taskspec import TaskCard
    found = recipes.find(Config(home=tmp_path), cwd=tmp_path)
    assert set(BUILTINS) <= set(found)
    for name, params in BUILTINS.items():
        x = recipes.expand(found[name], params)
        card = TaskCard.model_validate(x["card"])
        if "children" in x:
            planner.validate_tree(x["children"], card)


def test_recipe_parameters_are_checked(tmp_path):
    quest = recipes.find(Config(home=tmp_path), cwd=tmp_path)["quest"]
    with pytest.raises(recipes.RecipeError, match="--zone"):
        recipes.expand(quest, {"name": "X"})
    with pytest.raises(recipes.RecipeError, match="no parameter"):
        recipes.expand(quest, {"name": "X", "zone": "Y", "colour": "red"})
    x = recipes.expand(quest, {"name": "The Drowned Lantern", "zone": "Ashen Marsh", "giver": "Old Mara"})
    assert "TheDrownedLantern" in x["children"][0]["scope"]["paths"][0]
    assert recipes.variants("n", "Bog lurker 2") == {"n": "Bog lurker 2", "n_slug": "bog-lurker-2", "n_snake": "bog_lurker_2",
                                                     "n_pascal": "BogLurker2", "n_camel": "bogLurker2"}


def test_game_repo_recipe_overrides_builtin_and_bad_placeholders_fail(tmp_path):
    repo = tmp_path / "game"
    (repo / ".foreman" / "recipes").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / ".foreman" / "recipes" / "quest.yml").write_text(
        "params: {name: {required: true}}\ncard: {title: 'Q {name}', goal: 'our own quest flow for {name}', "
        "acceptance: ['make test-{name_slug}']}\n", encoding="utf-8")
    (repo / ".foreman" / "recipes" / "broken.yml").write_text(
        "params: {}\ncard: {goal: 'uses {nope} placeholder here', acceptance: [x]}\n", encoding="utf-8")
    found = recipes.find(Config(home=tmp_path), cwd=repo)
    assert found["quest"].source == "game checkout" and found["zone"].source == "built-in"
    assert recipes.expand(found["quest"], {"name": "Lantern"})["card"]["acceptance"] == ["make test-lantern"]
    with pytest.raises(recipes.RecipeError, match="nope"):
        recipes.expand(found["broken"], {})


def test_filing_a_recipe_builds_the_tree_and_inherits_milestone(tmp_path):
    q = FileQueue(tmp_path / "q")
    found = recipes.find(Config(home=tmp_path), cwd=tmp_path)
    n, nodes = recipes.file(Config(home=tmp_path), q, None, "acme/game", found, "quest",
                            {**BUILTINS["quest"], "milestone": "Vertical slice", "priority": "P1"})
    top = q.get("acme/game", n)
    assert top.state == "planned" and len(nodes) == 3
    kid = parse_card(q.get("acme/game", nodes[2].number).body)
    assert kid.milestone == "Vertical slice" and kid.priority == "P1" and kid.depends_on == [nodes[0].number, nodes[1].number]
    assert all(q.get("acme/game", x.number).state == "proposed" for x in nodes)


def test_invalid_recipe_files_nothing(tmp_path):
    q = FileQueue(tmp_path / "q")
    bad = recipes.Recipe("bad", "", {}, {"parent": {"title": "p", "goal": "a parent that is big", "size": "S", "acceptance": ["x"]},
                                           "children": [{"title": "c", "goal": "too big a child here", "size": "M",
                                                         "acceptance": ["x"]}]}, "test")
    with pytest.raises(CardError, match="not smaller"):
        recipes.file(Config(home=tmp_path), q, None, "acme/game", {"bad": bad}, "bad", {})
    assert q.list("acme/game") == []


# -- binary-safe defaults -------------------------------------------------------------------------
def test_agents_are_warned_off_scenes_unless_allowed(tmp_path):
    from tests.test_safety import offline_worker
    from workcard.taskspec import TaskCard
    w, _ = offline_worker(tmp_path)
    card = TaskCard(goal="tune the marsh lighting", acceptance=["true"], scope={"paths": ["Assets/**"]},
                    allow_binary=["Assets/Scenes/Marsh.unity"])
    led = Ledger.create(tmp_path / "run", w.effective_card(card), {"key": "a/b#1"})
    assert led.record("tool", files=["Assets/Scripts/Quest.cs"]) == []
    assert led.record("tool", files=["Assets/Scenes/Marsh.unity"]) == []           # explicitly allowed
    assert "FORBIDDEN" in led.record("tool", files=["Assets/Prefabs/Lantern.prefab"])[0]


# -- locks and scope leases -------------------------------------------------------------------------
def test_person_lock_blocks_overlapping_claims_only(ctl):
    ok, msg = ctl.lock("acme/game", "Assets/Scenes/Marsh*", "me@desk", "lighting pass")
    assert ok and "locked" in msg
    assert not ctl.claim("acme/game#1", "r1", "claude", scope=["Assets/Scenes/**"])
    assert "me@desk" in ctl.last_refusal
    assert ctl.claim("acme/game#2", "r2", "claude", scope=["Assets/Scripts/Quests/**"])
    assert ctl.claim("acme/other#3", "r3", "claude", scope=["Assets/Scenes/**"])     # other repo: unaffected
    # jobs read the project: a build is not blocked by a person's lock, a bake that writes the scene is
    assert ctl.claim("acme/game#4", "r4", "job:unity", scope=["**"], kind="job")
    assert not ctl.claim("acme/game#5", "r5", "job:unity", exclusive=["Assets/Scenes/Marsh.unity"], kind="job")
    assert ctl.unlock("acme/game", None, "me@desk") == ["Assets/Scenes/Marsh*"]
    assert ctl.claim("acme/game#1", "r1", "claude", scope=["Assets/Scenes/**"])


def test_lock_refused_while_a_task_works_there_or_someone_else_holds_it(ctl):
    assert ctl.claim("acme/game#1", "r1", "claude", scope=["Assets/Scripts/AI/**"])
    ok, msg = ctl.lock("acme/game", "Assets/Scripts/AI/BogLurker.cs", "me@desk")
    assert not ok and "acme/game#1" in msg
    assert ctl.lock("acme/game", "Assets/Scenes/Marsh.unity", "me@desk")[0]
    ok, msg = ctl.lock("acme/game", "Assets/Scenes/**", "artist@pc")
    assert not ok and "me@desk" in msg
    assert ctl.lock("acme/game", "Assets/Scenes/Marsh.unity", "me@desk", ttl_s=-1)[0]   # renew/replace own lock
    assert ctl.locks() == []                                                            # expired immediately


def test_scope_leases_work_across_machines(ctl):
    other = LocalControl(Config(home=ctl.cfg.home, host="lap2"))
    assert ctl.claim("acme/game#1", "r1", "claude", scope=["Assets/Scripts/Quests/**"])
    assert not other.claim("acme/game#2", "r2", "codex", scope=["Assets/Scripts/**"])       # overlaps lap1's task
    assert "lap1" in other.last_refusal
    assert other.claim("acme/game#3", "r3", "codex", scope=["Assets/Scripts/UI/**"])
    assert not other.claim("acme/game#4", "r4", "codex", scope=["Docs/**"], parallel_safe=False)
    # jobs ignore scope overlap but never cross exclusive paths
    assert other.claim("acme/game#5", "r5", "job:unity", scope=["Assets/Audio/**"], kind="job")
    assert not ctl.claim("acme/game#8", "r8", "job:unity", scope=["Assets/**"], exclusive=["Assets/**"], kind="job")
    assert ctl.claim("acme/game#6", "r6", "job:unity", scope=["Assets/Scenes/**"],
                     exclusive=["Assets/Scenes/Marsh.unity"], kind="job")
    assert not other.claim("acme/game#7", "r7", "job:unity", exclusive=["Assets/Scenes/Marsh.unity"], kind="job")
    assert "exclusive" in other.last_refusal                                         # two writers: no
    assert other.claim("acme/game#9", "r9", "job:unity", scope=["Assets/Scenes/Marsh.unity"], kind="job")  # a reader: fine


# -- end to end (real git: slow) --------------------------------------------------------------------
@pytest.mark.slow
def test_scene_edit_by_agent_is_blocked_and_locked_scope_waits(env):
    from workcard.control import ControlRepo
    from workcard.taskspec import TaskCard, render_body
    from workcard.worker import Worker
    from tests.test_worker import run_workers
    q = FileQueue(env["qdir"])
    q.create("acme/app", "sneaky", render_body(TaskCard(goal="write Assets/Scenes/Marsh.unity", acceptance=["true"],
                                                        scope={"paths": ["Assets/**"]})), ["fm:ready"])
    q.create("acme/app", "waits", render_body(TaskCard(goal="write Docs/notes.txt", acceptance=["true"],
                                                       scope={"paths": ["Docs/**"]})), ["fm:ready"])
    me = ControlRepo(env["make_cfg"]("desk"))
    assert me.lock("acme/app", "Docs/**", "me@desk")[0]
    w = Worker(env["make_cfg"]("lap1"), queue=q, log=lambda m: None)
    run_workers(w)
    assert q.get("acme/app", 1).state == "blocked"
    assert any("Assets/Scenes/Marsh.unity" in c and "allow_binary" in c for c in q.comments("acme/app", 1))
    assert q.get("acme/app", 2).state == "ready"                     # locked: not claimed
    me.unlock("acme/app", "Docs/**", "me@desk")
    run_workers(w)
    assert q.get("acme/app", 2).state == "verified"
