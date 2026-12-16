# Release notes

One note per release, newest first. The notes are a historical record: they describe the tool as it was on that
day, under the name it had then, Foreman until 2026-11-28. For how Workcard works today, use the
[documentation](../README.md).

These notes were written while the project lived in a private repository, `SteffenVetrhus/foreman`. Install
addresses in them name that repository: use `SteffenVetrhus/workcard` instead. When the project became public
(2026-12-16), the names of the project the notes' examples came from were replaced by made-up ones; nothing else
in them was changed.

| Date | Note | What changed |
|---|---|---|
| 2026-11-28 | [b](2026-11-28b.md) | Foreman is now Workcard: the `workcard` package, the `work` command, `fm` on its way out; what an installed machine must do |
| 2026-11-28 | [a](2026-11-28.md) | Fixes from the documentation audit: secrets, settings that were undone, reviews, diagnosis; `work dashboard --allow-host` |
| 2026-11-25 | [g](2026-11-25g.md) | A review that is killed or ends without a verdict is sent again by itself |
| 2026-11-25 | [f](2026-11-25f.md) | Dashboard additions for someone who looks at the board a few times a day |
| 2026-11-25 | [e](2026-11-25e.md) | A defect is only what breaks the card; follow-up notes |
| 2026-11-25 | [d](2026-11-25d.md) | A busy worker's changed record is pushed at most once a minute |
| 2026-11-25 | [b](2026-11-25b.md) | A quieter dashboard; standing lanes; leads may accept high-risk work |
| 2026-11-25 | [a](2026-11-25.md) | Idle workers back off their heartbeat |
| 2026-11-10 | [b](2026-11-10b.md) | Comma-joined values, visible corrections, scope checks, `work land`, path-triggered merge checks |
| 2026-11-10 | [a](2026-11-10.md) | A card that blocks the same way twice stops; no unfiltered full suites in cards |
| 2026-11-09 | [note](2026-11-09.md) | Control-repo commits, a safe `work update`, vendor fixes, review and test fixes |

There is no note "c" for 2026-11-25, and no note for the changes made between 2026-11-25 and 2026-11-28 other
than the fixes above. For those, read the commit history.

## Reading older notes

The notes point at places that have since moved:

- "README" sections: the README's content now lives under `docs/`. The table at the end of the
  [README](../../README.md#where-the-old-readme-sections-went) maps each old section to its page.
- `docs/control-repo.md`: now [The control repo](../explanation/control-repo.md) and
  [Tune the control repo](../how-to/tune-the-control-repo.md).

The version number in `work --version` is the count of commits on `main`, so every merge is a new version and the
notes are dated, not numbered.
