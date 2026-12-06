# Notes for Claude

- Build stamp: before every commit pushed to GitHub, set `BUILD` in
  `nago_launcher/common.py` to the current time in the owner's timezone
  (`TZ=Europe/Bucharest date '+%d-%m-%Y %H:%M'`). It shows in the lower-left
  corner of the app and is how the owner tells which version they're running.
