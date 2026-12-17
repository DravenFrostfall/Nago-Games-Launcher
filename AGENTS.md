# NAGO project instructions

These rules apply to every AI coding tool working on NAGO (Codex, Claude
Code, or any other). `CLAUDE.md` only points here, so keep all rules in this file.

- Before each commit intended for GitHub, set `BUILD` in
  `nago_launcher/common.py` to the current time in the owner's timezone using
  `TZ=Europe/Bucharest date '+%d-%m-%Y %H:%M'`. Include the change in that
  commit. The owner uses this stamp in the lower-left corner of the app to
  identify the running version.
- Develop on `develop` and push there. Merge into `main` only when the owner
  explicitly asks. Users download the stable version from `main`.
- See [MASTER_PLAN.md](MASTER_PLAN.md) for the roadmap, current phase and original assessment. Update its progress log when a milestone lands.
- **Handoff.** The owner switches between AI tools. Read
  [HANDOFF.md](HANDOFF.md) before starting work. Before the last push of a
  work session, rewrite it (don't append) so the next tool knows: what's
  half-done, what passes tests but is unverified in real games, code that
  looks wrong but is deliberate, and what's next. Keep it under a page and
  don't repeat what commit messages already say.
- When you write code that looks wrong but is on purpose, add a short comment
  saying why, so the next tool doesn't "fix" it back.
