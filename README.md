# arc2zen

Migrate your data from **Arc** to **Zen** browser on macOS.

| Data | How it's transferred | Validated |
|------|----------------------|-----------|
| Spaces / pinned tabs / folders | Netscape **bookmarks HTML** you import into Zen | ✅ 5/5 tabs on this machine |
| Saved passwords | Decrypted to a **Firefox/Zen CSV** you import in `about:logins` | ✅ format `v10`, standard decrypt |
| Browsing history | Written **directly into Zen's `places.sqlite`** | ✅ integrity_check ok, FK clean |

History is the only step that touches Zen's live database; it always makes a
timestamped backup first and refuses to run while Zen is open.

## Requirements

- macOS, Python 3
- `pip install pycryptodome` *(optional — only for passwords; falls back to the
  system `openssl` if missing)*

## Usage

```bash
# 1. Bookmarks / pinned tabs / spaces  -> ./export/arc_bookmarks.html
python3 arc2zen.py bookmarks

# 2. Passwords  -> ./export/arc_passwords.csv   (chmod 600, plaintext!)
#    Run this in your OWN Terminal: macOS shows a Keychain dialog you must
#    approve ("...wants to use the Arc Safe Storage key" -> Allow / login pw).
python3 arc2zen.py passwords

# 3. History  -> Zen's places.sqlite   (QUIT ZEN FIRST: Cmd-Q)
python3 arc2zen.py history                 # all history
python3 arc2zen.py history --history-days 90   # only last 90 days

# Everything at once
python3 arc2zen.py all

# Preview without writing anything
python3 arc2zen.py all --dry-run
```

### Importing into Zen

- **Bookmarks:** Zen ▸ Bookmarks ▸ Manage Bookmarks ▸ Import & Backup ▸
  *Import Bookmarks from HTML* ▸ pick `export/arc_bookmarks.html`.
  Each Arc Space becomes a folder (Pinned / Tabs subfolders); anything Arc had
  archived lands under **Ungrouped (Arc)**.
- **Passwords:** open `about:logins` ▸ `⋯` menu ▸ *Import from a CSV file* ▸
  pick `export/arc_passwords.csv`. **Then delete the CSV** — it holds plaintext
  passwords (`rm export/arc_passwords.csv`).
- **History:** nothing to import — it's already in `places.sqlite`. Zen
  recomputes awesomebar/frecency ranking on its next idle.

## Flags

| Flag | Meaning |
|------|---------|
| `--dry-run` | Show what would happen, write nothing |
| `--history-days N` | Only import history newer than N days |
| `--force` | Re-import history even if a previous import was recorded |
| `--zen-profile NAME` | Target a specific Zen profile dir (default: auto-detect) |
| `--arc-dir DIR` | Override Arc support dir |
| `--out-dir DIR` | Where bookmarks/passwords files are written (default `./export`) |
| `-y`, `--yes` | Don't prompt for confirmation |

## Safety notes

- Source files are read from copies; the live Arc DBs are never modified.
- History import backs up `places.sqlite` to
  `places.sqlite.arc2zen-backup-<timestamp>` before writing, and records a marker
  so a second run won't silently duplicate visits (override with `--force`).
- To undo a history import: quit Zen, restore the backup over `places.sqlite`.

## What is *not* migrated

Cookies/sessions, extensions, Arc Boosts/Easels, and per-folder visual styling.
Bookmarks carry the organization; history and passwords carry the rest.
