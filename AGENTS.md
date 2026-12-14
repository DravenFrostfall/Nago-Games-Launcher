# NAGO project instructions

- Before each commit intended for GitHub, set `BUILD` in
  `nago_launcher/common.py` to the current time in the owner's timezone using
  `TZ=Europe/Bucharest date '+%d-%m-%Y %H:%M'`. Include the change in that
  commit. The owner uses this stamp in the lower-left corner of the app to
  identify the running version.
- Develop on `develop` and push there. Merge into `main` only when the owner
  explicitly asks. Users download the stable version from `main`.

- See [MASTER_PLAN.md](MASTER_PLAN.md) for the roadmap, current phase and original assessment. Update its progress log when a milestone lands.
