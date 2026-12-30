# TD-BL-1 to CHIRP

A CLI tool to make a TD-BL-1 Bluetooth dongle available to CHIRP on macOS as the port `/tmp/ttyBLE`.
Tested with a Baofeng UV-5R Mini (Stock and Open firmware).

## Install
Requires (Homebrew) Python 3 (`brew install python`).
The first run installs its own tools into `~/.chirp-ble`.
If asked, allow Bluetooth for Terminal (or System Settings → Privacy & Security → Bluetooth).

## Run
1. Plug the dongle into the radio and turn the radio on. Don't pair the dongle in macOS settings.
2. In Terminal, from the tool's folder:
   ```
   ./chirp-ble
   ```
3. Pick a speed (Enter = Standard):

   | Option | Use For |
   |---|---|
   | 1 Standard | Stock firmware |
   | 2 Fast | Uploads that fail with "No response from radio" (e.g. Open firmware) |
   | 3 Very slow | Last resort or old radios |

4. When it shows **Port ready: /tmp/ttyBLE**, open CHIRP, go to Radio → Download/Upload → Port → **Custom…**, and enter `/tmp/ttyBLE`.
5. Leave Terminal open while using; it reconnects by itself after the radio restarts. Press Ctrl-C to stop or close the Terminal session.

## Troubleshooting Tools
- `./chirp-ble scan` lists nearby devices; `./chirp-ble inspect` shows the dongle's Bluetooth details.
- `./chirp-ble reset` forgets the saved dongle (use after a replacement).
- `-v` prints a full data log. `--mtu N` / `--write-with-response` set the speed directly and skip the menu.

## Open UV-5R Mini Firmware Bug
Uploads (on Fast) write all channel memory, then end with "Bad ack writing block 8000": the Open firmware refuses CHIRP's final settings block. This is the radio, not the bridge. Read the radio back to check all channels updated.

### License
Copyright (C) 2026 T. Corven. TD-BL-1_to_CHIRP is free software: you can redistribute it and/or modify it under the terms of the **GNU General Public License, version 3 or (at your option) any later version** (`GPL-3.0-or-later`); see [`LICENSE`](LICENSE). It comes with no warranty.
