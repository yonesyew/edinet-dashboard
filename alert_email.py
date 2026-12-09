"""HTML email card for EDINET alerts (used by edinet_alert.py).

Settings (next to this script):
  email_settings.json      {"from": "you.alerts@gmail.com", "to": ["boss@example.com"], "smtp": "smtp.gmail.com", "port": 587}
                           For Brevo: add "smtp": "smtp-relay.brevo.com" and "user": "<Brevo SMTP login>"
  gmail_app_password.txt   the 16-character Gmail app password for the "from" account (never commit or share)
"""
import datetime, html, json, os, re, smtplib, ssl
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

import edinet_pull as E

HERE = E.HERE
SETTINGS_F = os.path.join(HERE, "email_settings.json")
PASS_F = os.path.join(HERE, "gmail_app_password.txt")
EXTRA = os.path.join(E.DATA, "alert_extra")
DASHBOARD = "https://yonesyew.github.io/edinet-dashboard/"
EXTRA_V = 2


def enabled():
    return os.path.exists(SETTINGS_F) and os.path.exists(PASS_F)


# ---------- extra fields not kept by edinet_pull: funding, full purpose, 60-day trades ----------
TRADE_RX = re.compile(r"((?:令和)?\d{1,4})年(\d{1,2})月(\d{1,2})日[^\d]{0,12}?(\d{1,3}(?:,\d{3})*)(\d+\.\d{2})(市場内|市場外)(取得|処分)(?:([\d,]+(?:\.\d+)?)円)?")


def extra(did, k):
    os.makedirs(EXTRA, exist_ok=True)
    p = os.path.join(EXTRA, did + ".json")
    if os.path.exists(p):
        d = json.load(open(p, encoding="utf-8"))
        if d.get("v") == EXTRA_V:
            return d
    out = {"v": EXTRA_V, "funding": None, "purpose": "", "proposal": "", "trades": []}
    try:
        rows = E.parse_csv_zip(E.download_zip(f"{E.BASE}/documents/{did}?type=5&Subscription-Key={k}"))
    except Exception as e:
        out["err"] = repr(e)[:200]
        return out  # not cached: retried next time
    fund, purp, prop = 0.0, [], []
    seen_fund = False
    for el, ctx, v in rows:
        if el == "TotalAmountOfFundingForAcquisition" and "Member" in ctx:
            x = E.fnum(v)
            if x is not None:
                fund += x
                seen_fund = True
        elif el == "PurposeOfHolding" and E.val(v):
            purp.append(E.nk(v))
        elif el == "ActOfMakingImportantProposalEtc" and E.val(v):
            prop.append(E.nk(v))
        elif el.startswith("DetailsOfAcquisitionsAndDisposals") and E.val(v):
            for m in TRADE_RX.finditer(E.nk(v)):
                y, mo, dd, q, _r, where, kind, px = m.groups()
                y = str(2018 + int(y[2:])) if y.startswith("令和") else y  # Reiwa era: R1 = 2019
                out["trades"].append({"d": f"{y}-{int(mo):02d}-{int(dd):02d}", "q": int(q.replace(",", "")),
                                      "mkt": where == "市場内", "buy": kind == "取得",
                                      "px": float(px.replace(",", "")) if px else None})
    out["funding"] = fund if seen_fund else None
    out["purpose"] = " / ".join(dict.fromkeys(purp))
    out["proposal"] = " / ".join(dict.fromkeys(prop))
    json.dump(out, open(p, "w", encoding="utf-8"), ensure_ascii=False)
    return out


# ---------- purpose -> plain English ----------
PROPOSAL_TOPICS = [
    (r"代表取締役|代表執行役", "appointing or removing the CEO / representative director"),
    (r"役員への選任|取締役.{0,6}(選任|指名)", "nominating directors"),
    (r"役員の構成|役員の数", "board changes"),
    (r"上場の廃止|上場廃止|非公開化", "the company's listing (delisting / take-private)"),
    (r"資本政策", "capital policy"),
    (r"配当|増配", "dividend policy"),
    (r"株主還元|自己株式.{0,3}(取得|買)|自社株買", "shareholder returns / buybacks"),
    (r"資本金の減少", "capital reduction"),
    (r"重要な財産の処分|資産.{0,8}(売却|処分|譲渡|有効活用)", "asset sales / use of assets"),
    (r"事業の全部又は一部の譲渡|事業.{0,8}(譲渡|売却|休止|廃止)", "selling or closing businesses"),
    (r"合併|株式交換|株式移転|会社の分割|組織再編|業界再編|譲受け|M&A", "M&A / restructuring"),
    (r"議決権が過半数|支配権", "a sale of control to another party"),
    (r"政策保有|持合", "cross-shareholdings"),
]
PROPOSAL_TOPICS = [(re.compile(a), b) for a, b in PROPOSAL_TOPICS]


def proposing(text):
    if "提案" not in text or not (E.strong_proposal(text) or re.search(r"提案を行(っている|う予定)|提案する", text)):
        return ""
    topics = []
    for rx, en in PROPOSAL_TOPICS:
        if rx.search(text) and en not in topics:
            topics.append(en)
    if not topics:
        return "Says it may make proposals to the company."
    more = len(topics) > 6
    topics = topics[:6] + (["more"] if more else [])
    s = ", ".join(topics[:-1]) + (" and " if len(topics) > 1 else "") + topics[-1]
    return s[0].upper() + s[1:] + "."


def may_trade(text, comp="the company"):
    if re.search(r"5%超取得行為|5%超.{0,8}増加|100分の5を超える割合(を)?増加", text):
        cheap = " if the price stays at a level it judges cheap" if "割安" in text else ""
        return f"More than 5 more points of {comp}" + cheap + "."
    if re.search(r"追加取得|買い増|保有割合を増加|取得する可能性", text):
        return "May buy more."
    if re.search(r"売却の可能性|処分する可能性|売却する可能性|売却を予定|処分を予定", text):
        return "May sell."
    return ""


# ---------- card ----------
def d_short(s):
    try:
        return datetime.date.fromisoformat(s[:10]).strftime("%-d %b %y")
    except Exception:
        return s or ""


def d_long(s):
    try:
        return datetime.date.fromisoformat(s[:10]).strftime("%-d %b")
    except Exception:
        return s or ""


def mshares(n):
    if n is None:
        return ""
    a = abs(n)
    s = f"{a / 1e6:.2f}M" if a >= 1e6 else f"{a / 1e3:.0f}K" if a >= 1e3 else f"{a:,.0f}"
    return ("+" if n > 0 else "−" if n < 0 else "") + s if n else "0"


def yen(x):
    return f"¥{x:,.0f}" if x is not None else ""


def history(x, pairs, k):
    hist = [r for r in pairs.get((x["filerCode"], x["issCode"]), [])
            if (r["t"] or "", r["id"]) <= (x["t"] or "", x["id"]) and (r["event"] != "Correction" or r["id"] == x["id"])]
    hist = hist[-8:]
    out, prev = [], None
    for r in hist:
        ex = extra(r["id"], k)
        f, h = ex.get("funding"), r.get("held")
        if not x.get("act"):
            f = None  # parents / strategic holders report decades-old book cost: not meaningful
        row = {"id": r["id"], "pos": r.get("ev") or (r["t"] or "")[:10], "ratio": r.get("ratio"), "held": h, "chg": None,
               "paid": None, "avg": (f / h) if f and h else None, "first": prev is None}
        if prev is not None and h is not None and prev["held"] is not None:
            row["chg"] = h - prev["held"]
            pf = prev.get("fund")
            sold_too = any(not t["buy"] for t in ex.get("trades") or [])  # disposals muddy the funding change
            if row["chg"] > 0 and f and pf and f > pf and not sold_too:
                paid = (f - pf) / row["chg"]
                if prev["avg"] and 0.25 < paid / prev["avg"] < 4:
                    row["paid"] = paid
        row["fund"] = f
        out.append(row)
        prev = row
    return out


def build(x, pairs, k):
    esc = html.escape
    ex = extra(x["id"], k)
    hist = history(x, pairs, k)
    cur = hist[-1] if hist else {}
    who = x.get("act") or x.get("filerEn") or x["filer"]
    comp_full = x.get("issuerEn") or x["issuer"]
    comp = re.sub(r"\s*(CORPORATION|CORP\.?|CO\.,?\s*LTD\.?|INC\.?|HOLDINGS|LIMITED|LTD\.?)\s*$", "", comp_full, flags=re.I).strip() or comp_full
    comp = comp.title() if comp.isupper() and len(comp) > 4 else comp
    ticker = (x.get("code") or "")[:4]
    ev, r, pr = x["event"], x.get("ratio"), x.get("prior")
    chg = cur.get("chg")
    r_s = f"{r * 100:.2f}%" if r is not None else "?"
    if ev == "New 5%+":
        head = f"{who} disclosed a new {r_s} stake in {comp}."
        subj_v = "took a new stake in"
    elif chg and chg > 0:
        head = f"{who} added {chg:,.0f} {comp} shares, now holding {r_s}."
        subj_v = "added to"
    elif chg and chg < 0:
        head = f"{who} sold {-chg:,.0f} {comp} shares, now holding {r_s}."
        subj_v = "cut"
    elif ev in ("Increase",):
        head, subj_v = f"{who} raised its {comp} stake to {r_s}.", "added to"
    elif ev in ("Reduction", "Dropped below 5%"):
        head, subj_v = f"{who} cut its {comp} stake to {r_s}.", "cut"
    else:
        head, subj_v = f"{who} filed a change report on {comp}, holding {r_s}.", "filed on"
    subject = f"{who} {subj_v} {comp} · {r_s}"
    if not x.get("act"):
        subject = "Parent sell-down: " + subject

    # history table
    tr = []
    for i, h in enumerate(hist):
        last = i == len(hist) - 1
        b = "font-weight:600;" if last else ""
        chg_s = "first" if h["first"] else mshares(h["chg"])
        paid = ""
        if h["paid"]:
            paid = f'{yen(h["paid"])}<div style="font-size:11px;color:#6b7280">on {h["chg"]:,.0f} shares</div>'
        tr.append(
            f'<tr style="border-bottom:1px solid #e5e2da;{b}">'
            f'<td style="padding:8px 0">{esc(d_short(h["pos"]))}</td>'
            f'<td align="right" style="padding:8px 0">{h["ratio"] * 100:.2f}%</td>'
            f'<td align="right" style="padding:8px 0">{chg_s}</td>'
            f'<td align="right" style="padding:8px 0">{paid}</td>'
            f'<td align="right" style="padding:8px 0">{yen(h["avg"])}</td></tr>' if h["ratio"] is not None else "")
    th = 'style="padding:6px 0;font-weight:400;color:#6b7280;font-size:12px;border-bottom:1px solid #1f2937"'
    table = (f'<div style="font-size:11px;letter-spacing:.06em;color:#4b5563;margin:18px 0 6px">DISCLOSED POSITION HISTORY</div>'
             f'<table width="100%" cellspacing="0" cellpadding="0" style="border-collapse:collapse;font-size:13px">'
             f'<tr><th align="left" {th}>Position</th><th align="right" {th}>Stake</th><th align="right" {th}>Change</th>'
             f'<th align="right" {th}>Paid</th><th align="right" {th}>Avg cost</th></tr>{"".join(tr)}</table>') if hist else ""

    # facts
    facts = []
    trades = ex.get("trades") or []
    if chg:
        priced = [t for t in trades if t["px"] and t["buy"] == (chg > 0)]
        verb = "Added" if chg > 0 else "Sold"
        since = d_long(hist[-2]["pos"]) if len(hist) >= 2 else ""
        s = f"{abs(chg):,.0f} shares" + (f" since {since}" if since else "") + "."
        if cur.get("paid"):
            s += f" Implied price about {yen(cur['paid'])} a share, from the change in reported funds."
        elif priced:
            lo, hi = min(t["px"] for t in priced), max(t["px"] for t in priced)
            s += f" Off-market trades at {yen(lo)}" + (f"–{yen(hi)}" if hi != lo else "") + "; on-market prices aren't disclosed."
        else:
            s += " The purchase prices aren't disclosed." if chg > 0 else " The sale prices aren't disclosed."
        facts.append((verb, s))
    held = x.get("held")
    hs = f"{r_s} of {comp}"
    if pr is not None:
        hs += f" ({'up' if r is not None and r > pr else 'down'} from {pr * 100:.2f}%)"
    if held:
        hs += f", {held / 1e6:.2f}M shares"
    hs += "."
    prev_r = next((r for r in reversed(pairs.get((x["filerCode"], x["issCode"]), [])) if (r["t"] or "", r["id"]) < (x["t"] or "", x["id"])), None)
    o1, o0 = x.get("out"), (prev_r or {}).get("out")
    if o1 and o0 and abs(o1 - o0) / o0 > 0.05:
        hs += (f" {comp}'s share count {'fell' if o1 < o0 else 'rose'} from {o0 / 1e6:,.1f}M to {o1 / 1e6:,.1f}M since the last report, "
               f"which {'lifted' if o1 < o0 else 'diluted'} the stake.")
    if cur.get("avg"):
        hs += f" Average cost about {yen(cur['avg'])}, from reported funds."
    facts.append(("Holds", hs))
    full_p = ex.get("purpose") or x.get("purpose") or ""
    pp = proposing(full_p + " " + (ex.get("proposal") or ""))
    if pp:
        facts.append(("Proposing", pp))
    mt = may_trade(full_p, comp)
    if mt:
        facts.append(("May buy" if mt.startswith(("More", "May buy")) else "May sell", mt))
    if not pp:
        facts.append(("Purpose", x.get("purposeEn") or x.get("purposeTags") or "Not stated"))
    if x.get("filerEn") and x.get("act") and x["act"].split()[0].lower() not in x["filerEn"].lower():
        facts.append(("Filer", x["filerEn"]))
    if x.get("act"):
        facts.append(("Fund", f'{x["act"]} · {x["actTier"]} activist'))
    frows = "".join(f'<tr><td valign="top" style="padding:6px 12px 6px 0;color:#4b5563;white-space:nowrap">{esc(a)}</td>'
                    f'<td style="padding:6px 0">{esc(b)}</td></tr>' for a, b in facts)

    filing = f"https://disclosure2.edinet-fsa.go.jp/WZEK0040.aspx?{x['id']}"
    filed = f"filed {d_long(x['t'])}, {(x['t'] or '')[11:16]} JST"
    top = f"EDINET 5% Alerts · {esc(who)} → {esc(comp)}" + (f" ({esc(ticker)})" if ticker else "")
    body = f"""<!DOCTYPE html><html><body style="margin:0;padding:24px 12px;background:#ebe8e1">
<table width="100%" cellspacing="0" cellpadding="0"><tr><td align="center">
<table width="560" cellspacing="0" cellpadding="0" style="max-width:560px;width:100%;background:#fdfcf8;border:1px solid #dedad0;border-radius:10px">
<tr><td style="padding:20px 22px;font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;color:#1f2937;font-size:14px;line-height:1.45">
<table width="100%" cellspacing="0" cellpadding="0" style="font-size:12px;color:#374151;border-bottom:1px solid #1f2937"><tr>
<td style="padding-bottom:10px">{top}</td>
<td align="right" style="padding-bottom:10px">Position {esc(d_long(x.get('ev') or ''))}<br>{esc(filed)}</td></tr></table>
<div style="font-family:Georgia,'Times New Roman',serif;font-size:22px;line-height:1.3;margin:16px 0 4px">{esc(head)}</div>
{table}
<table cellspacing="0" cellpadding="0" style="margin-top:12px;font-size:14px">{frows}</table>
<table cellspacing="0" cellpadding="0" style="margin-top:16px"><tr>
<td style="background:#243342;border-radius:4px"><a href="{DASHBOARD}" style="display:inline-block;padding:9px 14px;color:#fff;text-decoration:none;font-size:13px">Open the dashboard</a></td>
<td style="padding-left:12px;font-size:13px"><a href="{filing}" style="color:#0f766e">Filing {esc(x['id'])}</a></td></tr></table>
<div style="margin-top:18px;padding-top:10px;border-top:1px solid #e5e2da;font-size:11px;color:#6b7280;line-height:1.5">
Implied prices and average cost are worked out from the acquisition funds and share counts reported in each filing, so they are estimates. Drawn from public EDINET filings, for information only.
</div></td></tr></table></td></tr></table></body></html>"""
    text = head + "\n\n" + "\n".join(f"{a}: {b}" for a, b in facts) + f"\n\nFiling: {filing}\nDashboard: {DASHBOARD}\n"
    return subject, body, text


def send_email(subject, body, text):
    cfg = json.load(open(SETTINGS_F))
    pw = open(PASS_F).read().strip().replace(" ", "")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((cfg.get("name", "EDINET 5% Alerts"), cfg["from"]))
    msg["To"] = ", ".join(cfg["to"])
    msg["Message-ID"] = make_msgid()
    msg.set_content(text)
    msg.add_alternative(body, subtype="html")
    with smtplib.SMTP(cfg.get("smtp", "smtp.gmail.com"), cfg.get("port", 587), timeout=30) as s:
        s.starttls(context=ssl.create_default_context())
        s.login(cfg.get("user") or cfg["from"], pw)  # "user": SMTP login when it differs from the sender (e.g. Brevo)
        s.send_message(msg)
