# NAGO project instructions

## Shared project: read this first

The owner works on NAGO with more than one AI coding tool, currently Codex
and Claude Code, switching between them. Another tool may have changed the
code since your last session, and you won't remember that session anyway.

1. **Before starting work, read [HANDOFF.md](HANDOFF.md).** It says where the
   last session left off: what's half-done, what's unverified in real games,
   code that looks wrong but is deliberate, and what's next.
2. **Before the last push of a work session, rewrite HANDOFF.md** (replace it,
   don't append). Keep it under a page and don't repeat what commit messages
   already say.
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
- See [MASTER_PLAN.md](MASTER_PLAN.md) for the roadmap, current phase and original assessment. Update its progress log when a milestone lands.
