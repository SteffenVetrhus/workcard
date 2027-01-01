"""The worker daemon: one per machine.

loop: requeue expired leases -> for each approved, ready issue that this machine can run and has a
free slot for: claim (CAS) -> worktree -> agent or job -> verify acceptance -> PR/comment -> release

A separate heartbeat thread renews leases. If a lease turns out to be lost (laptop slept, clock
skew, network), the run is stopped and never touches GitHub: another worker owns the task now.

The worker is split by domain. The Worker class (daemon.py) holds the lifecycle and is composed of
one mixin per area of work; the pure parts have modules of their own:

  vendors.py           VendorsMixin: Agent vendors on this machine
  selfupdate.py        SelfUpdateMixin: Updating Workcard on this machine without a person
  reconcile.py         ReconcileMixin: Keeping the board, the control repo and GitHub in agreement
  scheduling.py        SchedulingMixin: Choosing what this machine starts next
  workspace.py         WorkspaceMixin: Code repositories on disk
  runs.py              RunsMixin: One run of a card from start to verdict
  reviews.py           ReviewsMixin: Reviews of a verified commit
  leads.py             LeadsMixin: Team leads' sessions
  directing.py         DirectingMixin: The automatic director
  acceptance.py        AcceptanceMixin: Accepting verified work in a team's name, the merge queue, and the report of a finished run
  notices.py           NoticesMixin: What Workcard tells people
  common.py            constants, Running, the exceptions, small helpers
  briefs.py            the review, lead, triage and director briefs
  session_results.py   reading what a review, triage or director session left

Everything the old workcard/worker.py module offered is importable from workcard.worker as before.
"""
from __future__ import annotations

from .common import (  # noqa: F401
    CAPS_EVERY_S,
    CLONE_TIMEOUT_S,
    DAYS,
    DIRECTOR_ROLE,
    DIRECTOR_RULES,
    OLD_DIRECTOR_RULES,
    EXCLUDES,
    ARTIFACT_EXPIRY_S,
    GC_EVERY_S,
    GIT_TIMEOUT_S,
    HEARTBEAT_RETRY_S,
    HEARTBEAT_TOLERANCE_S,
    LATE_RESOLVE,
    LEAD_DIFF_CHARS,
    LandFirst,
    LeaseLost,
    MERGE_CHECK_S,
    PreflightFailed,
    RECONCILE_EVERY_S,
    REVIEW_BY,
    Running,
    SESSION_EXIT,
    SKILL_MAX_CHARS,
    SubmitFailed,
    URGENT_FIELDS,
    VendorLimited,
    _MOVING,
    _age_min,
    _calm,
    _heartbeat_state,
    _int_setting,
    _urgent_state,
    new_run_id,
    schedule_due,
    slugify,
)
from .daemon import (  # noqa: F401
    Worker,
)
from .briefs import (  # noqa: F401
    RULES_MAX_CHARS,
    _failing_lines,
    _record_file,
    _record_instructions,
    director_prompt,
    lead_prompt,
    review_prompt,
    scoped_rules,
    triage_prompt,
)
from .session_results import (  # noqa: F401
    LEAD_COMMAND,
    PATH_TOKEN,
    SHELL_TOOLS,
    SHELL_WRAPPER,
    _amend_of,
    _event_texts,
    _reviewer_json,
    _shell_command,
    automated_verdict,
    director_from_output,
    names_missing_path,
    parse_lead_command,
    verdict_from_output,
)
from .runs import (  # noqa: F401
    _block_cause,
    churn_paths,
    locked_path,
    flaky_checks,
    integrates_upstream,
    scope_mismatch,
)
