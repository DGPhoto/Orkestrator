# Orkestrator 4.0 rc2.1 — release notes

Version `4.0.0-rc2.1` is a release candidate. Try it on projects you have backed up.

Orkestrator is the new name of the product since 4.0. Your projects, their files and your settings stay where they are.

## Hotfix in rc2.1

Orkestrator asks the coding author to run only the tests for the task and the modules it changes, with at most
10 minutes per command. Orkestrator runs the full suite afterwards. Your saved Coding mode stays unchanged.
To update from rc2, use the [rc2.1 installer instructions](V4-RC2.1.md). The updater included in rc2
does not recognise this version number.

## What is new in rc2

- **Several projects at the same time.** Each project works by itself, with its own tasks, questions and log.
  `ork projects` lists them, `--project NAME` chooses one, `ork status --all` shows them together. The menu stays on its
  project until you choose *Switch project*.
- **See how the work is going.** `ork progress` shows a bar, the estimated time left and every task on one screen;
  `ork progress --watch` keeps it updated. `ork report` saves a report to read or share, as Markdown or as a web page.
- **Go on from where you were.** `ork --resume` continues the last work session with the same options, `ork history`
  shows the past ones.
- **Everything without the menu.** Each choice of the menu has a command that asks no questions, for scripts.
- **Control over your AI subscriptions.** `ork agents` shows who writes and who checks, lets you change them, and shows how
  much of the quota is used. You can be warned at some percentages, and stop new work from a limit. New projects warn
  at 50% and 75% and stop at 90%.
- **Quota balancing** (off until you turn it on). The work is shared between your assistants, so that one subscription
  is not used up while another one is free: `ork settings --authors-pool codex,claude --balancing on`.
- **Second review** (off until you turn it on). Another AI checks the work too, and only what both approve is merged:
  `ork settings --second-review always`.
- **Not only code.** A mode of work holds the instructions for the assistants. Coding and Writing are included, and you
  can make your own. The assistant that does the work is now called *author*; `coder` in your files is still accepted.
- **Work done by people or other tools.** Orkestrator can take it from a git branch and only check, review and merge it,
  also in a project without an AI author.
- **Emails** when something needs you (off until you set them up with `ork email setup`).
- **A safer installation**, which can be interrupted without losing the version before.
- **Planner**, an internal tool for who writes plans: `python3 -m orchestrator.planner`, explained in
  [PLANNER.md](PLANNER.md).

The complete list, with links to the details, is in the [changelog](../CHANGELOG.md).

## Updating from 4.0 rc1

Projects of rc1 work with rc2 without a conversion. The limits on the quota, the balancing, the second review and the
emails stay off until you turn them on.

**In a new folder: the rc1 installation stays, so you can go back.**

1. Stop every project: `ork stop`. Make a backup copy of the project settings.
2. Download rc2.1, extract it and start the installer with another folder, for example
   `python3 install.py --target "FOLDER"` (`py install.py --target "FOLDER"` on Windows).
3. Open a new terminal window. `ork version` must show `4.0.0-rc2.1`. If it does not, start `ork` from the new folder.
4. `ork doctor`, then `ork start`.

Do not delete the folder of rc1 and do not remove its installation while you may need it: the files of your rc1 projects
can also be there, in `instances`. When you have decided to stay with rc2, `ork projects --move` moves them to your data
folder.

**Over the present installation.** Start the installer and accept the suggested folder. It replaces rc1 and keeps
your projects. For future release candidates, choose the preview channel with `ork settings --update-channel preview`.
The stable channel takes only finished versions.

**Going back to rc1.** Stop every project, then use the `ork` program in the folder of rc1. Never let the two versions
work on the same project at the same time. Before that, undo in the project what rc1 does not know:

- write `coder` instead of `author` in `project.json` and in the plan, with one name and not a list;
- complete or suspend the tasks that take their work from a branch (`source`): rc1 would give them to its AI author;
- a mode of work is ignored: rc1 uses its instructions for code;
- the second review is not done.

## Updating from version 3

Projects of version 3 work with version 4: nothing is converted, and the commands of version 3 still exist.

- Stop version 3 and make a backup copy of the folder of your project settings.
- Install version 4 in a **new** folder: the installer does not write over the version 3 program.
- Open the project with `ork start --instance "FOLDER"`. The first time, Orkestrator may ask who you are.
- Every step, and the way back to version 3, are in section 14 of the guide
  ([English](guide/QUICKSTART-EN.md), [Italiano](guide/GUIDA-RAPIDA-IT.md)). What stays the same and what changes is in
  the [changelog](../CHANGELOG.md), under 4.0.0-rc1.
- An engine managed by the parent program of version 3 installs the newest published version by itself, also this one.
  To stay on version 3, stop that parent program first.

## Updating from a trial version of 4.0

This is for versions made before rc1.

- Install over the present installation. It is found and updated where it is, also in a folder with the earlier name:
  nothing has to be moved, and `ork doctor` names that folder.
- The installer removes the launchers and icons called `orchestrator` that it made itself. Files that you changed are
  kept, and the installer names them.
- Scripts that call `orchestrator` must call `ork` or `orkestrator`. `python -m orchestrator` works as before.
- The project now lives at `https://github.com/DGPhoto/Orkestrator.git`. An installation that uses the earlier address
  moves to this one by itself; an address chosen by you is kept. The repository was
  renamed from `github.com/dgphoto/orchestrator`: that address redirects to the new one.
- Questions and logs written by an earlier version keep their words; new ones are in English.

## Known limitations and planned work

### Always true

- An AI service receives the files of the project and the text of the tasks. Never put personal data, passwords or
  customer data there.
- Checks and AI assistants run with your own user account; there is no isolation from the rest of the computer. This is
  true also for work taken from a branch: accept only branches of people you trust.
- On Windows, some terminals end everything they started when they are closed. Orkestrator tells you when the window
  must stay open.

### Known in rc2

None of these is known to lose finished work. They are the starting point of the roadmap for 4.1 (`docs/roadmap/4.1/`, being
prepared on a separate branch), which decides what is done and when.

- **Windows and macOS.** The new functions of rc2 were tried on Linux; on the other systems they were only simulated.
  Real tries are still needed, above all for the windows, the live view, the installer and its launchers. Emails were
  tried without a real mail service or a real encrypted connection.
- **Checks.** No command repeats only the checks of a task. After a failure with an outside cause, or a change of only the
  time limit of a check, the task goes back to its author.
- **Sessions and approvals.** With Orkestrator stopped after a session that had its own autonomy, `ork approvals`, the menu
  and the reports use the autonomy of the project, so an approval can be missing from the list until `ork --resume`.
  The history shows an approval as given when it is sent, also if the engine then refuses it.
- **Progress and reports.** The estimate can promise a date with the disk almost full, and be too long when a short limit of
  a service ends first. `ork report --out FILE` replaces an existing file without asking.
- **Several projects.** A check that waits for a port used by another project writes nothing in the log. `ork --resume` can
  leave out a project whose stop was refused, or start again one that was already off when you stopped it.
- **Quota.** Reading the quota can delay commands and new steps, up to 15 seconds for each subscription that does not answer.
  "Raise the limit for this period" means up to 100%. If the reserve reaches its limit too, the work waits without a
  new question. If an assistant without a job is available only at times, the question about it can come back with
  another number. A record of the quota changed by hand can cause an error.
- **Second review.** New tasks can start while the second reviewer waits for its quota, so work to review can pile up. If the
  assistant asked with `ork review again` cannot review any more, that review is skipped, and this is shown. The general
  state can name the usage limit when the cause is another one. `dashboard.html` and `PROGRESS.md` do not show the second
  review.
- **Modes of work.** A mode chosen while a task is half way waits, and only the activity log says so; pausing that task is not
  enough. Some words are not adapted to the mode, and some fixed instructions for the AI are still in Italian. Editing or
  removing files and tasks by hand half way has rare cases, listed in [V51](V4-V51.md).
- **Work from a branch.** A check that changes branch in the working copy needs a repair by hand. Some questions still
  propose to send the work back to the AI: use `ork task deliver`. A source branch with a name like those made by
  Orkestrator could, very rarely, collide with them.
- **Emails.** A second question on the same task arrives only after the grouping time. If only some addresses are refused,
  the message says that emails are not sent. A password in `ORCH_SMTP_PASSWORD` is also visible to the git program that
  the report starts; it is not written anywhere.
- **Questions of version 3.** `python -m orchestrator questions` and the reports show their original text without the numbered
  choices. Answer them with `ork questions` and `ork answer`. The safety copy is not named in the log.
- **Installation.** With the default folder of Windows, very long names of project and task together can exceed the limit of
  260 characters: keep them short. After an interruption some messages are incomplete, for example they do not list the
  files moved to `kept-files`. An assistant installed outside the command list may need its full path.
- **Guides.** The beginner guides do not describe yet the resumed sessions, the history, the progress view, the reports, the
  emails and the change of the assistants, and still name the earlier folder of the projects. Use `ork help`,
  `ork COMMAND --help` and the documents linked in the changelog.
- **Tests of Orkestrator itself.** One test can fail between 01:00 and 02:00 UTC, some groups are slow, and one setting of the
  computer is not isolated.
