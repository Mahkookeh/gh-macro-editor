# G Hub Macro Editor

A small local editor for Logitech G HUB macros. It reads your `settings.db`, lets you
create and edit toggle and sequence macros with exact millisecond timings, and writes
them back safely.

## Features

- Shows every delay in exact milliseconds, marked prime or not.
- **+ Short / + Long / + Custom** add a random prime from an editable range.
- **Fix to nearest prime** and **Randomize** (kept prime, no repeats in a row).
- **Pattern…** builds repeated key/hold/gap sequences.
- **● Record** captures keystrokes in the editor or anywhere on Windows.
- Select with click, Shift+click or a drag box; drag steps with auto-scroll; cut, copy, paste; undo/redo.
- Import and export macros as `.json`.
- Saving refuses while G HUB is running, backs up `settings.db` first, and verifies the write.

## Requirements

- Python 3.9+ (standard library only, no packages to install)
- Windows for G HUB, recording anywhere, and closing/launching G HUB

## Usage

```
python gh_macro_editor.py
```

The editor opens at `http://127.0.0.1:<port>/`. Backups go to a `gh_macro_backups` folder
next to the script.

Options: `--db PATH`, `--port N`, `--no-browser`, `--backup-dir PATH`.

## Safety

Always keep a copy of `settings.db` before the first save. G HUB must be fully closed when
you save; otherwise it can overwrite changes when it exits.

## Status

Tested on a copy of a G HUB 2026.8 `settings.db` (Linux + headless Chrome). The Windows-only
parts (keyboard recording anywhere, closing/launching G HUB) are not yet tested on Windows.
