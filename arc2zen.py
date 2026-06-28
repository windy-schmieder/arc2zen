#!/usr/bin/env python3
"""
arc2zen — migrate your data from Arc browser to Zen browser (macOS).

Transfers:
  • bookmarks   Arc Spaces / pinned tabs / folders  -> Netscape bookmarks HTML
                (import in Zen via  Bookmarks > Manage Bookmarks > Import & Backup
                 > Import Bookmarks from HTML)
  • passwords   Arc saved logins (decrypted)         -> Firefox/Zen CSV
                (import in Zen via  about:logins  >  ⋯  >  Import from a CSV file)
  • history     Arc browsing history                 -> written directly into Zen's
                places.sqlite  (Zen MUST be closed)

Subcommands:
    python3 arc2zen.py bookmarks [--out FILE]
    python3 arc2zen.py passwords [--out FILE]
    python3 arc2zen.py history   [--history-days N] [--force]
    python3 arc2zen.py all       [...]

Common flags:
    --dry-run        show what would happen, write nothing
    --arc-dir DIR    override Arc support dir
    --zen-profile P  Zen profile dir name (default: auto-detect default profile)
    --out-dir DIR    where to drop generated files (default: ./export)
    -y / --yes       don't prompt for confirmation

Inspired by github.com/ivnvxd/arc-export and github.com/rafcabezas/arc2zen,
but self-contained and adapted to the live data layout on this machine.
"""
from __future__ import annotations

import argparse
import base64
import configparser
import csv
import datetime as dt
import html
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

HOME = Path.home()
ARC_DIR_DEFAULT = HOME / "Library/Application Support/Arc"
ZEN_DIR = HOME / "Library/Application Support/zen"

# Chrome epoch (1601-01-01) -> Unix epoch (1970-01-01) offset, in microseconds.
CHROME_EPOCH_OFFSET_US = 11644473600000000

# ---------------------------------------------------------------------------
# small utilities
# ---------------------------------------------------------------------------

def log(msg: str = "") -> None:
    print(msg, flush=True)


def die(msg: str) -> "NoReturn":  # type: ignore[name-defined]
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(1)


def confirm(prompt: str, assume_yes: bool) -> bool:
    if assume_yes:
        return True
    try:
        return input(f"{prompt} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def ts() -> str:
    return dt.datetime.now().strftime("%Y%m%d-%H%M%S")


def copy_db_snapshot(src: Path) -> Path:
    """Copy a possibly-locked SQLite db (plus -wal/-shm) to a temp file we can read."""
    tmpdir = Path(tempfile.mkdtemp(prefix="arc2zen-"))
    dst = tmpdir / src.name
    shutil.copy2(src, dst)
    for ext in ("-wal", "-shm"):
        side = Path(str(src) + ext)
        if side.exists():
            shutil.copy2(side, str(dst) + ext)
    return dst


def zen_is_running() -> bool:
    try:
        out = subprocess.run(
            ["pgrep", "-lf", "zen"], capture_output=True, text=True
        ).stdout
    except FileNotFoundError:
        return False
    for line in out.splitlines():
        low = line.lower()
        if "zen.app/contents/macos" in low or low.split(" ", 1)[-1].endswith("/zen"):
            return True
    return False


def detect_zen_profile(explicit: str | None) -> Path:
    profiles_dir = ZEN_DIR / "Profiles"
    if explicit:
        p = profiles_dir / explicit
        if not p.exists():
            die(f"Zen profile not found: {p}")
        return p
    # Prefer the [Install*] Default= entry in profiles.ini (the actively used one).
    ini = ZEN_DIR / "profiles.ini"
    if ini.exists():
        cfg = configparser.ConfigParser()
        cfg.read(ini)
        for section in cfg.sections():
            if section.startswith("Install") and cfg.has_option(section, "Default"):
                rel = cfg.get(section, "Default")
                cand = ZEN_DIR / rel
                if cand.exists():
                    return cand
        # fall back to the profile that has places.sqlite and is most recently used
    candidates = [p for p in profiles_dir.glob("*") if (p / "places.sqlite").exists()]
    if not candidates:
        die("could not locate a Zen profile with places.sqlite")
    candidates.sort(key=lambda p: (p / "places.sqlite").stat().st_mtime, reverse=True)
    return candidates[0]


# ---------------------------------------------------------------------------
# BOOKMARKS  (StorableSidebar.json -> Netscape HTML)
# ---------------------------------------------------------------------------

def _global_space_container(sidebar_json: dict) -> dict:
    for c in sidebar_json["sidebar"]["containers"]:
        if isinstance(c, dict) and "spaces" in c and "items" in c:
            return c
    die("could not find the spaces/items container in StorableSidebar.json")


def _space_container_ids(space: dict) -> dict[str, list[str]]:
    """Return {'pinned': [ids], 'unpinned': [ids]} for a space."""
    out: dict[str, list[str]] = {"pinned": [], "unpinned": []}
    seq = space.get("newContainerIDs") or []
    kind = None
    for el in seq:
        if isinstance(el, dict):
            for k in ("pinned", "unpinned"):
                if k in el:
                    kind = k
                    break
        elif isinstance(el, str) and kind:
            out[kind].append(el)
    return out


def build_bookmarks_html(arc_dir: Path) -> str:
    sidebar_path = arc_dir / "StorableSidebar.json"
    if not sidebar_path.exists():
        die(f"missing {sidebar_path}")
    data = json.loads(sidebar_path.read_text())
    container = _global_space_container(data)

    items = {it["id"]: it for it in container["items"] if isinstance(it, dict) and "id" in it}

    # reverse index: parentID -> [child item ids]
    by_parent: dict[str, list[str]] = {}
    for it in items.values():
        pid = it.get("parentID")
        if pid:
            by_parent.setdefault(pid, []).append(it["id"])

    # Arc links children two ways: a node's own childrenIds list (authoritative
    # order) AND children pointing back via parentID. Some folders are only
    # reachable one way, so we union both.
    children: dict[str, list[str]] = {}
    for nid, it in items.items():
        seen: list[str] = []
        for cid in it.get("childrenIds") or []:
            if cid in items and cid not in seen:
                seen.append(cid)
        for cid in by_parent.get(nid, []):
            if cid not in seen:
                seen.append(cid)
        if seen:
            children[nid] = seen

    def ordered_children(node_id: str) -> list[str]:
        return children.get(node_id, [])

    emitted: set[str] = set()

    # spaces: the "spaces" array alternates [id-string, space-dict, ...]
    spaces = [s for s in container["spaces"] if isinstance(s, dict)]

    lines: list[str] = []
    lines.append("<!DOCTYPE NETSCAPE-Bookmark-file-1>")
    lines.append('<META HTTP-EQUIV="Content-Type" CONTENT="text/html; charset=UTF-8">')
    lines.append("<TITLE>Bookmarks</TITLE>")
    lines.append("<H1>Bookmarks</H1>")
    lines.append("<DL><p>")
    root_title = f"Arc (migrated {dt.date.today().isoformat()})"
    lines.append(f'    <DT><H3>{html.escape(root_title)}</H3>')
    lines.append("    <DL><p>")

    n_tabs = 0

    def emit_tab(it: dict, indent: str) -> None:
        nonlocal n_tabs
        tab = it.get("data", {}).get("tab", {})
        url = tab.get("savedURL")
        if not url:
            return
        title = it.get("title") or tab.get("savedTitle") or url
        lines.append(f'{indent}<DT><A HREF="{html.escape(url, quote=True)}">{html.escape(title)}</A>')
        n_tabs += 1

    def emit_node(node_id: str, indent: str) -> None:
        it = items.get(node_id)
        if not it or node_id in emitted:
            return
        emitted.add(node_id)
        d = it.get("data", {})
        if isinstance(d, dict) and "tab" in d:
            emit_tab(it, indent)
        else:
            # folder / list
            title = it.get("title") or "Folder"
            lines.append(f'{indent}<DT><H3>{html.escape(title)}</H3>')
            lines.append(f"{indent}<DL><p>")
            for cid in ordered_children(node_id):
                emit_node(cid, indent + "    ")
            lines.append(f"{indent}</DL><p>")

    for idx, space in enumerate(spaces, 1):
        emoji = (space.get("customInfo") or {}).get("iconType", {}).get("emoji_v2", "")
        name = space.get("title") or f"{emoji} Space {idx}".strip()
        cids = _space_container_ids(space)
        lines.append(f'        <DT><H3>{html.escape(name)}</H3>')
        lines.append("        <DL><p>")
        for label, key in (("Pinned", "pinned"), ("Tabs", "unpinned")):
            roots = [cid for cid in cids[key] if cid in children]
            if not roots:
                continue
            lines.append(f'            <DT><H3>{html.escape(label)}</H3>')
            lines.append("            <DL><p>")
            for cid in roots:
                for child in ordered_children(cid):
                    emit_node(child, "                ")
            lines.append("            </DL><p>")
        lines.append("        </DL><p>")

    # sweep up any tabs not reachable from a space (orphaned / archived folders)
    leftover = [it for it in items.values()
                if isinstance(it.get("data"), dict) and "tab" in it["data"]
                and it["id"] not in emitted]
    if leftover:
        lines.append('        <DT><H3>Ungrouped (Arc)</H3>')
        lines.append("        <DL><p>")
        for it in leftover:
            emit_tab(it, "            ")
            emitted.add(it["id"])
        lines.append("        </DL><p>")

    lines.append("    </DL><p>")
    lines.append("</DL><p>")
    return "\n".join(lines) + "\n", n_tabs  # type: ignore[return-value]


def cmd_bookmarks(args) -> Path | None:
    arc_dir = Path(args.arc_dir)
    out_dir = Path(args.out_dir)
    html_str, n = build_bookmarks_html(arc_dir)
    log(f"bookmarks: collected {n} tabs/bookmarks from Arc spaces")
    if args.dry_run:
        log("  [dry-run] not writing file")
        return None
    out_dir.mkdir(parents=True, exist_ok=True)
    out = Path(args.out) if args.out else out_dir / "arc_bookmarks.html"
    out.write_text(html_str)
    log(f"  wrote {out}")
    log("  -> import in Zen: Bookmarks ▸ Manage Bookmarks ▸ Import & Backup ▸ "
        "Import Bookmarks from HTML")
    return out


# ---------------------------------------------------------------------------
# PASSWORDS  (Arc 'Login Data' -> Firefox CSV)
# ---------------------------------------------------------------------------

def _arc_safe_storage_key() -> bytes:
    try:
        out = subprocess.run(
            ["security", "find-generic-password", "-w", "-s", "Arc Safe Storage"],
            capture_output=True, text=True,
        )
    except FileNotFoundError:
        die("`security` command not found (macOS only)")
    key = out.stdout.strip()
    if out.returncode != 0 or not key:
        die("could not read 'Arc Safe Storage' key from Keychain "
            "(you may get a Keychain prompt — click Allow and retry)")
    return key.encode("utf-8")


def _make_decryptor():
    """Return a function(blob)->str|None using pycryptodome or openssl."""
    safe_key = _arc_safe_storage_key()
    import hashlib
    derived = hashlib.pbkdf2_hmac("sha1", safe_key, b"saltysalt", 1003, 16)
    iv = b" " * 16

    try:
        from Crypto.Cipher import AES  # pycryptodome

        def dec(blob: bytes):
            if not blob or blob[:3] != b"v10":
                return None
            ct = blob[3:]
            if len(ct) % 16:
                return None
            pt = AES.new(derived, AES.MODE_CBC, iv).decrypt(ct)
            pad = pt[-1]
            if 1 <= pad <= 16:
                pt = pt[:-pad]
            try:
                return pt.decode("utf-8")
            except UnicodeDecodeError:
                return None

        return dec
    except ImportError:
        pass

    key_hex = derived.hex()
    iv_hex = iv.hex()

    def dec_openssl(blob: bytes):
        if not blob or blob[:3] != b"v10":
            return None
        r = subprocess.run(
            ["openssl", "enc", "-d", "-aes-128-cbc", "-K", key_hex, "-iv", iv_hex],
            input=blob[3:], capture_output=True,
        )
        if r.returncode != 0:
            return None
        try:
            return r.stdout.decode("utf-8")
        except UnicodeDecodeError:
            return None

    return dec_openssl


def cmd_passwords(args) -> Path | None:
    arc_dir = Path(args.arc_dir)
    login_db = arc_dir / "User Data/Default/Login Data"
    if not login_db.exists():
        die(f"missing {login_db}")

    dec = _make_decryptor()
    snap = copy_db_snapshot(login_db)
    con = sqlite3.connect(f"file:{snap}?mode=ro", uri=True)
    rows = con.execute(
        "SELECT origin_url, username_value, password_value, signon_realm, "
        "       date_created, date_last_used, date_password_modified, blacklisted_by_user "
        "FROM logins"
    ).fetchall()
    con.close()

    def chrome_to_iso(us: int) -> str:
        if not us:
            return ""
        try:
            return dt.datetime.fromtimestamp(
                (us - CHROME_EPOCH_OFFSET_US) / 1_000_000, dt.timezone.utc
            ).isoformat()
        except (ValueError, OSError):
            return ""

    out_rows = []
    skipped = 0
    for (url, user, pw_blob, realm, created, last_used, pw_mod, blacklisted) in rows:
        if blacklisted:  # "never save" entries have no password
            continue
        pw = dec(pw_blob)
        if pw is None:
            skipped += 1
            continue
        out_rows.append({
            "url": url or realm or "",
            "username": user or "",
            "password": pw,
            "httpRealm": realm if realm and realm.startswith("Basic") else "",
            "formActionOrigin": "",
            "guid": "",
            "timeCreated": chrome_to_iso(created),
            "timeLastUsed": chrome_to_iso(last_used),
            "timePasswordChanged": chrome_to_iso(pw_mod),
        })

    log(f"passwords: decrypted {len(out_rows)} logins"
        + (f" ({skipped} could not be decrypted/skipped)" if skipped else ""))
    if args.dry_run:
        log("  [dry-run] not writing file")
        return None

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out = Path(args.out) if args.out else out_dir / "arc_passwords.csv"
    fields = ["url", "username", "password", "httpRealm", "formActionOrigin",
              "guid", "timeCreated", "timeLastUsed", "timePasswordChanged"]
    with out.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(out_rows)
    os.chmod(out, 0o600)
    log(f"  wrote {out}  (mode 600 — contains plaintext passwords!)")
    log("  -> import in Zen: about:logins ▸ ⋯ menu ▸ Import from a CSV file")
    log("  -> then DELETE this file:  rm '%s'" % out)
    return out


# ---------------------------------------------------------------------------
# HISTORY  (Arc 'History' -> Zen places.sqlite)
# ---------------------------------------------------------------------------

def _hash_string(b: bytes) -> int:
    GR = 0x9E3779B9
    h = 0
    for x in b:
        h = ((h << 5) | (h >> 27)) & 0xFFFFFFFF
        h ^= x
        h = (h * GR) & 0xFFFFFFFF
    return h


def url_hash(url: str) -> int:
    """Reproduces mozilla::places HashURL (verified against this machine's Zen DB)."""
    spec = url.encode("utf-8")
    colon = url.find(":")
    prefix = url[:colon].encode("utf-8") if colon != -1 else b""
    return ((_hash_string(prefix) & 0x0000FFFF) << 32) | _hash_string(spec)


def _guid() -> str:
    return base64.urlsafe_b64encode(os.urandom(9)).decode("ascii")[:12]


def _origin_parts(url: str) -> tuple[str, str]:
    parts = urlsplit(url)
    scheme = parts.scheme or ""
    host = (parts.hostname or "").lower()
    prefix = f"{scheme}://" if scheme else ""
    return prefix, host


def _rev_host(host: str) -> str:
    return host[::-1] + "." if host else "."


# Chrome transition core types (low byte) -> Firefox visit_type
_TRANSITION_MAP = {0: 1, 1: 2, 2: 3, 7: 2}  # LINK->1, TYPED->2, AUTO_BOOKMARK->3


def cmd_history(args) -> None:
    arc_dir = Path(args.arc_dir)
    history_db = arc_dir / "User Data/Default/History"
    if not history_db.exists():
        die(f"missing {history_db}")

    zen_profile = detect_zen_profile(args.zen_profile)
    places = zen_profile / "places.sqlite"
    if not places.exists():
        die(f"missing {places}")
    log(f"history: Arc {history_db}")
    log(f"         Zen {places}")

    if not args.dry_run and zen_is_running():
        die("Zen is currently running. Quit Zen completely (Cmd-Q) and re-run, "
            "otherwise its database is locked and writes will be lost/corrupted.")

    cutoff_us = 0
    if args.history_days:
        cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=args.history_days)
        cutoff_us = int(cutoff.timestamp() * 1_000_000) + CHROME_EPOCH_OFFSET_US

    # --- read Arc history (from a snapshot, never the live file) ---
    snap = copy_db_snapshot(history_db)
    acon = sqlite3.connect(f"file:{snap}?mode=ro", uri=True)
    where = "WHERE last_visit_time > ?" if cutoff_us else ""
    params = (cutoff_us,) if cutoff_us else ()
    arc_urls = acon.execute(
        f"SELECT id, url, title, visit_count, typed_count, last_visit_time "
        f"FROM urls {where}", params
    ).fetchall()
    url_ids = {r[0] for r in arc_urls}
    # visits for those urls
    vwhere = "WHERE visit_time > ?" if cutoff_us else ""
    arc_visits_raw = acon.execute(
        f"SELECT url, visit_time, transition FROM visits {vwhere}", params
    ).fetchall()
    acon.close()

    # keep only well-formed, importable urls
    def ok_url(u: str) -> bool:
        if not u or len(u) > 65536:
            return False
        return u.split(":", 1)[0] in ("http", "https", "ftp", "file", "about")

    arc_urls = [r for r in arc_urls if ok_url(r[1])]
    keep_ids = {r[0] for r in arc_urls}
    visits_by_url: dict[int, list[tuple[int, int]]] = {}
    for (uid, vtime, trans) in arc_visits_raw:
        if uid in keep_ids and vtime:
            visits_by_url.setdefault(uid, []).append((vtime, trans))

    total_visits = sum(len(v) for v in visits_by_url.values())
    log(f"         {len(arc_urls)} urls, {total_visits} visits to import"
        + (f" (last {args.history_days} days)" if args.history_days else ""))

    if args.dry_run:
        log("  [dry-run] not writing to Zen")
        return

    if not confirm(f"Write {len(arc_urls)} urls / {total_visits} visits into Zen's "
                   f"history? A backup will be made first.", args.yes):
        log("  aborted.")
        return

    # --- backup ---
    backup = places.with_name(f"places.sqlite.arc2zen-backup-{ts()}")
    shutil.copy2(places, backup)
    log(f"  backup: {backup}")

    con = sqlite3.connect(places)
    con.execute("PRAGMA foreign_keys=OFF")
    cur = con.cursor()

    # idempotency marker via moz_meta (if present)
    has_meta = cur.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='moz_meta'"
    ).fetchone() is not None
    if has_meta and not args.force:
        prev = cur.execute(
            "SELECT value FROM moz_meta WHERE key='arc2zen/imported_at'"
        ).fetchone()
        if prev:
            con.close()
            die(f"history already imported on {prev[0]}. Re-running would duplicate "
                f"visits. Restore a backup first, or pass --force to import anyway.")

    # preload existing origins & places
    origins = {(p, h): oid for (oid, p, h) in
               cur.execute("SELECT id, prefix, host FROM moz_origins")}
    max_origin = cur.execute("SELECT COALESCE(MAX(id),0) FROM moz_origins").fetchone()[0]
    existing_place = {u: pid for (pid, u) in
                      cur.execute("SELECT id, url FROM moz_places")}
    max_place = cur.execute("SELECT COALESCE(MAX(id),0) FROM moz_places").fetchone()[0]
    max_visit = cur.execute(
        "SELECT COALESCE(MAX(id),0) FROM moz_historyvisits").fetchone()[0]

    new_origins: list[tuple] = []
    new_places: list[tuple] = []
    new_visits: list[tuple] = []
    place_updates: list[tuple] = []   # (visit_count, last_visit_date, id) for existing
    arcid_to_place: dict[int, int] = {}

    def origin_id(url: str) -> int:
        nonlocal max_origin
        prefix, host = _origin_parts(url)
        key = (prefix, host)
        oid = origins.get(key)
        if oid is None:
            max_origin += 1
            oid = max_origin
            origins[key] = oid
            # frecency -1 + recalc so Zen recomputes on next idle
            new_origins.append((oid, prefix, host, -1, 1))
        return oid

    for (aid, url, title, vcount, tcount, last_vt) in arc_urls:
        fx_last = (last_vt - CHROME_EPOCH_OFFSET_US) if last_vt else None
        vlist = visits_by_url.get(aid, [])
        n_new = len(vlist)
        pid = existing_place.get(url)
        if pid is not None:
            arcid_to_place[aid] = pid
            if n_new:
                place_updates.append((n_new, fx_last, pid))
        else:
            max_place += 1
            pid = max_place
            existing_place[url] = pid
            arcid_to_place[aid] = pid
            oid = origin_id(url)
            new_places.append((
                pid, url, title, _rev_host(_origin_parts(url)[1]),
                n_new, 0, 1 if tcount else 0, -1, fx_last, _guid(),
                0, url_hash(url), oid, 1, 1,
            ))

    for aid, vlist in visits_by_url.items():
        pid = arcid_to_place.get(aid)
        if pid is None:
            continue
        for (vtime, trans) in vlist:
            max_visit += 1
            vtype = _TRANSITION_MAP.get(trans & 0xFF, 1)
            new_visits.append((
                max_visit, None, pid, vtime - CHROME_EPOCH_OFFSET_US, vtype, 0, 0,
            ))

    log(f"  inserting {len(new_origins)} origins, {len(new_places)} places, "
        f"{len(new_visits)} visits; updating {len(place_updates)} existing places")

    cur.execute("BEGIN")
    cur.executemany(
        "INSERT INTO moz_origins (id, prefix, host, frecency, recalc_frecency) "
        "VALUES (?,?,?,?,?)", new_origins)
    cur.executemany(
        "INSERT INTO moz_places "
        "(id, url, title, rev_host, visit_count, hidden, typed, frecency, "
        " last_visit_date, guid, foreign_count, url_hash, origin_id, "
        " recalc_frecency, recalc_alt_frecency) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", new_places)
    cur.executemany(
        "INSERT INTO moz_historyvisits "
        "(id, from_visit, place_id, visit_date, visit_type, session, source) "
        "VALUES (?,?,?,?,?,?,?)", new_visits)
    # bump existing places' counts/last-visit and force frecency recompute
    cur.executemany(
        "UPDATE moz_places SET visit_count = visit_count + ?, "
        "last_visit_date = MAX(COALESCE(last_visit_date,0), COALESCE(?,0)), "
        "recalc_frecency = 1, recalc_alt_frecency = 1 WHERE id = ?", place_updates)
    if has_meta:
        cur.execute(
            "INSERT INTO moz_meta (key, value) VALUES ('arc2zen/imported_at', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (dt.datetime.now().isoformat(timespec="seconds"),))
    con.commit()
    con.close()
    log(f"  done. (Backup at {backup})")
    log("  Note: frecency/awesomebar ranking is recomputed by Zen on next idle.")


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Migrate Arc browser data to Zen browser (macOS).",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--arc-dir", default=str(ARC_DIR_DEFAULT), help="Arc support dir")
    p.add_argument("--zen-profile", default=None,
                   help="Zen profile dir name (default: auto-detect)")
    p.add_argument("--out-dir", default=str(Path.cwd() / "export"),
                   help="output dir for generated files")
    p.add_argument("--out", default=None, help="explicit output file (bookmarks/passwords)")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("-y", "--yes", action="store_true", help="assume yes to prompts")
    p.add_argument("--history-days", type=int, default=0,
                   help="only import history newer than N days (0 = all)")
    p.add_argument("--force", action="store_true",
                   help="re-import history even if already imported")
    p.add_argument("command", choices=["bookmarks", "passwords", "history", "all"])
    return p


def main() -> None:
    args = build_parser().parse_args()
    if not Path(args.arc_dir).exists():
        die(f"Arc directory not found: {args.arc_dir}")

    if args.command in ("bookmarks", "all"):
        log("== bookmarks ==")
        cmd_bookmarks(args)
        log("")
    if args.command in ("passwords", "all"):
        log("== passwords ==")
        cmd_passwords(args)
        log("")
    if args.command in ("history", "all"):
        log("== history ==")
        cmd_history(args)


if __name__ == "__main__":
    main()
