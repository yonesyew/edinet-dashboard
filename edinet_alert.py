#!/usr/bin/env python3
"""Telegram alerts for new EDINET large-shareholding filings that matter.

Alerts on (a) any filing by a fund in edinet_pull.ACTIVISTS and (b) Reductions by a parent / affiliate
(rows that edinet_pull tags parentCut). One message per filing, deduped by docID.

Usage:
  python3 edinet_alert.py                 # normal poll (does nothing outside weekdays 2-6 PM Singapore time)
  python3 edinet_alert.py --now           # poll even outside the window
  python3 edinet_alert.py --dry-run       # print what would be sent, send nothing, mark nothing
  python3 edinet_alert.py --test S100ZMBN # send the alert for one filing (ignores dedupe)
  python3 edinet_alert.py --find-chat     # after messaging the bot, save the chat id(s) to telegram_chat.txt

Files (next to this script): telegram_token.txt (bot token), telegram_chat.txt (one chat id per line),
data/alerts_sent.json (docIDs already handled), alert.log.
Stdlib only. Uses at most 2 workers for EDINET downloads.
"""
import argparse, datetime, fcntl, html, json, os, sys, time, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

import edinet_pull as E
import alert_email as M

HERE = E.HERE
SENT = os.path.join(E.DATA, "alerts_sent.json")
TOKEN_F = os.path.join(HERE, "telegram_token.txt")
CHAT_F = os.path.join(HERE, "telegram_chat.txt")
SGT = datetime.timezone(datetime.timedelta(hours=8))
DASHBOARD = "https://yonesyew.github.io/edinet-dashboard/"
WINDOW = (14, 0), (18, 5)  # SGT, weekdays


def log(*a):
    print(datetime.datetime.now(SGT).strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


# ---------- telegram ----------
def tg(method, **params):
    tok = open(TOKEN_F).read().strip()
    data = urllib.parse.urlencode(params).encode()
    with urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/{method}", data=data, timeout=30) as r:
        return json.loads(r.read())


def chats():
    if not os.path.exists(CHAT_F):
        sys.exit("telegram_chat.txt missing: message your bot, then run  python3 edinet_alert.py --find-chat")
    return [l.strip() for l in open(CHAT_F) if l.strip() and not l.startswith("#")]


def send(text):
    for c in chats():
        for i in range(3):
            try:
                tg("sendMessage", chat_id=c, text=text, parse_mode="HTML", disable_web_page_preview="true")
                break
            except Exception as e:
                if i == 2:
                    raise
                time.sleep(3 * (i + 1))
        time.sleep(1)  # stay well under Telegram's per-chat rate limit


def deliver(x, pairs, k):
    """Send one alert on every channel that is set up (Telegram and/or email)."""
    done = []
    if os.path.exists(TOKEN_F) and os.path.exists(CHAT_F):
        send(fmt(x, pairs))
        done.append("telegram")
    if M.enabled():
        M.send_email(*M.build(x, pairs, k))
        done.append("email")
    if not done:
        log("no channel set up (telegram_token.txt / email_settings.json)")
    return done


def find_chat():
    res = tg("getUpdates").get("result", [])
    found = {}
    for u in res:
        m = u.get("message") or u.get("channel_post") or u.get("my_chat_member") or {}
        ch = m.get("chat") or {}
        if ch.get("id"):
            found[str(ch["id"])] = ch.get("title") or " ".join(x for x in (ch.get("first_name"), ch.get("last_name")) if x) or ch.get("username") or ""
    if not found:
        sys.exit("No messages found. Send any message to the bot (or in the group it is in), then run this again.")
    have = set(chats()) if os.path.exists(CHAT_F) else set()
    with open(CHAT_F, "a") as f:
        for cid, name in found.items():
            if cid not in have:
                f.write(cid + "\n")
                print(f"added chat {cid} ({name})")
            else:
                print(f"already have chat {cid} ({name})")


# ---------- formatting ----------
def pct(x):
    return f"{x * 100:.2f}%"


def jdate(s):
    try:
        return datetime.date.fromisoformat(s[:10]).strftime("%-d %b %Y")
    except Exception:
        return s or "?"


def fmt(x, rows_by_pair):
    esc = html.escape
    hist = [r for r in rows_by_pair.get((x["filerCode"], x["issCode"]), []) if (r["t"] or "", r["id"]) <= (x["t"] or "", x["id"])]
    prev = hist[-2] if len(hist) >= 2 else None
    act = x.get("act")
    who = act or x.get("filerEn") or x["filer"]
    company = x.get("issuerEn") or x["issuer"]
    ticker = (x.get("code") or "")[:4]
    ev = x["event"]
    buy = ev in ("Increase", "New 5%+")
    sell = ev in ("Reduction", "Dropped below 5%")
    icon = "🟢" if buy else "🔴" if sell else "⚪️"
    verb = {"New 5%+": "NEW 5%+ STAKE", "Increase": "BOUGHT", "Reduction": "SOLD", "Dropped below 5%": "SOLD (below 5%)",
            "Correction": "AMENDMENT", "Other change": "OTHER CHANGE"}.get(ev, ev.upper())
    if act:
        head = f"{icon} <b>{esc(act)}</b> · {esc(x['actTier'])} activist · {verb}"
    else:
        head = f"{icon} <b>Parent / affiliate sell-down</b> · {verb}"
    lines = [head, f"<b>{esc(company)}</b>" + (f" ({esc(ticker)})" if ticker else "")]
    if not act or act.split()[0].lower() not in (x.get("filerEn") or x["filer"]).lower():
        lines.append(f"Filer: {esc(x.get('filerEn') or x['filer'])}")
    held, pheld = x.get("held"), (prev or {}).get("held")
    r = x.get("ratio")
    s = ""
    if held is not None and pheld is not None and held != pheld:
        s = f"{'Added' if held > pheld else 'Cut'} {abs(held - pheld):,.0f} shares, now "
    elif held is not None:
        s = f"Holds {held:,.0f} shares, "
    if r is not None:
        s += pct(r)
        if x.get("prior") is not None:
            d = (r - x["prior"]) * 100
            s += f" ({d:+.2f}pt from {pct(x['prior'])})"
    if s:
        lines.append(s)
    lines.append(f"Position date: {jdate(x.get('ev'))} · Filed: {jdate(x['t'])} {(x['t'] or '')[11:16]} JST")
    hp = [pct(h["ratio"]) for h in hist if h.get("ratio") is not None][-6:]
    if len(hp) >= 2:
        lines.append("Stake history: " + " → ".join(hp))
    p = x.get("purposeEn") or x.get("purposeTags")
    if p:
        lines.append("Purpose: " + esc(p[:220]))
    lines.append(f'<a href="https://disclosure2.edinet-fsa.go.jp/WZEK0040.aspx?{x["id"]}">EDINET filing</a> · <a href="{DASHBOARD}">Dashboard</a>')
    return "\n".join(lines)


def wanted(x):
    return bool(x.get("act")) or bool(x.get("parentCut"))


# ---------- poll ----------
def load_sent():
    try:
        return json.load(open(SENT))
    except Exception:
        return None


def save_sent(d):
    tmp = SENT + ".tmp"
    json.dump(d, open(tmp, "w"), indent=0)
    os.replace(tmp, SENT)


def in_window(now):
    return now.weekday() < 5 and WINDOW[0] <= (now.hour, now.minute) <= WINDOW[1]


def poll(dry=False):
    k = E.key()
    today = datetime.datetime.now(E.JST).date()
    days = [today - datetime.timedelta(days=1), today]
    metas = []
    for d in days:
        try:
            metas += E.get_list(d.isoformat(), k, force=True)
        except Exception as e:
            log("list failed", d, repr(e)[:200])
    sent = load_sent()
    first = sent is None
    sent = sent or {}
    new = [m for m in metas if m["docID"] not in sent]
    if first:
        # first ever run: remember what is already out, so we only alert on filings from now on
        if not dry:
            save_sent({m["docID"]: "seeded" for m in metas})
        log(f"first run: marked {len(metas)} existing filings as seen")
        return
    if not new:
        log("no new filings")
        return
    if not dry and not (M.enabled() or (os.path.exists(TOKEN_F) and os.path.exists(CHAT_F))):
        log(f"{len(new)} new filings, but no alert channel is set up yet; leaving them for the next run")
        return
    todo = [m for m in new if m.get("csvFlag") == "1" and not E.cached_ok(m["docID"])]
    with ThreadPoolExecutor(max_workers=2) as ex:
        list(ex.map(lambda m: E.fetch_doc(m, k), todo))
    rows = E.build_rows()
    by_id = {x["id"]: x for x in rows}
    pairs = {}
    for x in sorted(rows, key=lambda r: (r["t"] or "", r["id"])):
        pairs.setdefault((x["filerCode"], x["issCode"]), []).append(x)
    n_alert = 0
    for m in sorted(new, key=lambda m: m.get("submitDateTime") or ""):
        did = m["docID"]
        x = by_id.get(did)
        if x is None:
            # not parseable yet (no CSV, or download failed): retry on the next poll, give up after a day
            if m.get("csvFlag") != "1" or (m.get("submitDateTime") or "")[:10] < (today - datetime.timedelta(days=1)).isoformat():
                if not dry:
                    sent[did] = "skipped"
            continue
        if wanted(x):
            if dry:
                print(fmt(x, pairs), "\n")
            else:
                deliver(x, pairs, k)
                n_alert += 1
        if not dry:
            sent[did] = datetime.datetime.now(SGT).isoformat(timespec="seconds")
            save_sent(sent)
    log(f"{len(new)} new filings, {n_alert} alerts sent")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--now", action="store_true", help="ignore the weekday 2-6 PM SGT window")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--test", metavar="DOCID")
    ap.add_argument("--find-chat", action="store_true")
    ap.add_argument("--channel", choices=["all", "telegram", "email"], default="all", help="with --test: which channel")
    ap.add_argument("--preview", metavar="DOCID", help="write the email card for one filing to alert_preview.html")
    a = ap.parse_args()
    if a.find_chat:
        return find_chat()
    if a.test or a.preview:
        a.test = a.test or a.preview
        rows = E.build_rows()
        pairs = {}
        for x in sorted(rows, key=lambda r: (r["t"] or "", r["id"])):
            pairs.setdefault((x["filerCode"], x["issCode"]), []).append(x)
        x = next((r for r in rows if r["id"] == a.test), None)
        if not x:
            sys.exit(f"{a.test} not in local data (run edinet_pull.py first)")
        if a.preview:
            subj, body, text = M.build(x, pairs, E.key())
            open(os.path.join(HERE, "alert_preview.html"), "w", encoding="utf-8").write(body)
            print(subj); print(text)
            return
        msg = fmt(x, pairs)
        print(msg)
        if not a.dry_run:
            if a.channel in ("all", "telegram"):
                send(msg)
                print("sent telegram")
            if a.channel in ("all", "email"):
                M.send_email(*M.build(x, pairs, E.key()))
                print("sent email")
        return
    if not (a.now or a.dry_run or in_window(datetime.datetime.now(SGT))):
        return
    lock = open(os.path.join(E.DATA, ".alert.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("previous poll still running, skipping")
        return
    poll(dry=a.dry_run)


if __name__ == "__main__":
    main()
