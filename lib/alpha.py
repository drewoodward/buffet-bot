#!/usr/bin/env python3
"""
Alpha Report intake and scoring.

Two entry paths, because Andre asked for both: a file dropped in the NAS inbox
(config.json `alpha_inbox`), and text pasted into the chat. Both land in the
same place through the same dedupe, which compares exact content.

The inbox is only ever read. Nothing here moves, renames or deletes a file in
it, so the share can be mounted read-only.

Other documents can be dropped there too. They are stored with kind 'other',
and calls can't be attached to them, so they never touch Kevin's record.

Parsing the report into structured alerts is the orchestrator's job -- that is
judgement over prose and it changes with Kevin's writing style. This module owns
storage, deduplication, archiving and outcome scoring, which are mechanical.
"""

import argparse
import hashlib
import html
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import zipfile
from datetime import datetime, timezone

from kb import migrate_alpha_kind

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DB_PATH = os.environ.get("TA_DB", os.path.join(ROOT, "kb.sqlite"))
CONFIG_PATH = os.environ.get("TA_CONFIG", os.path.join(ROOT, "config.json"))
ARCHIVE = os.path.join(ROOT, "archive", "alpha")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect():
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=TRUNCATE")
    migrate_alpha_kind(conn)
    return conn


class InboxError(Exception):
    pass


def list_inbox():
    """(path, names) for the NAS inbox, or InboxError.

    An unmounted share looks exactly like an empty folder. Reporting that as
    "no new report" would lose Kevin's reports with no error anywhere, so a
    path that isn't on a mounted filesystem is a failure here, not an empty
    list."""
    try:
        with open(CONFIG_PATH) as f:
            cfg = json.load(f)
    except (OSError, ValueError) as e:
        raise InboxError(f"cannot read {CONFIG_PATH}: {e}")
    path = cfg.get("alpha_inbox")
    if not path:
        raise InboxError("alpha_inbox is not set in config.json")
    path = os.path.realpath(path)
    try:
        names = sorted(os.listdir(path))  # also triggers an automount
    except OSError as e:
        raise InboxError(f"cannot read the inbox {path}: {e.strerror} -- is the NAS mounted?")
    if cfg.get("alpha_inbox_require_mount", True):
        mount = path
        while not os.path.ismount(mount):
            mount = os.path.dirname(mount)
        if mount == "/":
            raise InboxError(f"{path} exists but is a plain local folder -- the NAS is not mounted")
    return path, names


def is_junk(name):
    """Files that computers and NAS boxes leave behind, not documents."""
    return name.startswith((".", "~$", "@", "#")) or name.lower() in ("thumbs.db", "desktop.ini")


def extract_text(path, raw):
    """Plain text of a document, or ValueError saying what to do instead."""
    ext = os.path.splitext(path)[1].lower()
    by_hand = "open it with the Read tool and pass what it says as --text alongside --file"
    if ext == ".pdf":
        try:
            r = subprocess.run(["pdftotext", "-layout", path, "-"], capture_output=True, timeout=60)
        except FileNotFoundError:
            raise ValueError(f"pdftotext is missing (apt install poppler-utils); or {by_hand}")
        except subprocess.TimeoutExpired:
            raise ValueError(f"pdftotext timed out; {by_hand}")
        if r.returncode != 0:
            raise ValueError(f"pdftotext failed: {r.stderr.decode(errors='replace').strip()[:200]}")
        text = r.stdout.decode("utf-8", errors="replace")
    elif ext == ".docx":
        try:
            with zipfile.ZipFile(path) as z:
                if z.getinfo("word/document.xml").file_size > 50_000_000:
                    raise ValueError("document is implausibly large")
                xml = z.read("word/document.xml").decode("utf-8", errors="replace")
        except (zipfile.BadZipFile, KeyError):
            raise ValueError("not a readable .docx file")
        text = "\n".join(
            html.unescape("".join(re.findall(r"<w:t(?:\s[^>]*)?>([^<]*)</w:t>", p)))
            for p in xml.split("</w:p>"))
    elif b"\0" in raw:
        raise ValueError(f"no text reader for {ext or 'this file type'}; {by_hand}")
    else:
        text = raw.decode("utf-8", errors="replace")
    if not text.strip():
        raise ValueError(f"no text found in it (scanned image?); {by_hand}")
    return text


def cmd_scan(args):
    """List unprocessed files in the inbox. Does not parse them."""
    try:
        inbox, names = list_inbox()
    except InboxError as e:
        print(json.dumps({"ok": False, "error": str(e),
                          "note": "this is NOT 'no new report' -- the inbox could not be checked"}, indent=2))
        sys.exit(1)
    conn = connect()
    seen = {r["sha256"] for r in conn.execute("SELECT sha256 FROM alpha_reports WHERE sha256 IS NOT NULL")}
    out, skipped = [], []
    for name in names:
        if is_junk(name):
            continue
        path = os.path.join(inbox, name)
        if not os.path.isfile(path):
            skipped.append({"name": name, "why": "a folder -- only the top level is read"})
            continue
        try:
            with open(path, "rb") as f:
                digest = hashlib.sha256(f.read()).hexdigest()
        except OSError as e:
            skipped.append({"name": name, "why": f"unreadable: {e.strerror}"})
            continue
        out.append({"file": name, "path": path, "sha256": digest,
                    "already_ingested": digest in seen,
                    "bytes": os.path.getsize(path)})
    print(json.dumps({"ok": True, "inbox": inbox, "files": out, "skipped": skipped}, indent=2))


def cmd_ingest(args):
    """Store a document. --file, --text, or both: with both, the file is what
    gets hashed and archived and --text is its contents, for files that can't
    be read as text here. Idempotent on content hash."""
    if args.file:
        with open(args.file, "rb") as f:
            raw = f.read()
        try:
            text = args.text or extract_text(args.file, raw)
        except ValueError as e:
            print(json.dumps({"ok": False, "error": f"{os.path.basename(args.file)}: {e}"}))
            sys.exit(2)
        source_path = args.file
    elif args.text:
        text = args.text
        raw = text.encode()
        source_path = "(pasted in chat)"
    else:
        print(json.dumps({"ok": False, "error": "need --file or --text"}))
        sys.exit(2)

    digest = hashlib.sha256(raw).hexdigest()
    conn = connect()
    existing = conn.execute("SELECT id, report_date, received_at FROM alpha_reports WHERE sha256=?",
                            (digest,)).fetchone()
    if existing:
        print(json.dumps({"ok": True, "duplicate": True, "report_id": existing["id"],
                          "received_at": existing["received_at"],
                          "note": "identical report already ingested; calls not re-counted"}))
        return

    report_date = args.date or datetime.now(timezone.utc).date().isoformat()
    cur = conn.execute(
        "INSERT INTO alpha_reports(report_date,received_at,source_path,raw_text,market_commentary,sha256,kind)"
        " VALUES(?,?,?,?,?,?,?)",
        (report_date, now(), source_path, text, args.commentary, digest, args.kind))
    conn.commit()
    report_id = cur.lastrowid

    archived = None
    if args.file:
        os.makedirs(ARCHIVE, exist_ok=True)
        base = f"{report_date}_{report_id}_{os.path.basename(args.file)}"
        archived = os.path.join(ARCHIVE, base)
        shutil.copyfile(args.file, archived)

    print(json.dumps({"ok": True, "duplicate": False, "report_id": report_id, "kind": args.kind,
                      "report_date": report_date, "archived_to": archived,
                      "chars": len(text)}, indent=2))


def cmd_add_calls(args):
    """Attach parsed AlphaAlert objects to a report."""
    payload = json.loads(args.json)
    report_id = payload["report_id"]
    conn = connect()
    report = conn.execute("SELECT kind FROM alpha_reports WHERE id=?", (report_id,)).fetchone()
    if not report:
        print(json.dumps({"ok": False, "error": f"no report with id {report_id}"}))
        sys.exit(2)
    if report["kind"] != "alpha":
        print(json.dumps({"ok": False, "error": f"document {report_id} is not an Alpha Report; "
                                                "its contents don't count toward Kevin's record"}))
        sys.exit(2)
    ids = []
    for c in payload["calls"]:
        cur = conn.execute(
            "INSERT INTO alpha_calls(report_id,ticker,direction,instrument,entry_hint,stop_hint,target_hint,"
            "horizon,raw_excerpt,our_verdict,our_reasoning,price_at_call,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (report_id, c["ticker"], c.get("direction"), c.get("instrument"), c.get("entry_hint"),
             c.get("stop_hint"), c.get("target_hint"), c.get("horizon"), c.get("raw_excerpt"),
             c.get("our_verdict"), c.get("our_reasoning"), c.get("price_at_call"), now()))
        ids.append(cur.lastrowid)
    conn.commit()
    print(json.dumps({"ok": True, "report_id": report_id, "call_ids": ids, "count": len(ids)}))


def cmd_score(args):
    """Record the outcome of one call at horizon."""
    p = json.loads(args.json)
    conn = connect()
    row = conn.execute("SELECT price_at_call, direction FROM alpha_calls WHERE id=?", (p["call_id"],)).fetchone()
    if not row:
        print(json.dumps({"ok": False, "error": "no such call"}))
        sys.exit(2)
    # Backfill only: calls ingested without a price_at_call can't be scored.
    # A stored price_at_call is never overwritten.
    if row["price_at_call"] is None and p.get("price_at_call") is not None:
        conn.execute("UPDATE alpha_calls SET price_at_call=? WHERE id=?",
                     (float(p["price_at_call"]), p["call_id"]))
        row = conn.execute("SELECT price_at_call, direction FROM alpha_calls WHERE id=?", (p["call_id"],)).fetchone()
    start, end = row["price_at_call"], float(p["price_at_horizon"])
    direction = row["direction"]
    pct = None
    outcome = p.get("outcome")
    if start:
        move = (end - start) / start * 100

        # The sign depends on what the call actually asked you to DO, which is
        # not the same as which way the price went. A "long" is rewarded by a
        # rise. A "short" is rewarded by a fall. So is a "close" or "avoid":
        # telling you to stay out of something that then rallied is a miss, not
        # a win, and scoring it as a win would flatter the track record exactly
        # where it matters most.
        if direction in ("short", "close", "avoid"):
            pct = round(-move, 2)
        elif direction == "long":
            pct = round(move, 2)
        else:
            # "hold" and anything unrecognised have no directional claim to score.
            pct = round(move, 2)
            if outcome is None:
                outcome = "unresolved"

        if outcome is None:
            outcome = "win" if pct > 1 else ("loss" if pct < -1 else "flat")
    conn.execute("UPDATE alpha_calls SET price_at_horizon=?, outcome=?, outcome_pct=?, scored_at=? WHERE id=?",
                 (end, outcome, pct, now(), p["call_id"]))
    conn.commit()
    print(json.dumps({"ok": True, "call_id": p["call_id"], "outcome": outcome, "outcome_pct": pct}))


def cmd_record(args):
    """Kevin's scored track record. The reason any of this is worth storing."""
    conn = connect()
    rows = list(conn.execute("""
        SELECT outcome, COUNT(*) n, ROUND(AVG(outcome_pct),2) avg_pct
        FROM alpha_calls WHERE outcome IS NOT NULL GROUP BY outcome
    """))
    total = sum(r["n"] for r in rows)
    wins = sum(r["n"] for r in rows if r["outcome"] == "win")
    unscored = conn.execute("SELECT COUNT(*) c FROM alpha_calls WHERE outcome IS NULL").fetchone()["c"]
    by_ticker = [dict(r) for r in conn.execute("""
        SELECT ticker, COUNT(*) n, ROUND(AVG(outcome_pct),2) avg_pct
        FROM alpha_calls WHERE outcome IS NOT NULL GROUP BY ticker ORDER BY n DESC LIMIT 10
    """)]
    agreement = [dict(r) for r in conn.execute("""
        SELECT our_verdict, outcome, COUNT(*) n FROM alpha_calls
        WHERE outcome IS NOT NULL AND our_verdict IS NOT NULL
        GROUP BY our_verdict, outcome
    """)]
    print(json.dumps({
        "ok": True,
        "scored_calls": total,
        "hit_rate_pct": round(wins / total * 100, 1) if total else None,
        "by_outcome": [dict(r) for r in rows],
        "by_ticker": by_ticker,
        "our_verdict_vs_outcome": agreement,
        "unscored": unscored,
        "note": "hit_rate needs a few dozen calls before it means anything",
    }, indent=2))


def main():
    ap = argparse.ArgumentParser(description="Alpha Report intake and scoring")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("scan").set_defaults(func=cmd_scan)

    i = sub.add_parser("ingest")
    i.add_argument("--file")
    i.add_argument("--text")
    i.add_argument("--date")
    i.add_argument("--commentary")
    i.add_argument("--kind", choices=["alpha", "other"], default="alpha",
                   help="'other' for anything that isn't Kevin's Alpha Report")
    i.set_defaults(func=cmd_ingest)

    for name, fn in [("add-calls", cmd_add_calls), ("score", cmd_score)]:
        p = sub.add_parser(name)
        p.add_argument("--json", required=True)
        p.set_defaults(func=fn)

    sub.add_parser("record").set_defaults(func=cmd_record)
    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
