"""Code repositories on disk: clones, worktrees and review checkouts, building on accepted or upstream work, and committing what an agent left.

Part of the worker daemon (see workcard/worker/__init__.py for how the parts fit together)."""
from __future__ import annotations

import shutil
import threading
from pathlib import Path

from .. import mergeq, state
from .. import testscope
from ..control import key_path
from ..queue import Issue
from ..taskspec import TaskCard
from ..util import (iso, match_any, run)
from .common import CLONE_TIMEOUT_S, EXCLUDES, GIT_TIMEOUT_S, LandFirst, Running
from .runs import churn_paths, locked_path


class WorkspaceMixin:
    """Code repositories on disk: clones, worktrees and review checkouts, building on accepted or upstream work, and committing what an agent left."""

    # -- execution ----------------------------------------------------------------------------
    def _git(self, cwd, *args, check=True, timeout=GIT_TIMEOUT_S):
        return run(["git", *args], cwd=cwd, check=check, timeout=timeout)

    def _repo_lock(self, repo: str) -> threading.Lock:
        with self.mu:
            return self._repo_locks.setdefault(repo, threading.Lock())

    def _repo_dir(self, repo: str) -> Path:
        return self.cfg.home / "repos" / repo.replace("/", "__")

    def _take_warm_slot(self, repo: str) -> int | None:
        size = int((self.cfg.unity or {}).get("warm_worktrees", 0) or 0)
        with self.mu:
            used = {r.warm_slot for r in self.running.values() if r.repo == repo and r.warm_slot is not None}
            return next((i for i in range(size) if i not in used and (repo, i) not in self._warm_taken
                         and (repo, i) not in self._warm_quarantine), None)

    def _resolve_base(self, issue: Issue, card: TaskCard, repo_dir: Path, rc, pins: dict | None = None) -> str:
        """The exact commit this generation starts from: the card's `base`, the verified commit of
        `build_on`, the accepted commit of `base_from`/`corrects`, or the head of the repo's base
        branch now (recorded at claim)."""
        if card.base:
            return self._git(repo_dir, "rev-parse", "--verify", f"{card.base}^{{commit}}").stdout.strip()
        if card.start_from is not None:
            sha = (pins or {}).get(f"{issue.repo}#{card.start_from}", {}).get("sha")
            if not sha:
                raise ValueError(f"#{card.start_from} has no verified commit to start from")
            return self._git(repo_dir, "rev-parse", "--verify", f"{sha}^{{commit}}").stdout.strip()
        source = card.corrects or card.base_from
        if source is not None:
            sha = (self.control.task(f"{issue.repo}#{source}").get("accepted") or {}).get("sha")
            if not sha:
                raise ValueError(f"#{source} has no accepted commit to start from")
            return self._git(repo_dir, "rev-parse", "--verify", f"{sha}^{{commit}}").stdout.strip()
        return self._git(repo_dir, "rev-parse", f"origin/{rc.base}").stdout.strip()

    def _worktree(self, issue: Issue, card: TaskCard, r: Running) -> tuple[Path, str, str]:
        """A fresh worktree for this generation, on its own branch fm/<n>/g<gen>, at the exact base.
        Never reuses or deletes another generation's worktree or branch."""
        code_repo = card.repo or issue.repo
        rc = self.cfg.repo(code_repo)
        repo_dir = self._repo_dir(code_repo)
        with self._repo_lock(code_repo):      # serialise clone/fetch/worktree ops on this object store
            if not (repo_dir / ".git").exists():
                repo_dir.parent.mkdir(parents=True, exist_ok=True)
                run(["git", "clone", "-q", "-c", "core.longpaths=true", rc.clone_url, str(repo_dir)],
                    timeout=CLONE_TIMEOUT_S)
            self._git(repo_dir, "fetch", "-q", "origin", "--prune")
            if not self._git(repo_dir, "config", "user.email", check=False).stdout.strip():
                self._git(repo_dir, "config", "user.name", f"foreman@{self.cfg.host}")
                self._git(repo_dir, "config", "user.email", f"foreman@{self.cfg.host}.local")
            exclude = repo_dir / ".git" / "info" / "exclude"
            text = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
            missing = [e for e in EXCLUDES if e not in text.splitlines()]
            if missing:
                exclude.parent.mkdir(parents=True, exist_ok=True)
                exclude.write_text(text.rstrip("\n") + "\n" + "\n".join(missing) + "\n", encoding="utf-8")
            r.inputs = self._pins(issue, card)
            base_sha = self._resolve_base(issue, card, repo_dir, rc, r.inputs)
            branch = state.branch(issue.key, r.generation)
            slot = self._take_warm_slot(code_repo)
            if slot is not None:
                # Warm pool: reuse a checkout so Unity's Library/ (the import cache) survives between runs.
                self._warm_taken.add((code_repo, slot))
                r.warm_slot = slot
                wt = self.cfg.home / "warm" / code_repo.replace("/", "__") / f"w{slot}"
                if (wt / ".git").exists():
                    self._git(wt, "checkout", "-q", "-f", "-B", branch, base_sha)
                    self._git(wt, "clean", "-q", "-ffdx", "-e", "Library/")
                    return wt, branch, base_sha
            else:
                # `<n>-g<gen>`: a generation is unique per task, and the run id (40 more characters) pushed Windows
                # paths under deep Unity trees past MAX_PATH. The run id is in .foreman/card.json.
                wt = (self.cfg.home / "worktrees" / code_repo.replace("/", "__") / f"{issue.number}-g{r.generation}")
            self._git(repo_dir, "worktree", "prune")
            self._git(repo_dir, "worktree", "add", "-q", "-f", "-B", branch, str(wt), base_sha)
        return wt, branch, base_sha

    def _review_checkout(self, code_repo: str, sha: str, tag: str) -> Path:
        """A detached checkout of exactly `sha` for a review role: its own worktree, never the builder's, so a
        reviewer starts from a clean tree and cannot disturb the run's evidence or another review."""
        repo_dir = self._repo_dir(code_repo)
        rwt = self.cfg.home / "reviews" / code_repo.replace("/", "__") / tag
        with self._repo_lock(code_repo):
            if not (repo_dir / ".git").exists():
                repo_dir.parent.mkdir(parents=True, exist_ok=True)
                run(["git", "clone", "-q", "-c", "core.longpaths=true", self.cfg.repo(code_repo).clone_url,
                     str(repo_dir)], timeout=CLONE_TIMEOUT_S)
            if self._git(repo_dir, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode:
                self._git(repo_dir, "fetch", "-q", "origin", "--prune", check=False)
                self._git(repo_dir, "fetch", "-q", "origin", sha, check=False)
            if rwt.exists():
                self._git(repo_dir, "worktree", "remove", "--force", str(rwt), check=False)
                shutil.rmtree(rwt, ignore_errors=True)
            self._git(repo_dir, "worktree", "prune")
            rwt.parent.mkdir(parents=True, exist_ok=True)
            self._git(repo_dir, "worktree", "add", "-q", "-f", "--detach", str(rwt), sha)
        return rwt

    def _drop_review_checkout(self, code_repo: str, rwt: Path) -> None:
        with self._repo_lock(code_repo):
            self._git(self._repo_dir(code_repo), "worktree", "remove", "--force", str(rwt), check=False)
        shutil.rmtree(rwt, ignore_errors=True)

    def _build_on_accepted(self, issue: Issue, card: TaskCard, r: Running, wt: Path, base_sha: str) -> str:
        """Merge the accepted commits of the dependencies that have not landed yet into the fresh worktree and return
        the commit the run starts from: the branch head when there are none, otherwise the merge on top of it. That
        commit is the run's base everywhere (the diff a reviewer reads, the risk, the scope check), so what a
        dependency brought is never taken for this card's change. Each one is recorded in `r.inputs` with `early`:
        the record then says what this result was built on (state.moved_early_inputs, mergeq._early_wait).
        A dependency that does not merge cleanly raises LandFirst: resolving it is its own merge fix's work, not this
        card's agent's, and two resolutions of one conflict would not agree."""
        deps = self._early_deps(issue, card)
        if not deps:
            if self._starts_from_head(card) and card.depends_on and mergeq.start_on_accepted(self.cfg) \
                    and not self.control.task(issue.key).get("land_first") and self._waiting_to_land(issue, card):
                raise LandFirst("a dependency is no longer accepted")    # it changed between the release and the claim
            return base_sha
        hooks = self.cfg.home / "empty-hooks"
        hooks.mkdir(parents=True, exist_ok=True)
        merged = []
        for key, pin in deps:
            sha = pin["sha"]
            if self._git(wt, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode != 0:
                self._git(wt, "fetch", "-q", "origin", sha, check=False)
            if self._git(wt, "merge-base", "--is-ancestor", sha, "HEAD", check=False).returncode == 0:
                continue                                 # already in the base (or in an earlier dependency of this run)
            p = self._git(wt, "-c", "commit.gpgsign=false", "-c", f"core.hooksPath={hooks.as_posix()}",
                          "-c", f"user.name=foreman@{self.cfg.host}", "-c", f"user.email=foreman@{self.cfg.host}.local",
                          "merge", "--no-ff", "--no-edit", "-q", "-m",
                          f"fm #{issue.number}: build on {key} (accepted {sha[:12]}, not merged yet)", sha, check=False)
            if p.returncode != 0:
                self._git(wt, "merge", "--abort", check=False)
                self._git(wt, "reset", "-q", "--hard", base_sha, check=False)
                raise LandFirst(f"{key} at {sha[:12]} does not merge cleanly onto the base branch")
            merged.append((key, pin))
            r.inputs[key] = {"sha": sha, "run_id": pin.get("run_id"), "early": True}
        if not merged:
            return base_sha
        r.branch_head = base_sha
        r.built_on = ("## Built on accepted work\nThis worktree is the base branch plus work that is accepted and "
                      "waits in the merge queue:\n" + "\n".join(f"- {k} at `{p['sha'][:12]}`" for k, p in merged)
                      + "\nBuild on it as if it were on the base branch already. Do not revert or redo it.")
        self.log(f"{issue.key}: built on {', '.join(k for k, _ in merged)} (accepted, not merged yet)")
        return self._git(wt, "rev-parse", "HEAD").stdout.strip()

    def _give_back_to_land(self, issue: Issue, r: Running, e: LandFirst) -> None:
        """A run that could not be built on its accepted dependency: nothing was attempted, so the claim is given back
        uncounted (as for a vendor over its limit) and the record is told to wait for the landing, so no machine
        tries the same merge again. One comment says so."""
        key = issue.key
        try:
            ok = self.control.release_unattempted(key, r.run_id, r.generation, None, None, False, e.why)
        except Exception as e2:                        # the lease expires and the card is requeued as usual
            self.log(f"{key}: could not give the run back ({e2}); its lease expires instead")
            return
        r.submitted = True
        if not ok:
            r.lost = True
            self.log(f"lost {key}: generation {r.generation} no longer holds the lease")
            return
        self.log(f"{key}: {e.why}; run {r.run_id} given back, the card waits for its dependency to land")
        try:
            self.control.set_task_state(key, "ready", expect=("ready",), land_first={"at": iso(), "why": e.why})
            self.queue.set_state(issue.repo, issue.number, "ready")
            r.final_state = "ready"
            self._comment(issue.repo, issue.number,
                          f"Workcard: this card was to start on its dependency's accepted commit, but {e.why}. It was "
                          "not attempted and does not count as a run; it starts once the dependency has landed.")
        except Exception as e2:
            self.log(f"could not publish that {key} was given back (the reconciler will project it): {e2}")

    def _rebuild_moved(self, issues: list) -> None:
        """A verified card built on a dependency's accepted commit (`_build_on_accepted`) that is no longer what stands
        for that dependency (a correction superseded it, or it was cancelled): a new generation builds it again on what
        stands now, without a mandate and without a person, at most `[merge] max_rebases` times per card. An accepted
        one is sent back by the merge queue (mergeq._rebuild_accepted), which never merges it as built."""
        limit = int(mergeq.settings(self.cfg)["max_rebases"])
        for i in issues:
            if i.closed or i.state not in ("verified", "review") or i.key in self.running:
                continue
            rec = self.control.task(i.key)
            moved = state.moved_early_inputs(rec, self.control.task) if rec.get("state") == "verified" else []
            if not moved:
                continue
            what = ", ".join(m["key"] for m in moved)
            n = int(rec.get("auto_rebuilds") or 0)
            if n >= limit:
                self._skip_once(i.key, f"moved:{rec['generation']}", f"{what} moved under it again; rebuilt {n} times "
                                f"already (max_rebases {limit}), it waits for a person")
                continue
            try:
                if not self.control.rebuild_stale(i.key, "foreman:dependency-moved", counted=True):
                    continue
                self.queue.set_state(i.repo, i.number, "ready")
                self._comment(i.repo, i.number, f"Workcard: this card was built on the accepted commit of {what}, which is "
                                                "no longer what will land. It runs again on what stands now.")
                self.log(f"{i.key}: rebuilding, {what} moved after it was built on its accepted commit")
            except Exception as e:
                self.log(self.redact(f"{i.key}: could not rebuild it after {what} moved: {type(e).__name__}: {e}"))

    def _accepted_deps(self, issue: Issue, card: TaskCard, wt: Path) -> list[tuple[str, str]]:
        """A correction (`fixes:`) builds on the reviewed commit, which lacks the code of the cards it `depends_on`
        (#476 needed #475's wire events and the agent may not cherry-pick). Their accepted commits that are not in the
        worktree yet are merged in, as for `integrates:`."""
        if card.fixes is None:
            return []
        out = []
        for n in card.depends_on:
            if n in card.integrates:
                continue
            key = f"{issue.repo}#{n}"
            rec = self.control.task(key)
            sha = (rec.get("accepted") or {}).get("sha") if rec.get("state") in ("accepted", "merged") else None
            if sha and self._git(wt, "merge-base", "--is-ancestor", sha, "HEAD", check=False).returncode != 0:
                if self._git(wt, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode != 0:
                    self._git(wt, "fetch", "-q", "origin", sha, check=False)
                out.append((key, sha))
        return out

    def _integrate(self, issue: Issue, card: TaskCard, r: Running, wt: Path) -> None:
        """Integrator cards: merge each pinned upstream commit into the worktree; a correction also gets the accepted
        commits of the cards it depends on. A commit that does not merge cleanly is left for the agent, with the exact
        command; the run only passes once all are in."""
        todo = [(f"{issue.repo}#{n}", (r.inputs.get(f"{issue.repo}#{n}") or {}).get("sha")) for n in card.integrates]
        todo += self._accepted_deps(issue, card, wt)
        if not todo:
            return
        merged, left = [], []
        for key, sha in todo:
            if not sha:
                continue
            p = self._git(wt, "merge", "--no-ff", "--no-edit", "-q", sha, check=False)
            if p.returncode == 0:
                merged.append((key, sha))
                continue
            self._git(wt, "merge", "--abort", check=False)
            left.append((key, sha))
        r.unmerged = left
        r.integrated = [k for k, _ in merged + left]
        r.integrated_shas = [sha for _, sha in merged + left]
        lines = ["## Integration", "This card combines the pinned revisions of its upstream tasks into one candidate."
                 if card.integrates else "This correction also needs the accepted code of the cards it depends on."]
        lines += [f"- merged cleanly: {k} at `{s[:12]}`" for k, s in merged]
        lines += [f"- not merged (overlaps earlier work): {k} at `{s}`. Run `git merge {s}`, resolve the conflicts "
                  f"so both sides' intent survives, and commit." for k, s in left]
        lines.append("Then wire the pieces together, and make the acceptance checks pass on the combined result.")
        r.integration = "\n".join(lines)

    def _own_changes(self, wt: Path, base: str, shas: list[str], head: str = "HEAD") -> list[str] | None:
        """Files this run itself changed: different from the base AND from every commit it integrated. A merge fix
        or integrator merges upstream work, and a file that is exactly as upstream left it is that work, not this
        run's (2026-11-08: merge fixes failed the binary check on every texture the original had changed).
        None when nothing was integrated (then base..HEAD is the run's change)."""
        if not shas:
            return None
        own = set(self._git(wt, "diff", "--name-only", f"{base}..{head}", check=False).stdout.splitlines())
        for sha in shas:
            own &= set(self._git(wt, "diff", "--name-only", f"{sha}..{head}", check=False).stdout.splitlines())
        return sorted(own)

    def _binary_violations(self, card: TaskCard, wt: Path, base: str, integrated: list[str] | None = None) -> list[str]:
        """Files changed on this branch that the team forbids by default (scenes, prefabs, art)
        and the card did not allow. Agent tasks only: jobs such as a lightmap bake declare
        `allow_binary` for what they produce. Files that came in unchanged from an integrated commit are not counted."""
        forbid = (self.cfg.defaults or {}).get("forbid", [])
        if not forbid:
            return []
        changed = self._own_changes(wt, base, integrated or [])
        if changed is None:
            changed = self._git(wt, "diff", "--name-only", f"{base}..HEAD", check=False).stdout.splitlines()
        return [f for f in changed if match_any(f, forbid) and not match_any(f, card.allow_binary)
                and not match_any(f, self.derived)]

    def _changed_files(self, wt: Path, a: str, b: str) -> dict[str, str]:
        """{path: "A" | "M" | "D" | ...} between two commits. A renamed file is a deletion and an addition, so moving a
        file away counts as changing it, and names are read unquoted whatever characters they hold."""
        out = self._git(wt, "diff", "--name-status", "--no-renames", "-z", a, b).stdout.split("\0")
        return {path: status[:1] for status, path in zip(out[::2], out[1::2])}

    def _locked_changes(self, card: TaskCard, wt: Path, r: Running, base: str) -> list[str]:
        """Files the card's own `scope.forbid` locks and this run's commit changed. Judged on the commit, not on what the
        agent reported, so an edit through the shell counts. Not counted: derived files, what came in with a commit
        Workcard merged before the agent started, and, for a commit left to the agent to merge, a file exactly as that
        commit has it or one both sides had changed (the merge itself has to write it)."""
        if not card.scope.forbid:
            return []
        start = r.start_sha or base
        hit = {p for p in self._changed_files(wt, start, "HEAD") if locked_path(card, p) and not match_any(p, self.derived)}
        for _, sha in (r.unmerged if hit else []):
            fork = self._git(wt, "merge-base", start, sha, check=False).stdout.strip()
            if not fork:
                continue
            both = set(self._changed_files(wt, fork, sha)) & set(self._changed_files(wt, fork, start))
            hit &= set(self._changed_files(wt, sha, "HEAD"))
            hit -= both
        return sorted(hit)

    def _private_dir(self, key: str, run_id: str) -> Path:
        """The worker's own files for one agent run (its permission settings), under the Workcard home and outside every
        worktree: the run directory is inside the worktree, where the agent may edit files."""
        return self.cfg.home / "agent-settings" / key_path(key) / run_id

    def _commit(self, wt: Path, message: str) -> None:
        # The user's global git config must not hang or break a headless commit.
        hooks = self.cfg.home / "empty-hooks"
        hooks.mkdir(parents=True, exist_ok=True)
        self._git(wt, "-c", "commit.gpgsign=false", "-c", f"core.hooksPath={hooks.as_posix()}",
                  "commit", "-q", "--no-verify", "-m", message)

    def _drop_churn(self, wt: Path, base_sha: str, card, led, gen_steps) -> list[str]:
        """Revert files outside the card's scope that the agent never edited: an editor or importer rewrote them (2026-11-08:
        #649 committed 30 `.png.meta` and a URP settings asset that Unity re-serialised on that laptop). Only when the vendor
        reports the files it edits; generated outputs and derived files are kept. Returns the reverted paths."""
        st = led.state() if led is not None else {}
        if not st.get("files_measured"):
            return []
        out = self._git(wt, "diff", "--cached", "--name-status", "--no-renames", base_sha, check=False).stdout
        changed = [(line.split(chr(9), 1)[0], line.split(chr(9), 1)[1].strip()) for line in out.splitlines() if chr(9) in line]
        gen_out = [p for a in gen_steps for p in (getattr(a, "outputs", None) or [])]
        churn = churn_paths(changed, list(card.scope.paths), [*self.derived, *gen_out], st.get("files") or [],
                            locked=lambda p: locked_path(card, p))
        if testscope.scope_fields(self.cfg, card):         # a test edited through the shell is not reported as edited
            churn = [(s, p) for s, p in churn if not testscope.covers(self.cfg, p, card.scope.forbid)]
        if not churn:
            return []
        for status, path in churn:
            if status.startswith("A"):
                self._git(wt, "rm", "-q", "--cached", "-f", "--", path, check=False)
                try:
                    (Path(wt) / path).unlink()
                except OSError:
                    pass
            else:
                self._git(wt, "checkout", base_sha, "--", path, check=False)
        self._git(wt, "add", "-A")
        return [p for _, p in churn]

    def _remove_worktree(self, issue: Issue, wt: Path) -> None:
        with self._repo_lock(issue.repo):
            self._git(self._repo_dir(issue.repo), "worktree", "remove", "--force", str(wt), check=False)
        if wt.exists():
            shutil.rmtree(wt, ignore_errors=True)
