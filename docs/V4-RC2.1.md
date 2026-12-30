# Orkestrator 4.0.0-rc2.1

In rc2, an author could spend its entire turn running tests that Orkestrator would run again.
For a small change, that could mean losing the work of a whole turn.

## What changes

The author receives the same instructions in new and existing Coding projects.

- Run only the task's own test files and the test files for the modules you change.
- Never run the whole suite. Avoid `unittest discover` over all files, `pytest` without a selection
  and the project's validation command. Orkestrator runs the full suite after the author finishes.
- Limit each test command to 10 minutes.

This limit is an instruction to the author. The engine's time limits and automatic checks stay the same.

## Updating from rc2

The updater shipped with rc2 skips version numbers ending in `-rc2.1`, even on the preview channel.
Stop your projects, back up your settings and run the rc2.1 installer. Check that `ork version` shows
`4.0.0-rc2.1` before restarting your projects.

From rc2.1 on, the updater recognises such numbers. On the preview channel the order is `4.0.0-rc2`,
`4.0.0-rc2.1`, `4.0.0-rc3`, `4.0.0`, then `4.1.x`. The stable channel never offers a release candidate.

## Limits

Writing and modes you made yourself do not receive the rule. If a mode of your own is for code, add the rule to
its `author.md`.

## Why existing projects keep working

Each project saves its chosen mode with a checksum. Changing the files of Coding 1.0 or 1.1 would cause
a warning and leave existing projects using the earlier text. Both versions keep their original files.
The engine adds the rule when preparing the author's request, after choosing the template. This also covers
projects without a mode and leaves the record of previously checked work intact.

The wizard includes the rule in the project's `templates/author.md`. The engine recognises both the old
and new default files, so changing modes still works. Reviewer instructions stay the same.
