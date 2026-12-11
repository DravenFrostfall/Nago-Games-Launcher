# Notes for Claude

- Build stamp: before every commit pushed to GitHub, set `BUILD` in
  `nago_launcher/common.py` to the current time in the owner's timezone
  (`TZ=Europe/Bucharest date '+%d-%m-%Y %H:%M'`). It shows in the lower-left
  corner of the app and is how the owner tells which version they're running.
- Branches: develop on `develop` (push there, not to a new `claude/…`
  branch); merge to `main` only when the owner says so. `main` is the
  stable branch people download.
