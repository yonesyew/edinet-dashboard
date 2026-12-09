#!/usr/bin/env python3
"""Pull EDINET large-shareholding reports (大量保有報告書 / 変更報告書) and build a local dashboard.

Usage:
  python3 edinet_pull.py                 # incremental: refresh recent days, fetch new filings, rebuild dashboard
  python3 edinet_pull.py --days 90       # backfill the last 90 days
  python3 edinet_pull.py --since 2025-12-01
Stdlib only. Reads the API key from edinet_key.txt next to this script.
"""
import argparse, csv, html, datetime, io, json, os, re, sys, time, unicodedata, urllib.request, urllib.error, zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
LISTS = os.path.join(DATA, "lists")
DOCS = os.path.join(DATA, "docs")
BASE = "https://api.edinet-fsa.go.jp/api/v2"
JST = datetime.timezone(datetime.timedelta(hours=9))


def key():
    return open(os.path.join(HERE, "edinet_key.txt")).read().strip()


def http(url, tries=4):
    for i in range(tries):
        try:
            with urllib.request.urlopen(url, timeout=90) as r:
                return r.read()
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if i == tries - 1:
                raise
            time.sleep(2 * (i + 1))


CODELIST_URL = "https://disclosure2dl.edinet-fsa.go.jp/searchdocument/codelist/Edinetcode.zip"
CODELIST = os.path.join(DATA, "EdinetcodeDlInfo.csv")


def refresh_codelist(max_age_days=7):
    """EDINET code list: EDINET code -> English company name. Refreshed weekly; failures are non-fatal."""
    try:
        if os.path.exists(CODELIST) and time.time() - os.path.getmtime(CODELIST) < max_age_days * 86400:
            return
        z = zipfile.ZipFile(io.BytesIO(http(CODELIST_URL)))
        name = [n for n in z.namelist() if n.lower().endswith(".csv")][0]
        open(CODELIST, "wb").write(z.read(name))
        print("refreshed EDINET code list")
    except Exception as e:
        print("code list refresh failed:", repr(e)[:200])


def load_codelist():
    out = {}
    if not os.path.exists(CODELIST):
        return out
    import csv
    raw = open(CODELIST, "rb").read()
    for enc in ("cp932", "utf-8-sig", "utf-8"):
        try:
            txt = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    lines = txt.splitlines()
    hdr_i = next((i for i, l in enumerate(lines[:5]) if "ＥＤＩＮＥＴコード" in l or "EDINETコード" in l), 1)
    rd = csv.reader(lines[hdr_i:])
    hdr = next(rd)
    ci = 0
    ei = next((i for i, h in enumerate(hdr) if "英字" in h), None)
    if ei is None:
        return out
    for row in rd:
        if len(row) > ei and row[ci] and row[ei].strip():
            out[row[ci].strip()] = nk(row[ei])
    return out


def nk(s):
    return html.unescape(unicodedata.normalize("NFKC", s or "")).strip()


# ---------- daily lists ----------
def get_list(day, k, force=False):
    p = os.path.join(LISTS, day + ".json")
    if os.path.exists(p) and not force:
        return json.load(open(p, encoding="utf-8"))
    js = json.loads(http(f"{BASE}/documents.json?date={day}&type=2&Subscription-Key={k}"))
    if str(js.get("metadata", {}).get("status")) != "200":
        raise RuntimeError(f"list {day}: {js.get('metadata')}")
    rows = [r for r in js.get("results", []) if r.get("ordinanceCode") == "060"]
    json.dump(rows, open(p, "w", encoding="utf-8"), ensure_ascii=False)
    return rows


# ---------- parse one report ----------
def parse_csv_zip(blob):
    z = zipfile.ZipFile(io.BytesIO(blob))
    name = next(n for n in z.namelist() if n.lower().endswith(".csv") and "XBRL_TO_CSV" in n)
    text = z.read(name).decode("utf-16")
    rows = list(csv.reader(io.StringIO(text), delimiter="\t"))
    out = []
    for r in rows[1:]:
        if len(r) < 9:
            continue
        el = r[0].split(":")[-1]
        out.append((el, r[2], r[8]))
    return out


def val(v):
    v = (v or "").strip()
    return None if v in ("", "－", "-", "―") else v


def fnum(v):
    v = val(v)
    if v is None:
        return None
    try:
        return float(v.replace(",", ""))
    except ValueError:
        return None


def pick_ratio(by_ctx):
    """by_ctx: {context: float}. Prefer a joint/total context, else single holder, else sum of holders."""
    if not by_ctx:
        return None
    if "FilingDateInstant" in by_ctx:  # report-level total for filer + joint holders
        return by_ctx["FilingDateInstant"]
    for c, v in by_ctx.items():
        if "Total" in c or "JointHolders" in c or "FilersAndJointHolders" in c:
            return v
    holders = {c: v for c, v in by_ctx.items() if "Holder" in c}
    if len(holders) == 1:
        return next(iter(holders.values()))
    if holders:
        return round(sum(holders.values()), 6)
    return next(iter(by_ctx.values()))


def extract(rows):
    doc = {}
    ratio, prior, held, outst = {}, {}, {}, {}
    purposes, names, proposals = [], [], []
    holder_ctxs = set()
    for el, ctx, v in rows:
        if "Member" in ctx:
            holder_ctxs.add(ctx)
        if el == "HoldingRatioOfShareCertificatesEtc":
            x = fnum(v)
            if x is not None:
                ratio[ctx] = x
        elif el == "HoldingRatioOfShareCertificatesEtcPerLastReport":
            x = fnum(v)
            if x is not None:
                prior[ctx] = x
        elif el == "TotalNumberOfStocksEtcHeld":
            x = fnum(v)
            if x is not None:
                held[ctx] = x
        elif el == "TotalNumberOfOutstandingStocksEtc":
            x = fnum(v)
            if x is not None:
                outst[ctx] = x
        elif el == "PurposeOfHolding" and val(v):
            purposes.append(nk(v))
        elif el == "ActOfMakingImportantProposalEtc" and val(v):
            proposals.append(nk(v))
        elif el == "Name" and val(v) and "Member" in ctx:
            names.append(nk(v))
        elif ctx == "FilingDateInstant" or ctx.startswith("FilingDateInstant") and "Member" not in ctx:
            if el in ("NameOfIssuer", "SecurityCodeOfIssuer", "DocumentTitleCoverPage", "ReasonForFilingChangeReportCoverPage",
                      "DateWhenFilingRequirementAroseCoverPage", "FilingDateCoverPage", "FilerNameInEnglishDEI",
                      "FilerNameInJapaneseDEI", "StockListing", "AmendmentFlagDEI", "EDINETCodeDEI"):
                doc[el] = val(v)
    held_v = pick_ratio(held)
    out_v = max(outst.values()) if outst else None
    r = pick_ratio(ratio)
    if r is None and held_v and out_v:
        r = round(held_v / out_v, 4)
    return {
        "issuer": nk(doc.get("NameOfIssuer")),
        "code": nk(doc.get("SecurityCodeOfIssuer")),
        "title": nk(doc.get("DocumentTitleCoverPage")),
        "reason": nk(doc.get("ReasonForFilingChangeReportCoverPage")),
        "eventDate": doc.get("DateWhenFilingRequirementAroseCoverPage"),
        "filerEn": nk(doc.get("FilerNameInEnglishDEI")),
        "market": nk(doc.get("StockListing")),
        "ratio": r,
        "prior": pick_ratio(prior),
        "held": held_v,
        "outstanding": out_v,
        "holders": max(len([c for c in holder_ctxs if "Holder" in c]), len(set(names)), 1),
        "holderNames": list(dict.fromkeys(names))[:12],
        "purpose": " / ".join(dict.fromkeys(purposes))[:600],
        "proposal": " / ".join(dict.fromkeys(proposals))[:300],
    }


PARSER_VERSION = 2  # bump to force re-parsing of every cached report


def cached_ok(did):
    p = os.path.join(DOCS, did + ".json")
    if not os.path.exists(p):
        return False
    try:
        d = json.load(open(p, encoding="utf-8"))
        return not d.get("err") and d.get("v") == PARSER_VERSION
    except Exception:
        return False


def download_zip(url, tries=6):
    """EDINET sometimes answers with a non-zip (throttling / error JSON). Retry with backoff."""
    last = b""
    for i in range(tries):
        blob = http(url)
        if blob[:2] == b"PK":
            return blob
        last = blob
        time.sleep(3 * (i + 1))
    raise RuntimeError("not a zip after retries: " + last[:160].decode("utf-8", "replace"))


def fetch_doc(meta, k):
    p = os.path.join(DOCS, meta["docID"] + ".json")
    if cached_ok(meta["docID"]):
        return json.load(open(p, encoding="utf-8"))
    rec = {"err": None, "v": PARSER_VERSION}
    try:
        if meta.get("csvFlag") == "1":
            rec.update(extract(parse_csv_zip(download_zip(f"{BASE}/documents/{meta['docID']}?type=5&Subscription-Key={k}"))))
        else:
            rec["err"] = "no csv"
    except Exception as e:  # keep going; record the error so the next run retries it
        rec["err"] = repr(e)[:300]
    json.dump(rec, open(p, "w", encoding="utf-8"), ensure_ascii=False)
    return rec


# ---------- classification ----------
ACTIVISTS = [
    # (display name, tier, fund type, patterns matched against filer + joint holder names, NFKC-normalized, case-insensitive)
    # Hard = public campaigns, proxy fights, hostile/contested bids. Medium = shareholder proposals and public
    # letters, mostly negotiated. Soft = private engagement / "friendly" activism, rarely public.
    ("Elliott", "Hard", "Hedge fund", ["elliott", "エリオット"]),
    ("Oasis", "Hard", "Hedge fund", ["oasis", "オアシス"]),
    ("Murakami group", "Hard", "Own capital", ["村上世彰", "村上貴輝", "シティインデックスイレブンス", "エスグラントコーポレーション", "南青山不動産", "株式会社レノ", "c&iホールディングス", "c&i holdings", "野村絢", "city index eleventh"]),
    ("Effissimo", "Hard", "Not confirmed", ["effissimo", "エフィッシモ"]),
    ("3D Investment", "Hard", "Not confirmed", ["3d investment", "スリーディー"]),
    ("Dalton / NAVF", "Hard", "Value long-only", ["dalton", "ダルトン", "nippon active value", "ニッポン・アクティブ・バリュー"]),
    ("Strategic Capital", "Hard", "Not confirmed", ["ストラテジックキャピタル", "strategic capital"]),
    ("Palliser", "Hard", "Hedge fund", ["palliser", "パリサー"]),
    ("Yamauchi No.10", "Hard", "Family office", ["yamauchi-no.10", "yamauchi no.10", "ヤマウチ・ナンバーテン"]),
    ("Third Point", "Hard", "Hedge fund", ["third point", "サード・ポイント"]),
    ("ValueAct", "Medium", "Value long-only", ["valueact", "バリューアクト"]),
    ("AVI", "Medium", "Value long-only", ["asset value investors", "アセット・バリュー・インベスターズ", "aviジャパン"]),
    ("Hibiki Path", "Medium", "Not confirmed", ["hibiki path", "ひびき・パース", "ひびきパース"]),
    ("Kaname Capital", "Medium", "Not confirmed", ["kaname", "カナメキャピタル"]),
    ("Farallon", "Medium", "Hedge fund", ["farallon", "ファラロン"]),
    ("Fir Tree", "Medium", "Hedge fund", ["fir tree", "ファー・ツリー"]),
    ("Lim Advisors", "Medium", "Hedge fund", ["lim advisors", "リム・アドバイザーズ", "lim japan"]),
    ("MIRI Capital", "Medium", "Not confirmed", ["miri capital"]),
    ("Old Peak", "Medium", "Not confirmed", ["old peak"]),
    ("Symphony Financial", "Medium", "Not confirmed", ["シンフォニー・フィナンシャル", "symphony financial"]),
    ("Maple Rock", "Medium", "Hedge fund", ["maple rock", "メープルロック"]),
    ("Axium Capital", "Medium", "Not confirmed", ["axium capital", "アクシウム"]),
    ("Ariake Capital", "Medium", "Hedge fund", ["ありあけキャピタル", "ariake capital"]),
    ("UGS Asset Management", "Medium", "Not confirmed", ["ugsアセットマネジメント", "ugs asset management"]),
    ("Ueshima / DOE5%", "Medium", "Own capital", ["doe5パーセント", "doe5%", "植島 幹九郎", "植島幹九郎"]),
    ("Senjin Capital", "Medium", "Not confirmed", ["senjin capital", "センジン"]),
    ("Rangeley Capital", "Medium", "Not confirmed", ["rangeley capital"]),
    ("Silchester", "Medium", "Value long-only", ["silchester", "シルチェスター"]),
    ("Zennor", "Soft", "Value long-only", ["zennor", "ゼナー"]),
    ("Taiyo Pacific", "Soft", "Value long-only", ["taiyo pacific", "タイヨウ・パシフィック", "taiyo fund"]),
    ("Ichigo", "Soft", "Value long-only", ["いちごアセット", "ichigo asset", "ichigo trust", "イチゴトラスト"]),
    ("Kadensa", "Soft", "Hedge fund", ["kadensa", "カデンサ"]),
    ("GMO (Grantham)", "Soft", "Value long-only", ["grantham", "グランサム"]),
]

# One-line descriptions shown on the dashboard's "Activist funds" tab.
ACTIVIST_NOTES = {
    "Elliott": "US hedge fund founded by Paul Singer. Large, public Japan campaigns, e.g. Tokyo Gas, Sumitomo Realty, Dai Nippon Printing, and fighting for a higher price in the Toyota Industries buyout.",
    "Oasis": "Hong Kong hedge fund led by Seth Fischer. Public campaigns with presentations, EGM requests and votes against management, e.g. Kao and Kobayashi Pharmaceutical.",
    "Murakami group": "Yoshiaki Murakami, family members and their vehicles (City Index Eleventh, S-Grant, Minami Aoyama Fudosan, Reno). Builds large stakes, pushes buybacks and sales, and sometimes launches its own tender offers.",
    "Effissimo": "Secretive Singapore fund founded by former Murakami Fund staff. Takes very large, long-held stakes (e.g. Toshiba, Kawasaki Kisen, Nissan); usually silent but went public against Toshiba's board in 2021.",
    "3D Investment": "Singapore fund. Public campaigns including board fights and shareholder proposals, e.g. Fuji Soft, Sapporo, Square Enix.",
    "Dalton / NAVF": "Dalton Investments (US) and Nippon Active Value Fund (London-listed). Many proposals and buyout pushes at small and mid caps; led the 2025 board challenge at Fuji Media.",
    "Strategic Capital": "Tokyo fund founded by a former Murakami Fund executive. Files shareholder proposals every AGM season at small and mid caps, mostly on payouts, cross-holdings and governance.",
    "Palliser": "London hedge fund. Public campaigns with board nominees and AGM resolutions, e.g. Keisei Electric Railway (over its Oriental Land stake) and Toyo Tire.",
    "Yamauchi No.10": "Family office of the Nintendo founding family. Made a contested takeover bid for Toyo Construction in 2023 and owns a majority of Taiyo Pacific.",
    "Third Point": "US hedge fund led by Dan Loeb. Occasional high-profile Japan campaigns, e.g. pushing Sony to spin off its chip business and challenging Seven & i on succession.",
    "ValueAct": "US fund that usually works with management and takes board seats (e.g. Olympus, JSR), but ran a proxy fight to replace Seven & i directors in 2023.",
    "AVI": "London value manager (Asset Value Investors, AVI Japan Opportunity Trust). Concentrated small-cap stakes, public letters and shareholder proposals, e.g. NC Holdings, SK Kaken, Wacom.",
    "Hibiki Path": "Tokyo fund that files shareholder proposals and runs public campaigns at small caps, e.g. Japan Pure Chemical, Sodick, Tomoe.",
    "Kaname Capital": "Japan small-cap activist. Open letters, director-removal proposals and even lawsuits, e.g. Cawachi, Fukuda Denshi, Proto's founder buyout.",
    "Farallon": "US hedge fund. Pushed Toshiba to seek buyout offers, urged TD Holdings to unwind cross-holdings, and engages Astellas.",
    "Fir Tree": "US hedge fund. Best known in Japan for its 2019 campaign at JR Kyushu, with buyback and board proposals.",
    "Lim Advisors": "Hong Kong hedge fund. Shareholder proposals and public pushes on capital returns and spin-offs, e.g. Japan Tobacco, Zojirushi, Torii Pharmaceutical.",
    "MIRI Capital": "Japan-focused fund. We found little public record of its campaigns, so treat its tier as provisional.",
    "Old Peak": "Asia-based value fund with concentrated Japan small-cap stakes and engagement (e.g. Digital Garage). Limited public campaign record.",
    "Symphony Financial": "Tokyo-based fund led by David Baran that calls its approach 'friendly activism': private engagement with occasional proposals.",
    "Maple Rock": "Canadian hedge fund. We found little public record of its Japan campaigns, so treat its tier as provisional.",
    "Axium Capital": "Singapore fund focused on Japan small and mid caps. Public pushes including recommending votes against directors at Soken Chemical.",
    "Ariake Capital": "Tokyo hedge fund founded by former Goldman Sachs analysts, concentrated in regional banks. Pushes on capital policy and cross-holdings.",
    "UGS Asset Management": "Japanese manager that files shareholder proposals at small caps, e.g. Toyo Securities, Yamato, TriIs.",
    "Ueshima / DOE5%": "Individual investor Kankuro Ueshima and his vehicle DOE5% Co. Builds stakes in small caps and states it may make proposals to raise payouts.",
    "Senjin Capital": "Australian fund that engages undervalued Japan small caps, e.g. Iwabuchi.",
    "Rangeley Capital": "US small-cap activist investor with a handful of Japan positions where it states it may advise management or make proposals.",
    "Silchester": "London long-only value manager with large, patient Japan holdings. Has stepped up: dividend proposals at regional banks (Iwate, Shiga, Chugoku), Obayashi, and an EGM demand at Medipal.",
    "Zennor": "London long-only value manager focused on Japan. Private engagement on capital use; rarely public.",
    "Taiyo Pacific": "US manager focused on 'friendly' Japan engagement with management. Majority owned by the Yamauchi No.10 family office since 2022.",
    "Ichigo": "Ichigo Asset Management and Ichigo Trust (Tokyo, founded by Scott Callon). Long-term, governance-focused investing; went public only in rare cases.",
    "Kadensa": "Japan-focused hedge fund with concentrated positions and private engagement. Limited public campaign record.",
    "GMO (Grantham)": "Boston manager. Its Usonian Japan Value Creation strategy (acquired 2020) engages companies privately on capital efficiency.",
}

BROKER_PAT = re.compile(r"商品在庫|証券業務|トレーディング|ディーリング|短期売買|貸株|消費貸借|担保|マーケットメイク")
STRATEGIC_PAT = re.compile(r"政策|取引関係|業務提携|資本提携|資本業務|安定株主|事業上|関係強化|協力関係")
CONTROL_PAT = re.compile(r"子会社|親会社|関係会社|関連会社|持分法|経営権|支配|経営参加|グループ会社|連結")
PURE_PAT = re.compile(r"純投資|投資一任|運用|ポートフォリオ|信託財産|投資信託|顧客.*資産")
SPECIAL_FORMS = {"030000", "030002"}  # 特例対象株券等 (banks, brokers, asset managers under special rules)
FINANCIAL_PAT = re.compile(r"証券|銀行|信託|アセット|投信|投資顧問|生命|損害保険|ファンド|キャピタル|インベスト|capital|asset|securities|bank|investment|fund|partners|management", re.I)


TAKEPRIVATE_PAT = re.compile(r"非公開化|公開買付|スクイーズ|完全子会社化|株式併合")
STRONG_PROP_PAT = re.compile(r"重要提案|株主提案|取締役.{0,6}(指名|選任).{0,4}提案")
NEG_PAT = re.compile(r"予定(は|も)?(ない|無い|ありません|ございません)|行わない|行いません|目的としない|目的とはしない|意図(は|も)?(ない|ありません)")
ENGAGE_PAT = re.compile(r"経営陣.{0,12}(提言|助言|対話|意見)|経営の助言|建設的(な)?対話|エンゲージメント|企業価値向上.{0,10}(提言|働きかけ)")
FOUNDER_PAT = re.compile(r"資産管理会社|創業者|創業家|代表取締役|役員として|取締役として|経営者|親族|オーナー")
NONE_PROP = re.compile(r"^(該当|特に|なし|無し|ありません|詳細|上記|-|－)")
CORP_PAT = re.compile(r"株式会社|㈱|有限会社|合同会社|ホールディングス|Co\.|Corporation|Corp\.|Inc|Ltd|Limited|LLC|GmbH|PTE|S\.A\.|N\.V\.|AG\b|PLC", re.I)


# Phrase glossary -> short English summary of the stated purpose (order = display order)
PURPOSE_EN = [
    (r"非公開化", "Take-private of the issuer"),
    (r"公開買付", "Tender offer"),
    (r"完全子会社化|株式併合|スクイーズ", "Squeeze-out / full acquisition"),
    (r"取締役.{0,8}(指名|選任).{0,6}提案|株主提案", "Shareholder proposals (board nominations etc.)"),
    (r"重要提案", "May make important proposals (activist)"),
    (r"増配|自己株式の(買入|取得)|自社株買い|資本政策", "Push on capital policy / payouts"),
    (r"経営陣.{0,12}(助言|提言)|経営の助言|適切な助言", "Advice to management"),
    (r"建設的(な)?対話|エンゲージメント|スチュワードシップ", "Constructive engagement"),
    (r"割安|過小評価", "Views shares as undervalued"),
    (r"保有割合を増加|追加取得", "May buy more"),
    (r"売却の可能性|処分する可能性|売却する可能性", "May sell"),
    (r"経営参加|経営に参画|経営への参加|経営権|支配", "Management participation / control"),
    (r"親会社", "Parent company"),
    (r"子会社|関係会社|関連会社|持分法|グループ会社|グループ企業", "Group company / affiliate"),
    (r"業務資本提携|資本業務提携|業務提携|資本提携", "Business & capital alliance"),
    (r"政策投資|政策保有", "Strategic (cross-shareholding)"),
    (r"取引関係|友好関係|協力関係|関係強化|関係の維持", "Maintain business relationship"),
    (r"安定株主", "Stable shareholder"),
    (r"資産管理会社", "Founder's / CEO's asset-management company"),
    (r"創業者|創業家", "Founder"),
    (r"代表取締役|取締役として|役員として|経営者", "Company director / executive"),
    (r"従業員持株|持株会", "Employee shareholding"),
    (r"純投資|消極的投資|投資収益", "Pure investment"),
    (r"長期(的に)?保有|長期投資|中長期", "Long-term holding"),
    (r"投資一任|投資信託|信託財産|顧客.{0,10}(資産|財産)|ファンド.{0,6}(資産|運用)|資産運用", "Managing client / fund assets"),
    (r"商品在庫|ディーリング|トレーディング|短期売買|証券業務|一時保有|マーケットメイク", "Broker trading inventory"),
    (r"貸株|借入|レンディング|消費貸借", "Stock lending / borrowing"),
    (r"担保", "Held as collateral"),
    (r"第三者割当|新株予約権", "Via third-party allotment / warrants"),
    (r"事業再生|再生支援", "Turnaround / restructuring support"),
]
PURPOSE_EN = [(re.compile(a), b) for a, b in PURPOSE_EN]


def purpose_en(p):
    p = p or ""
    if not p.strip() or re.match(r"^(該当|なし|無し)", p.strip()):
        return "Not stated"
    out = []
    for rx, en in PURPOSE_EN:
        if rx.search(p) and en not in out:
            out.append(en)
    if "May make important proposals (activist)" in out and NEG_PAT.search(p) and not strong_proposal(p):
        out.remove("May make important proposals (activist)")
        out.append("No proposals planned")
    return " · ".join(out) if out else "Other (see original)"


def clean_proposal(pr):
    pr = (pr or "").strip()
    return "" if (not pr or NONE_PROP.search(pr)) else pr


def strong_proposal(text):
    for m in STRONG_PROP_PAT.finditer(text or ""):
        window = text[m.start():m.end() + 40]
        if not NEG_PAT.search(window):
            return True
    return False


def purpose_cat(p, proposal, form, filer_is_corp, activist=None):
    p = p or ""
    if form in SPECIAL_FORMS:  # special-rule filers by law cannot have proposal intent
        if BROKER_PAT.search(p) and not PURE_PAT.search(p):
            return "Broker / lending"
        return "Pure investment" if not BROKER_PAT.search(p) else "Broker / lending"
    if activist or strong_proposal(p) or strong_proposal(clean_proposal(proposal)):
        return "Activist / proposals"
    if TAKEPRIVATE_PAT.search(p):
        return "Take-private / TOB"
    if FOUNDER_PAT.search(p) or not filer_is_corp:
        return "Founder / insider"
    if CONTROL_PAT.search(p):
        return "Control / affiliate"
    if STRATEGIC_PAT.search(p):
        return "Strategic / cross-holding"
    if ENGAGE_PAT.search(p):
        return "Engagement"
    if BROKER_PAT.search(p):
        return "Broker / lending"
    if PURE_PAT.search(p):
        return "Pure investment"
    return "Other" if p else "Unknown"


def is_corp(filer, filer_en):
    return bool(CORP_PAT.search(filer) or CORP_PAT.search(filer_en or "") or FINANCIAL_PAT.search(filer + " " + (filer_en or "")))


def classify(x):
    corp = is_corp(x["filer"], x.get("filerEn"))
    x["cat"] = purpose_cat(x["purpose"], x["proposal"], x["form"], corp, x.get("act") if x.get("actTier") in ("Hard", "Medium") else None)
    fin = x["special"] or bool(FINANCIAL_PAT.search(x["filer"] + " " + (x.get("filerEn") or "")))
    cut = x["event"] in ("Reduction", "Dropped below 5%")
    x["parentCut"] = bool(
        cut and corp and not fin and x["filer"] != x["issuer"]
        and (x["cat"] == "Control / affiliate"
             or (x["cat"] in ("Strategic / cross-holding", "Other", "Unknown") and (x["prior"] or 0) >= 0.15))
    )
    x["crossUnwind"] = bool(cut and x["cat"] == "Strategic / cross-holding")
    x["insiderSell"] = bool(cut and x["cat"] == "Founder / insider")
    x["purposeTags"] = purpose_en(x["purpose"])


def activist_of(names):
    s = " ".join(names).lower()
    for disp, tier, style, pats in ACTIVISTS:
        for pat in pats:
            if pat.lower() in s:
                return disp, tier, style
    return None, None, None


CODES = {}
CORP_SUFFIX = re.compile(r"^(株式会社|\(株\)|㈱)\s*|\s*(株式会社|\(株\)|㈱)$")


def latin_name(jp):
    """Fallback English name when EDINET has none: use the Japanese name only if it is already in Latin letters."""
    core = CORP_SUFFIX.sub("", jp).strip()
    return core if core and re.fullmatch(r"[A-Za-z0-9 &.,'\-・]+", core) and re.search(r"[A-Za-z]", core) else ""


def build_rows():
    CODES.update(load_codelist())
    metas = {}
    for fn in sorted(os.listdir(LISTS)):
        for m in json.load(open(os.path.join(LISTS, fn), encoding="utf-8")):
            metas[m["docID"]] = m
    rows = []
    for did, m in metas.items():
        p = os.path.join(DOCS, did + ".json")
        if not os.path.exists(p):
            continue
        d = json.load(open(p, encoding="utf-8"))
        if d.get("err"):
            continue
        if m.get("withdrawalStatus") not in (None, "0"):
            continue
        form = m.get("formCode") or ""
        desc = m.get("docDescription") or ""
        r, pr = d.get("ratio"), d.get("prior")
        filer = nk(m.get("filerName"))
        names = [filer, d.get("filerEn") or ""] + (d.get("holderNames") or [])
        rows.append({
            "id": did, "t": m.get("submitDateTime"), "form": form, "desc": desc,
            "doc": m.get("docTypeCode"), "filer": filer, "filerEn": d.get("filerEn") or CODES.get(m.get("edinetCode") or "", ""),
            "filerCode": m.get("edinetCode"), "issCode": m.get("issuerEdinetCode"),
            "issuerEn": CODES.get(m.get("issuerEdinetCode") or "", "") or latin_name(d.get("issuer") or ""),
            "issuer": d.get("issuer") or "", "code": d.get("code") or "", "market": d.get("market") or "",
            "ratio": r, "prior": pr, "held": d.get("held"), "out": d.get("outstanding"),
            "holders": d.get("holders"), "jh": (d.get("holderNames") or [])[:12],
            "purpose": d.get("purpose") or "", "proposal": d.get("proposal") or "",
            "reason": d.get("reason") or "", "ev": d.get("eventDate"),
            "parent": m.get("parentDocID"), "err": d.get("err"),
            "act": activist_of(names)[0], "actTier": activist_of(names)[1], "actStyle": activist_of(names)[2],
            "special": form in SPECIAL_FORMS,
        })
    rows.sort(key=lambda x: (x["t"] or "", x["id"]))
    pmap = {}
    pm_path = os.path.join(DATA, "purpose_en.json")  # exact purpose string -> English translation
    if os.path.exists(pm_path):
        try:
            pmap = json.load(open(pm_path, encoding="utf-8"))
        except Exception as e:
            print("could not read purpose_en.json:", e, file=sys.stderr)
    # fill prior from our own history when the report lacks it; classify events
    last = {}
    for x in rows:
        k = (x["filerCode"], x["issCode"])
        if x["doc"] == "360":
            x["event"] = "Correction"
        else:
            is_new = x["form"] in ("010000", "030000")
            if x["prior"] is None and not is_new and k in last:
                x["prior"] = last[k]
                x["priorSrc"] = "history"
            r, pr = x["ratio"], x["prior"]
            if is_new:
                x["event"] = "New 5%+"
            elif r is not None and r < 0.05:
                x["event"] = "Dropped below 5%"
            elif r is not None and pr is not None and r - pr > 1e-9:
                x["event"] = "Increase"
            elif r is not None and pr is not None and pr - r > 1e-9:
                x["event"] = "Reduction"
            elif "短期大量譲渡" in x["desc"]:
                x["event"] = "Reduction"
            else:
                x["event"] = "Other change"
        if x["ratio"] is not None:
            last[k] = x["ratio"]
        x["delta"] = round(x["ratio"] - x["prior"], 6) if x["ratio"] is not None and x["prior"] is not None else None
        classify(x)
        x["purposeEn"] = pmap.get(x["purpose"], "")
    match_counterparties(rows)
    rows.reverse()
    return rows


def match_counterparties(rows, window_days=7):
    """Pair a stake cut with another filer's increase/new stake in the same company at about the same time and size.
    Inferred only: shown as 'possible' buyer/seller."""
    def day(x):
        d = x.get("ev") or (x.get("t") or "")[:10]
        try:
            return datetime.date.fromisoformat(d[:10])
        except ValueError:
            return None
    def size(x):
        if x["event"] == "New 5%+":
            return x.get("ratio")
        return abs(x["delta"]) if x.get("delta") is not None else None
    by_iss = {}
    for x in rows:
        if (x["event"] in ("Reduction", "Dropped below 5%", "Increase", "New 5%+") and x.get("issCode")
                and not x.get("special") and x.get("cat") != "Broker / lending" and (size(x) or 0) >= 0.02):
            by_iss.setdefault(x["issCode"], []).append(x)
    for lst in by_iss.values():
        sells = [x for x in lst if x["event"] in ("Reduction", "Dropped below 5%") and size(x)]
        buys = [x for x in lst if x["event"] in ("Increase", "New 5%+") and size(x)]
        used = set()
        for sx in sells:
            ds, ss = day(sx), size(sx)
            best, bscore = None, None
            for bx in buys:
                if bx["id"] in used or bx["filerCode"] == sx["filerCode"]:
                    continue
                db = day(bx)
                if not ds or not db or abs((db - ds).days) > window_days:
                    continue
                sb = size(bx)
                if not (0.67 <= sb / ss <= 1.5 or abs(sb - ss) <= 0.005):
                    continue
                score = abs(sb - ss) + abs((db - ds).days) * 0.001
                if bscore is None or score < bscore:
                    best, bscore = bx, score
            if best:
                used.add(best["id"])
                sx["cpty"] = best.get("act") or best.get("filerEn") or best["filer"]
                sx["cptyIss"] = best["issCode"]
                best["cpty"] = sx.get("act") or sx.get("filerEn") or sx["filer"]


KEEP = ["id", "t", "filer", "filerEn", "filerCode", "issCode", "issuer", "issuerEn", "code", "market", "ratio", "prior", "holders",
        "jh", "purpose", "purposeEn", "purposeTags", "reason", "event", "delta", "cat", "act", "actTier", "actStyle", "special", "parentCut", "crossUnwind", "insiderSell", "cpty", "ev"]


def slim(x):
    y = {k: x.get(k) for k in KEEP}
    for k in ("filer", "filerEn", "issuer", "purpose", "reason"):
        if isinstance(y.get(k), str):
            y[k] = html.unescape(y[k])
    y["purpose"] = (y["purpose"] or "")[:160]
    y["purposeEn"] = (y["purposeEn"] or "")[:260]
    y["reason"] = (y["reason"] or "")[:60]
    y["jh"] = [n[:40] for n in (y["jh"] or [])[1:4]]
    return {k: v for k, v in y.items() if not (v is None or v is False or v == "" or v == [])}


FEED_DAYS = 400


def trim_rows(rows):
    """Keep every filing from the last FEED_DAYS days. From older history keep only each holder's latest
    filing per company, and only if that stake is still 5%+ (so long-held positions still show) ."""
    cut = (datetime.datetime.now(JST) - datetime.timedelta(days=FEED_DAYS)).strftime("%Y-%m-%d")
    seen, out = set(), []
    for x in rows:  # newest first
        k = (x.get("filerCode"), x.get("issCode"))
        recent = (x.get("t") or "") >= cut
        first = k not in seen and x.get("event") != "Correction"
        if x.get("event") != "Correction":
            seen.add(k)
        if recent:
            out.append(x)
        elif first and (x.get("ratio") or 0) >= 0.05 and x.get("event") != "Dropped below 5%":
            out.append(x)
    return out


def write_outputs(rows):
    gen = datetime.datetime.now(JST).strftime("%Y-%m-%d %H:%M JST")
    json.dump({"generated": gen, "rows": rows}, open(os.path.join(DATA, "filings_full.json"), "w", encoding="utf-8"), ensure_ascii=False)
    funds = [{"name": d, "tier": t, "style": st_, "note": ACTIVIST_NOTES.get(d, "")} for d, t, st_, _ in ACTIVISTS]
    payload = {"generated": gen, "rows": [slim(x) for x in rows], "funds": funds}
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    open(os.path.join(DATA, "filings.json"), "w", encoding="utf-8").write(blob)
    tpl = open(os.path.join(HERE, "dashboard_template.html"), encoding="utf-8").read()
    html = tpl.replace("/*__DATA__*/null", blob.replace("</", "<\\/"))
    open(os.path.join(HERE, "dashboard.html"), "w", encoding="utf-8").write(html)
    print(f"wrote dashboard.html with {len(rows)} filings (generated {gen})")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=None)
    ap.add_argument("--since", default=None)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--build-only", action="store_true")
    ap.add_argument("--until", default=None, help="last day to fetch (backfills)")
    ap.add_argument("--no-build", action="store_true", help="fetch only, don't rebuild the dashboard (backfills)")
    a = ap.parse_args()
    os.makedirs(LISTS, exist_ok=True)
    os.makedirs(DOCS, exist_ok=True)
    if not a.build_only:
        # At 7:30 the Mac may have just woken up with no network yet: wait up to 10 minutes for DNS.
        import socket
        for i in range(60):
            try:
                socket.gethostbyname("api.edinet-fsa.go.jp")
                break
            except OSError:
                if i == 0:
                    print("network not ready, waiting...")
                time.sleep(10)
        refresh_codelist()
        k = key()
        today = datetime.datetime.now(JST).date()
        if a.since:
            start = datetime.date.fromisoformat(a.since)
        elif a.days:
            start = today - datetime.timedelta(days=a.days)
        else:
            have = sorted(f[:10] for f in os.listdir(LISTS))
            start = datetime.date.fromisoformat(have[-1]) - datetime.timedelta(days=3) if have else today - datetime.timedelta(days=30)
        end = datetime.date.fromisoformat(a.until) if a.until else today
        metas, day = [], start
        while day <= end:
            ds = day.isoformat()
            recent = (today - day).days <= 3
            try:
                rows = get_list(ds, k, force=recent)
                metas += rows
            except Exception as e:
                print("list failed", ds, e, file=sys.stderr)
            day += datetime.timedelta(days=1)
        todo = [m for m in metas if not cached_ok(m["docID"]) and m.get("csvFlag") == "1"]
        print(f"{len(metas)} large-holding filings since {start}; {len(todo)} new to fetch", flush=True)
        done = 0
        with ThreadPoolExecutor(max_workers=a.workers) as ex:
            futs = [ex.submit(fetch_doc, m, k) for m in todo]
            for f in as_completed(futs):
                done += 1
                if done % 200 == 0:
                    print(f"  fetched {done}/{len(todo)}", flush=True)
        bad = [m["docID"] for m in todo if not cached_ok(m["docID"])]
        print(f"done; {len(bad)} still failing (re-run to retry)", flush=True)
    if a.no_build:
        return
    write_outputs(trim_rows(build_rows()))


if __name__ == "__main__":
    main()
