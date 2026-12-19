"""
/live and /paper for the Telegram chat. Plain code: Claude never sees these
messages or the confirmation code.

/live checks that the stop watcher is running and the account is readable,
shows the limits, then waits for a one-time code. /paper switches at once.
Only `execution_mode` in config.json changes. Every reader (the Webull order
server, lib/trail.py, the cycles) loads the file fresh.
"""

import json
import os
import secrets
import sqlite3
import subprocess
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(ROOT, "config.json")
DB_PATH = os.path.join(ROOT, "kb.sqlite")
WEBULL_DIR = os.path.expanduser("~/mcp/webull-mcp")
CODE_TTL_S = 5 * 60


def read_config():
    with open(CONFIG_PATH) as f:
        return json.load(f)


def write_mode(mode):
    """Replace config.json atomically, so no reader sees half a file."""
    cfg = read_config()
    cfg["execution_mode"] = mode
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(CONFIG_PATH), prefix=".config.json.")  # 0600
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(cfg, f, indent=2)
            f.write("\n")
        os.replace(tmp, CONFIG_PATH)
    except BaseException:
        os.unlink(tmp)
        raise


def watcher_problem():
    """None when the stop watcher is scheduled and its last run worked."""
    def ctl(*args):
        return subprocess.run(["systemctl", "--user", *args], capture_output=True,
                              text=True, timeout=15).stdout.strip()
    if ctl("is-active", "buffet-bot-watch.timer") != "active":
        return "the stop watcher is not running"
    result = ctl("show", "buffet-bot-watch.service", "-p", "Result", "--value")
    if result != "success":
        return f"the stop watcher's last run failed ({result or 'unknown'})"
    return None


def read_accounts(names):
    """{name: get_account payload}. Runs in the Webull venv, which has the SDK."""
    code = ("import json,sys; from webull_broker import Broker; "
            "print(json.dumps({n: Broker(n).account() for n in sys.argv[1:]}))")
    r = subprocess.run([os.path.join(WEBULL_DIR, "venv/bin/python3"), "-c", code, *names],
                       cwd=WEBULL_DIR, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError((r.stderr.strip().splitlines() or ["unknown error"])[-1][:200])
    return json.loads(r.stdout.strip().splitlines()[-1])


def watched_positions():
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=10)
    try:
        return [r[0] for r in conn.execute(
            "SELECT ticker FROM stops WHERE status IN ('pending_fill','active','exiting') ORDER BY id")]
    finally:
        conn.close()


class ModeSwitch:
    """handle(text, sent_ts) returns a reply, or None when the message isn't
    ours and should go to Claude. The code lives in memory only, so a restart
    cancels it."""

    def __init__(self):
        self.code = None
        self.expires = 0.0

    def handle(self, text, sent_ts):
        word = text.strip().lower()
        if word == "/paper":
            return self.paper()
        if word == "/live":
            return self.live(sent_ts)
        if self.code and word.isdigit() and len(word) == 6:
            return self.confirm(word)
        return None

    def paper(self):
        self.code = None
        was = read_config().get("execution_mode")
        write_mode("paper")
        reply = ("Already in paper mode." if was == "paper" else
                 "Paper mode is ON. New real orders are refused from now on. An order already "
                 "sent to Webull is not cancelled.")
        try:
            held = watched_positions()
        except sqlite3.Error as e:
            return reply + f"\n\nI couldn't check for live positions ({e}). Check them in the Webull app."
        if held:
            reply += ("\n\nWARNING: the bot is no longer managing stops on " + ", ".join(held) +
                      ". Positions under 1 share have no stop at all now. Handle them in the "
                      "Webull app, or send /live.")
        return reply

    def live(self, sent_ts):
        self.code = None
        if time.time() - sent_ts > CODE_TTL_S:
            return "That /live is more than 5 minutes old, so I ignored it. Send it again."
        cfg = read_config()
        if cfg.get("execution_mode") == "live_direct":
            return "Already live. Send /paper to stop real orders."
        problem = watcher_problem()
        if problem:
            return f"Not switching: {problem}. Still in {cfg.get('execution_mode')} mode."
        names = [n for n, a in cfg["accounts"].items() if a.get("trading_enabled", True)]
        if not names:
            return "Not switching: no account has trading enabled."
        try:
            accounts = read_accounts(names)
        except Exception as e:
            return f"Not switching: I can't read the Webull account ({e})."
        lines = ["Switch to LIVE trading? The bot will place real orders on its own, at 10:00 and "
                 "3:30 and when you text one.", ""]
        for n in names:
            a, r = accounts[n], {**cfg["risk"], **(cfg["accounts"][n].get("risk") or {})}
            lines += [f"Account: {n}, ${a['net_liquidation_value']:,.2f} total, "
                      f"${a.get('settled_cash') or 0:,.2f} settled cash",
                      f"Max per trade: {r['per_trade_pct']:g}% of the account",
                      f"Max in one ticker: {r['per_ticker_pct']:g}%",
                      f"Stops trading after losing {r['daily_loss_halt_pct']:g}% in a day"]
        self.code = f"{secrets.randbelow(10**6):06d}"
        self.expires = time.time() + CODE_TTL_S
        lines += ["", f"To confirm, reply {self.code} within 5 minutes."]
        return "\n".join(lines)

    def confirm(self, word):
        code, self.code = self.code, None  # one try, right or wrong
        if time.time() > self.expires:
            return "That code expired. Nothing changed. Send /live for a new one."
        if not secrets.compare_digest(word, code):
            return "Wrong code. Nothing changed. Send /live for a new one."
        problem = watcher_problem()
        if problem:
            return f"Not switching: {problem}. Nothing changed."
        write_mode("live_direct")
        return "LIVE trading is ON. The bot can place real orders. Send /paper to stop it."
