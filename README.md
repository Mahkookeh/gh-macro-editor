# G Hub Macro Editor

An editor for Logitech G HUB macros. It reads G HUB's `settings.db`, lets you create and edit
toggle and sequence macros with exact millisecond timings, and writes them back safely.

**Web app:** https://mahkookeh.github.io/gh-macro-editor/ (Chrome or Edge recommended)

## Features

- Shows every delay in exact milliseconds, marked prime or not.
- **+ Short / + Long / + Custom** add a random prime from an editable range.
- **Fix to nearest prime** and **Randomize** (kept prime, no repeats in a row).
- **Pattern…** builds repeated key/hold/gap sequences.
- **● Record** captures keystrokes.
- Select with click, Shift+click or a drag box; drag steps with auto-scroll; cut, copy, paste; undo/redo.
- Import and export macros as `.json`.
- Saving backs up `settings.db` first and verifies the write.

## Two versions

| | Web app | Desktop (`gh_macro_editor.py`) |
|---|---|---|
| Install | Nothing | Python 3.9+ (standard library only) |
| Record keys in this window | ✓ | ✓ |
| Record keys anywhere (e.g. in game) | — | ✓ (Windows) |
| Detects G HUB running | ✓ in the copy-back command | ✓ |
| Closes / launches G HUB for you | — | ✓ (Windows) |
| Saves in place | — (download + one-line copy command) | ✓ |

### Web app

1. Fully close G HUB (tray icon → right-click → **Quit**).
2. Open the web app and click **Open settings.db**. In the file dialog, paste
   `%LOCALAPPDATA%\LGHUB\settings.db` into the **File name** box and press Enter.
3. Edit, then **Save to G Hub**. The updated file is downloaded as `settings.new_<time>.db`.
4. Copy the one-line PowerShell command the editor shows and run it in Terminal. It checks that
   G HUB is closed, backs up the current file to `LGHUB\gh_macro_backups\`, and copies the new one in.

Chrome doesn't let web pages write into AppData, so step 4 can't be done by the page itself.
The desktop version saves in place with no extra step.

Everything runs in your browser (SQLite via [sql.js](https://github.com/sql-js/sql.js), bundled in
`vendor/`). Your settings file is never uploaded.

### Desktop

```
python gh_macro_editor.py
```

It opens the editor at `http://127.0.0.1:<port>/`. Backups go to a `gh_macro_backups` folder next to
the script. Options: `--db PATH`, `--port N`, `--no-browser`, `--backup-dir PATH`.

## Safety

G HUB must be fully closed when you save. Otherwise it overwrites the changes when it exits. Keep a
copy of `settings.db` before your first save.

## Development

Both versions are generated from `src/` (`editor.html`, `server.py`, `web_backend.js`):

```
python build.py
```

This writes `gh_macro_editor.py` and `index.html`. Edit the files in `src/`, not the generated ones.

## Status

Tested on a copy of a G HUB 2026.8 `settings.db` with headless Chrome. Not yet tested on Windows:
recording anywhere, closing/launching G HUB, and the web app's PowerShell copy-back command.
