# NAGO project instructions

## Shared project: read this first

The owner works on NAGO with more than one AI coding tool, currently Codex
and Claude Code, switching between them. Another tool may have changed the
code since your last session, and you won't remember that session anyway.

1. **Read [HANDOFF.md](HANDOFF.md) before each task.** Check the working
   tree and sync with `origin/develop` before editing. Preserve local work.
   Reread the handoff after syncing or whenever another tool changes it.
2. **Update HANDOFF.md with every change set**, including docs and config.
   Include it in the same commit as the changes. If leaving work uncommitted,
   update it before handing back control. Read-only tasks need no update.
   Replace stale details and preserve open items from both tools. Keep it
   to one page covering current work, outstanding checks, deliberate quirks
   and next steps. Leave commit history to Git.
3. When you write code that looks wrong but is on purpose, add a short comment
   saying why, so the next tool doesn't "fix" it back.

All rules live in this file. `CLAUDE.md` only points here.

## Rules

- Before each commit intended for GitHub, set `BUILD` in
  `nago_launcher/common.py` to the current time in the owner's timezone using
  `TZ=Europe/Bucharest date '+%d-%m-%Y %H:%M'`. Include the change in that
  commit. The owner uses this stamp in the lower-left corner of the app to
  identify the running version.
- Develop on `develop` and push there. Merge into `main` only when the owner
  explicitly asks. Users download the stable version from `main`.
- Games own only shortcuts to companion apps. Never automatically delete,
  move, overwrite or prune apps in NAGO_HOME/companions. Unlinking, removal,
  prefix cleanup and History deletion must leave those files intact. Only
  the user removes them manually. Preserve shortcuts through History.
- Keep artwork sharp. Prepare covers for their exact display area at the
  window's pixel ratio. Avoid a second resize when painting cached images.
- No window grows without the owner's say-so, ever. Tell them clearly first.
  Before proposing or adding a control, render the real window at its normal
  size and measure its height and scrolling before and after. Make room by
  compacting what is there. Never shrink text for it.
- No tiny text. The owner has asked for this many times. Nothing anywhere
  is smaller than 13px (`MIN_TEXT_PX` in common.py; tests/test_text_floor.py
  fails on any literal size below it, and computed sizes must clamp to it).
  Text in windows and dialogs (message boxes, the Remove dialog, their
  switches) is tooltip size: 15px body, 14px switch descriptions. Never
  shrink text to make something fit; shorten the wording or change the
  layout instead.
- Important deletes (installation, Wine prefix, save backups, anything
  permanent) need a press-and-hold confirm: use `NAGOHoldButton`, or
  `hold_buttons=` / `NAGOMessageBox.confirm_delete` for message boxes.
- Track outstanding work and hardware checks in [TODO.md](TODO.md).
  Keep architectural safeguards and current decisions in [HANDOFF.md](HANDOFF.md).
