#!/usr/bin/env python3
"""Import the hand-picked daily updates document into site/data/picks.json.

The document is read as a running log: a line that is just a date starts a new
day, a short line without a link is a section heading within that day, and a
line with a link is an article. A plain line right after an article is kept as
that article's note.

Usage:
    import_picks.py                 use the newest .docx in picks/, or the
                                    Google Doc in config/picks.json if set
    import_picks.py path/to/file.docx
    import_picks.py --dry-run ...   print what would be imported, write nothing

Items already in picks.json are kept, so trimming old days out of the document
does not delete them from the site. An article that appears again under the
same date and link is updated, not duplicated.
"""
import datetime as dt
import glob
import json
import os
import re
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from io import BytesIO

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "site", "data", "picks.json")
CFG = os.path.join(ROOT, "config", "picks.json")
INBOX = os.path.join(ROOT, "picks")
INBOX_DIR = os.path.join(INBOX, "inbox")

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"

MONTHS = {m.lower(): i + 1 for i, m in enumerate(
    "January February March April May June July August September October November December".split())}
MONTHS.update({k[:3]: v for k, v in list(MONTHS.items())})
MON = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
DAY = r"(?:(?:mon|tues?|wed(?:nes)?|thu(?:rs?)?|fri|sat(?:ur)?|sun)(?:day)?,?\s+)?"
DATE_PATTERNS = [
    re.compile(r"^%s(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?%s(?:,?\s+(\d{4}))?$" % (DAY, MON), re.I),  # 16 November [2026]
    re.compile(r"^%s%s\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?$" % (DAY, MON), re.I),            # November 16[, 2026]
    re.compile(r"^%s(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})$" % DAY, re.I),                         # 16/11/2026, 16.11.26
    re.compile(r"^(\d{4})-(\d{2})-(\d{2})$"),                                                      # 2026-11-16
]

# Friendly publisher names for common domains; anything else shows its domain.
SOURCES = {
    "economictimes.indiatimes.com": "Economic Times", "timesofindia.indiatimes.com": "Times of India",
    "livemint.com": "Mint", "business-standard.com": "Business Standard", "thehindu.com": "The Hindu",
    "thehindubusinessline.com": "BusinessLine", "financialexpress.com": "Financial Express",
    "hindustantimes.com": "Hindustan Times", "indianexpress.com": "Indian Express", "moneycontrol.com": "Moneycontrol",
    "reuters.com": "Reuters", "bloomberg.com": "Bloomberg", "ft.com": "Financial Times", "wsj.com": "Wall Street Journal",
    "pib.gov.in": "PIB", "rbi.org.in": "RBI", "sebi.gov.in": "SEBI", "ndtv.com": "NDTV", "ndtvprofit.com": "NDTV Profit",
    "cnbctv18.com": "CNBC-TV18", "theprint.in": "ThePrint", "scroll.in": "Scroll", "thewire.in": "The Wire",
    "deccanherald.com": "Deccan Herald", "nikkei.com": "Nikkei Asia", "asia.nikkei.com": "Nikkei Asia",
    "fortuneindia.com": "Fortune India", "businesstoday.in": "Business Today", "inc42.com": "Inc42",
    "entrackr.com": "Entrackr", "economictimes.com": "Economic Times", "medianama.com": "MediaNama",
    "pharmabiz.com": "Pharmabiz", "telegraphindia.com": "The Telegraph", "tribuneindia.com": "The Tribune",
    "indiatoday.in": "India Today", "rediff.com": "Rediff", "thenewsminute.com": "The News Minute", "taxguru.in": "TaxGuru", "the-ken.com": "The Ken", "themorningcontext.com": "The Morning Context",
}


def parse_date(text):
    """Return (year or None, month, day) for a line that is only a date."""
    t = re.sub(r"\s+", " ", text.strip().strip(":-–—*#").strip())
    t = re.sub(r"(?<=[A-Za-z]) (\d{1,2})\s+\d{1,2}\.$", r" \1", t)  # "June 18 1." (a stray list number)
    if not t or len(t) > 40:
        return None
    for i, rx in enumerate(DATE_PATTERNS):
        m = rx.match(t)
        if not m:
            continue
        try:
            if i == 0:
                d, mon, y = int(m.group(1)), MONTHS[m.group(2).lower()[:3]], m.group(3)
            elif i == 1:
                mon, d, y = MONTHS[m.group(1).lower()[:3]], int(m.group(2)), m.group(3)
            elif i == 2:
                d, mon, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
                y = y + 2000 if y < 100 else y
            else:
                y, mon, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            y = int(y) if y else None
            dt.date(y or 2000, mon, d)  # validates day and month; 2000 is a leap year
            return y, mon, d
        except (ValueError, KeyError):
            return None
    return None


TRAILING_LINK = re.compile(r"[–—-]\s*links?\s*[.;]?$", re.I)
GENERIC_LINK = re.compile(r"^(link|links|here|source|read more|more|article|story|url)$", re.I)


def unwrap(url):
    """Outlook and Google wrap links in redirects; keep the real address."""
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    if "safelinks.protection.outlook.com" in url and q.get("url"):
        return q["url"][0]
    if re.match(r"https?://(www\.)?google\.[a-z.]+/url", url) and (q.get("q") or q.get("url")):
        return (q.get("q") or q.get("url"))[0]
    return url


def source_for(url):
    host = urllib.parse.urlparse(url).netloc.lower()
    host = re.sub(r"^(www|m|amp)\.", "", host)
    if host in SOURCES:
        return SOURCES[host]
    for dom, name in SOURCES.items():
        if host.endswith("." + dom):
            return name
    return host


def paragraphs(docx_bytes):
    """Yield (text, links, is_heading, all_bold) for each paragraph, in order."""
    z = zipfile.ZipFile(BytesIO(docx_bytes))
    rels = {}
    try:
        for rel in ET.fromstring(z.read("word/_rels/document.xml.rels")).iter(REL + "Relationship"):
            if rel.get("TargetMode") == "External":
                rels[rel.get("Id")] = rel.get("Target")
    except KeyError:
        pass
    body = ET.fromstring(z.read("word/document.xml")).find(W + "body")
    for p in body.iter(W + "p"):
        style = p.find("%spPr/%spStyle" % (W, W))
        style = style.get(W + "val") if style is not None else ""
        parts, links, bold_runs, runs = [], [], 0, 0
        for node in p.iter():
            if node.tag == W + "hyperlink":
                url = rels.get(node.get(R + "id"))
                text = "".join(t.text or "" for t in node.iter(W + "t"))
                if url and text.strip():
                    links.append((text.strip(), url))
            elif node.tag == W + "r":
                txt = "".join(t.text or "" for t in node.iter(W + "t"))
                if txt.strip():
                    runs += 1
                    b = node.find("%srPr/%sb" % (W, W))
                    if b is not None and b.get(W + "val") not in ("0", "false"):
                        bold_runs += 1
            elif node.tag == W + "t":
                parts.append(node.text or "")
            elif node.tag in (W + "tab", W + "br"):
                parts.append(" ")
            elif node.tag == W + "instrText" and "HYPERLINK" in (node.text or ""):
                m = re.search(r'HYPERLINK\s+"([^"]+)"', node.text)
                if m:
                    links.append(("", m.group(1)))
        text = re.sub(r"\s+", " ", "".join(parts)).strip()
        # Bare URLs typed as text, not as links.
        for u in re.findall(r"https?://\S+", text):
            if not any(u.rstrip(").,") == l[1] for l in links):
                links.append(("", u.rstrip(").,")))
        heading = bool(re.match(r"(?i)heading|title", style))
        yield text, links, heading, runs > 0 and bold_runs == runs


def clean_title(text, link_text, url):
    """Prefer the paragraph text minus the raw URL and any trailing '– link'."""
    t = text.replace(url, "").strip()
    t = re.sub(r"\s*[\-–—:|]?\s*\(?\b(?:links?|here|source|read more)\b\)?(?:\s*[,;&/]\s*(?:links?|here))*\s*\.?$", "", t, flags=re.I)
    t = re.sub(r"^[\-–—•*·\d.)\s]+", "", t)
    t = re.sub(r"\s*[\-–—|:(\[]*\s*$", "", t)
    t = re.sub(r"\(\s*\)|\[\s*\]", "", t).strip()
    return t or link_text or url


def resolve_year(mon, day, prev):
    """The document is newest first and dates often omit the year. The first
    date takes the latest year that doesn't put it in the future; after that a
    date more than two months later in the calendar than the one above it
    means we crossed back over a new year. A smaller jump is a heading out of
    order (e.g. October 24 followed by October 27) and keeps the year."""
    if prev is None:
        today = dt.date.today()
        y = today.year
        return y if (mon, day) <= (today.month, today.day) else y - 1
    same = dt.date(prev.year, mon, day) if (mon, day) != (2, 29) else dt.date(prev.year, 3, 1)
    return prev.year - 1 if (same - prev).days > 60 else prev.year


def parse(docx_bytes):
    items, current, section, last, prev = [], None, "", None, None
    for text, links, heading, bold in paragraphs(docx_bytes):
        if not text and not links:
            continue
        date = parse_date(text) if not links else None
        if date:
            y, mon, d = date
            when = dt.date(y or resolve_year(mon, d, prev), mon, d)
            if prev is None or when <= prev or y:
                prev = when  # an out-of-order heading doesn't move the anchor
            current, section, last = when.isoformat(), "", None
            continue
        if current is None:
            continue
        if links:
            # One paragraph can hold several links; each becomes its own item
            # unless the paragraph is a single headline with one link.
            links = [(lt, unwrap(u)) for lt, u in links]
            generic = all(not lt or GENERIC_LINK.match(lt) for lt, _ in links)
            if len(links) == 1 or generic:
                # One summary line with its article link(s), e.g. "... – link, link".
                url = links[0][1]
                last = {"date": current, "title": clean_title(text, links[0][0], url)[:600], "url": url,
                        "source": source_for(url), "section": section, "note": ""}
                more = [{"url": u, "source": source_for(u)} for _, u in links[1:] if u != url]
                if more:
                    last["more"] = more
                items.append(last)
            else:
                for lt, u in links:
                    last = {"date": current, "title": (lt or source_for(u))[:600], "url": u, "source": source_for(u),
                            "section": section, "note": ""}
                    items.append(last)
            continue
        if TRAILING_LINK.search(text):
            # "Headline – link" where the link itself was lost in copying.
            last = {"date": current, "title": clean_title(text, "", "")[:600], "url": "", "source": "",
                    "section": section, "note": ""}
            items.append(last)
            continue
        short = len(text) <= 70 and not text.endswith(".")
        if heading or (bold and short) or (short and last is None and not section):
            section, last = text.strip(":- "), None
        elif last is not None and not last["note"]:
            last["note"] = text[:500]
        else:
            # A headline pasted without a link still counts as a pick.
            last = {"date": current, "title": text[:400], "url": "", "source": "", "section": section, "note": ""}
            items.append(last)
    return items


def load_source(arg):
    if arg:
        return open(arg, "rb").read(), os.path.basename(arg)
    files = sorted(glob.glob(os.path.join(INBOX, "*.docx")), key=os.path.getmtime)
    if files:
        return open(files[-1], "rb").read(), os.path.basename(files[-1])
    if os.path.exists(CFG):
        url = json.load(open(CFG, encoding="utf8")).get("google_doc_url") or ""
        m = re.search(r"/document/d/([\w-]+)", url)
        if m:
            export = "https://docs.google.com/document/d/%s/export?format=docx" % m.group(1)
            req = urllib.request.Request(export, headers={"User-Agent": "Mozilla/5.0"})
            return urllib.request.urlopen(req, timeout=60).read(), "Google Doc"
    return None, None


def read_inbox():
    """Files the site's editor page writes to picks/inbox/: {"add": [...], "remove": [...]}.

    Each added item has date, title and url, plus optional more (extra
    links) and section. Sources are filled in here so the names stay
    consistent with document imports."""
    adds, removes, files = [], [], sorted(glob.glob(os.path.join(INBOX_DIR, "*.json")))
    for path in files:
        try:
            data = json.load(open(path, encoding="utf8"))
        except ValueError as exc:
            print("picks: skipped unreadable %s (%s)" % (os.path.basename(path), exc))
            continue
        for r in data.get("add", []):
            if not (r.get("date") and r.get("title")) or not re.match(r"^\d{4}-\d{2}-\d{2}$", r["date"]):
                continue
            url = unwrap(r.get("url") or "")
            url = url if re.match(r"^https?://", url) else ""
            more = [unwrap(u) for u in r.get("more", []) if re.match(r"^https?://", u or "") and unwrap(u) != url]
            item = {"date": r["date"], "title": str(r["title"]).strip()[:600], "url": url,
                    "source": source_for(url) if url else "", "section": str(r.get("section") or "")[:80], "note": ""}
            if more:
                item["more"] = [{"url": u, "source": source_for(u)} for u in more]
            adds.append(item)
        removes += [(r["date"], r.get("url") or r.get("title") or "") for r in data.get("remove", []) if r.get("date")]
    return adds, removes, files


# Broader headline keywords than the news rules (which expect a full release), so
# most picks land somewhere. "macro" is shown as Economy & trade on the site.
PICK_RX = {k: re.compile(v, re.I) for k, v in {
    "macro": r"\bgdp\b|inflation|\bcpi\b|\bwpi\b|\biip\b|fiscal|deficit|capex|capital expenditure|budget|\btax|\bgst\b|"
             r"repo rate|interest rate|econom|investment|\bfdi\b|\btrade\b|tariff|export|import|dut(?:y|ies)|anti-dumping|"
             r"\bfta\b|\bcepa\b|trade (?:deal|pact|agreement)|wage|\bjobs\b|employment|startup|manufactur|\bpli\b|msme",
    "finance": r"\brbi\b|\bsebi\b|\bbank|nbfc|insur|\bloan|credit|\bgold\b|stock|equit|\bipo|mutual fund|capital gains|"
               r"securities|\bbond|rupee|forex|payment|\bupi\b|fintech|derivative|lending|deposit",
    "energy": r"\boil\b|\bgas\b|crude|\blng\b|\bpower\b|electricity|\bcoal\b|solar|renewable|\bwind\b|nuclear|green hydrogen|"
              r"\bfuel|petrol|diesel|opec|refin|\bgrid\b",
    "semiconductors": r"semiconductor|\bchips?\b|\bfab\b|polysilicon|wafer|\bosat\b",
    "electronics": r"electronics|smartphone|\bmobile phones?\b|laptop|display panel",
    "tech": r"\bai\b|artificial intelligence|genai|generative|\bllms?\b|deepfake|\bdpdp\b|data protection|privacy|personal data|"
            r"it rules|intermediar|cyber|data cent|digital|copyright|online gaming|indiaai|telecom|\btrai\b|\b5g\b|satcom|spectrum|"
            r"\bmeity\b|\bgpus?\b|semiconductor mission|startup|platform|internet|software|\bsaas\b|\bit services|cloud",
    "pharma": r"pharma|\bdrugs?\b|medicine|\bapis?\b|vaccine|\bhealth|hospital|biosimilar|cdsco|fda|medical",
    "auto": r"\bauto|vehicle|\bevs?\b|\bcars?\b|two-wheeler|truck|tyre|ncap",
    "chemicals": r"chemical|fertili[sz]|petrochem|rubber|polymer|plastic|\bqco|\bdyes?\b",
    "textiles": r"textile|apparel|garment|cotton|\byarn|fabric",
    "logistics": r"logistic|\bports?\b|shipping|freight|railway|\brail\b|airport|aviation|airline|customs|warehous|highway",
}.items()}


def tag_sectors(items):
    """Sector tags for the Daily updates filter, from the same keyword rules that
    sort news into the sector pages (config/news.json)."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import fetch_news  # noqa: E402  (imported here: only needed when writing)
    for r in items:
        text = r.get("title", "") + " " + (r.get("note", "") or "")
        found = set(fetch_news.classify(r.get("title", ""), r.get("note", "") or ""))
        found |= {k for k, rx in PICK_RX.items() if rx.search(text)}
        if found:
            r["sectors"] = sorted(found)
        else:
            r.pop("sectors", None)
    return items


def write(items):
    payload = {"updated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes"), "items": tag_sectors(items)}
    with open(OUT, "w", encoding="utf8") as fh:
        json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    dry = "--dry-run" in sys.argv
    if "--retag" in sys.argv:   # re-apply sector tags to every stored item
        items = json.load(open(OUT, encoding="utf8")).get("items", [])
        write(items)
        print("picks: retagged %d items" % len(items))
        return 0
    raw, name = load_source(args[0] if args else None)
    new = parse(raw) if raw is not None else []
    inbox, removes, inbox_files = read_inbox()
    if raw is None and not inbox_files:
        print("picks: nothing to import (no .docx in picks/, no editor submissions in picks/inbox/)")
        return 0
    if dry:
        for r in new + inbox:
            print(r["date"], "|", r["section"][:20], "|", r["title"][:90], "|", r["source"], "|", r["note"][:40])
        print("picks: %d from document, %d from editor, %d removals (dry run)" % (len(new), len(inbox), len(removes)))
        return 0
    existing = json.load(open(OUT, encoding="utf8")).get("items", []) if os.path.exists(OUT) else []
    key = lambda r: (r["date"], r.get("url") or r["title"])  # noqa: E731
    merged = {key(r): r for r in existing}
    order = {}
    for i, r in enumerate(new + inbox):
        merged[key(r)] = r
        order[key(r)] = i
    for k in removes:
        merged.pop(k, None)
    # Newest day first; within a day keep the order they were added in.
    items = sorted(merged.values(), key=lambda r: (r["date"], -order.get(key(r), 10**6)), reverse=True)
    # Empty fields are left out to keep the file small; the site treats a
    # missing field as empty.
    items = [{k: v for k, v in r.items() if v or k in ("date", "title")} for r in items]
    write(items)
    for path in inbox_files:
        os.remove(path)
    print("picks: %d items over %d days (%d from %s, %d from editor, %d removed)" % (
        len(items), len({r["date"] for r in items}), len(new), name or "no document", len(inbox), len(removes)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
