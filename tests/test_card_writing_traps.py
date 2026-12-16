"""Card-writing traps from the night of 2026-11-25 (the-game): a `grep` check a Windows worker cannot run, a
correction whose findings name a file outside its scope, and `after` used where the card needed the other card's code."""
from workcard.taskspec import TaskCard, lint, paths_named


def _card(**kw):
    base = dict(goal="tidy the crafting note", acceptance=["python tools/check.py"], scope={"paths": ["docs/design/**"]},
                team="quests")
    base.update(kw)
    return TaskCard(**base)


def test_a_check_that_starts_with_a_unix_tool_is_warned_with_the_git_form():
    w = lint(_card(acceptance=['grep -q "D233" docs/design/crafting.md']))
    assert any("`grep`" in x and "Windows worker" in x and "git grep -q" in x for x in w)
    assert not any("Unix tool" in x for x in lint(_card(acceptance=["test -f docs/design/crafting.md"])))
    assert any("`cat`" in x for x in lint(_card(acceptance=["python tools/check.py && cat out.txt"])))


def test_git_grep_and_ordinary_commands_are_not_warned():
    for cmd in ("git grep -q D233 -- docs/design/crafting.md", "python tools/check.py", "node --test a/b.test.mjs",
                "dotnet test server -v q --filter FullyQualifiedName~FooTests"):
        assert not any("Unix tool" in x for x in lint(_card(acceptance=[cmd], scope={"paths": ["**"]}))), cmd


def test_a_per_os_command_is_the_authors_choice_and_is_left_alone():
    card = _card(acceptance=[{"cmd": "python tools/check.py", "os": {"linux": "grep -q D233 docs/design/crafting.md"}}])
    assert not any("Unix tool" in x for x in lint(card))


def test_ls_files_error_unmatch_counts_as_the_file_exists_pair_for_a_filter():
    card = _card(acceptance=["git ls-files --error-unmatch server/tests/FooTests.cs",
                             "dotnet test server -v q --filter FullyQualifiedName~FooTests"],
                 scope={"paths": ["server/tests/FooTests.cs"]})
    assert not any("filters tests by name" in x for x in lint(card))
    alone = _card(acceptance=["dotnet test server -v q --filter FullyQualifiedName~FooTests"],
                  scope={"paths": ["server/tests/FooTests.cs"]})
    assert any("filters tests by name" in x for x in lint(alone))


def test_paths_named_reads_paths_out_of_review_prose():
    text = ("In server/src/Sim/IronwrightKit.cs:120 the stun gives threat. See https://example.com/a/b.html and "
            "docs\\memory\\voyages.md. Version 0.1.265 and and/or are not paths; tools/content-stamp.py is.")
    assert paths_named(text) == ["server/src/Sim/IronwrightKit.cs", "docs/memory/voyages.md", "tools/content-stamp.py"]


def test_a_correction_whose_findings_name_a_file_outside_its_scope_is_warned():
    done = "Every review defect below is resolved:\n- [lead] tools/content-stamp.py leaves the client catalog out."
    card = _card(goal="Fix the review defect on #7: the stamp misses the catalog", done_when=done, fixes=7,
                 scope={"paths": ["server/content/achievements/**"]})
    w = [x for x in lint(card) if "findings name" in x]
    assert len(w) == 1 and "`tools/content-stamp.py`" in w[0]
    inside = card.model_copy(update={"scope": card.scope.model_copy(
        update={"paths": ["server/content/achievements/**", "tools/content-stamp.py"]})})
    assert not any("findings name" in x for x in lint(inside))


def test_a_forbidden_file_named_by_the_findings_is_warned_and_an_ordinary_card_is_not():
    done = "- [lead] fix server/content/zones/emberfall.mjs line 4"
    card = _card(done_when=done, corrects=7, scope={"paths": ["server/content/**"],
                                                    "forbid": ["server/content/zones/emberfall.mjs"]})
    assert any("findings name" in x and "emberfall.mjs" in x for x in lint(card))
    plain = _card(done_when="docs mention tools/content-stamp.py", scope={"paths": ["docs/design/**"]})
    assert not any("findings name" in x for x in lint(plain))


def test_after_alone_is_warned_and_build_on_or_depends_on_is_not():
    assert any("only orders" in x and "#1405" in x for x in lint(_card(after=[1405])))
    assert not any("only orders" in x for x in lint(_card(after=[1405], depends_on=[1405])))
    assert not any("only orders" in x for x in lint(_card(build_on=1405)))
    assert not any("only orders" in x for x in lint(_card()))


def test_a_filed_correction_carries_the_scope_warning_in_its_notes(tmp_path):
    from workcard import approval, mandate
    from workcard.config import Config
    from workcard.queue import FileQueue
    from workcard.taskspec import render_body
    from tests.test_studio_assets import LocalControl
    queue = FileQueue(tmp_path / "q")
    head = TaskCard(goal="author the achievements catalog", acceptance=["python tools/check.py"],
                    scope={"paths": ["server/content/achievements/**"]}, team="engine")
    n = queue.create("acme/app", "catalog", render_body(head, ""), ["fm:verified"])
    control = LocalControl(Config(home=tmp_path / "home", host="lap1"))
    approval.record(control, [queue.get("acme/app", n)], "owner")       # the correction copies the approved text
    defects = [{"role": "lead", "by": "lead:engine", "note": "tools/content-stamp.py leaves the client catalog out."}]
    key = mandate.file_correction(queue, control, f"acme/app#{n}", defects, "test", None)
    body = queue.get("acme/app", int(key.split("#")[1])).body
    assert "**Scope warning:**" in body and "`tools/content-stamp.py`" in body
    inside = [{"role": "lead", "by": "lead:engine", "note": "server/content/achievements/first-list.mjs has a typo."}]
    key = mandate.file_correction(queue, control, f"acme/app#{n}", inside, "test", None)
    assert "Scope warning" not in queue.get("acme/app", int(key.split("#")[1])).body
