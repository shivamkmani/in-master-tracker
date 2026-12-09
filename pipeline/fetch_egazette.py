#!/usr/bin/env python3
"""Gazette of India notifications from every ministry, via eGazette.

eGazette (egazette.gov.in, Department of Publication) publishes every central
gazette: daily Extraordinary issues and the Weekly ones. Its "Search by publish
date" form lists each gazette with ministry, department, office, subject,
Extraordinary/Weekly, part & section, issue and publish dates and gazette ID,
and every PDF sits at WriteReadData/<year>/<number>.pdf.

This walks the site as a visitor does (home page, search menu, publish-date
search; ASP.NET keeps state in the page and a session cookie), reads every
results page for the last few days, and merges the gazettes into
site/data/notifications.json next to the ministry-page items, so they share the
Notifications page, its filters and the Developments panels.

Polite: one request every 1.5 s, once a day. Standard library only.

Usage: fetch_egazette.py [--days N] [--debug]
  --days N   publish dates to cover, counting back from today (default 4;
             30 on the first run, when no eGazette items are stored yet)
  --debug    print the search form and results structure (for diagnosis)
"""
import datetime as dt
import hashlib
import html
import json
import os
import re
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fetch_news as fn  # noqa: E402  (sector keywords)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "site", "data", "notifications.json")
CFG = json.load(open(os.path.join(ROOT, "config", "notifications.json"), encoding="utf8"))
BASE = "https://egazette.gov.in/"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"
PAUSE = 1.5
MAX_PAGES = 80
LABEL = "eGazette (all ministries)"
DEBUG = "--debug" in sys.argv
ID_RX = re.compile(r"CG-[A-Z]{2}-([EW])-(\d{2})(\d{2})(\d{4})-(\d+)")
MINOR_RX = re.compile(CFG["minor_patterns"], re.I)
MAJOR_RX = re.compile(CFG["major_patterns"], re.I)
# Routine kinds of gazette that aren't policy: land acquisition for railways and
# highways, election schedules, office language rules, name changes and so on.
ROUTINE_RX = re.compile(r"acquisition of (?:the )?land|land acquisition|acquire (?:the )?land|section 20 ?\(?[a-f]\)?|"
                        r"section 3 ?\(?[a-d]\)? of the national highways|competent authority for land|\bcala\b|"
                        r"official language|rule 10 of the official|bye[- ]?election|returning officer|change of name|"
                        r"corrigendum|republication|summons|arbitrator|master plan|level crossing|"
                        r"road (?:over|under) bridge|\b(?:rob|rub)s?\b|special railway project|doubling|new (?:broad gauge )?line|"
                        r"right of user|pipelines \(acquisition|\bappt\b", re.I)
# Most railway gazettes are steps in acquiring land (Railways Act sections 7A, 20A-20F),
# often with cryptic titles; only rules, fares and policy count as major.
RAILWAY_POLICY_RX = re.compile(r"\brules?\b|amendment|tariff|\bfares?\b|policy|regulations?|freight rate", re.I)
# Highway land: the Ministry of Road Transport's "notification under Section 3A/3D"
# are steps of acquiring land under the National Highways Act.
HIGHWAY_LAND_RX = re.compile(r"section 3 ?\(?[a-j]\)?\b", re.I)
MINISTRY_SECTORS = [
    (r"petroleum|power|new and renewable|coal|atomic energy", ["energy"]),
    (r"pharmaceutical|health|ayush", ["pharma"]),
    (r"chemicals and fertili[sz]ers", ["chemicals"]),
    (r"textiles", ["textiles"]),
    (r"shipping|ports|civil aviation|railways|road transport", ["logistics"]),
    (r"electronics and information technology", ["electronics", "tech"]),
    (r"telecommunications|telecom regulatory|communications|information and broadcasting", ["tech"]),
    (r"heavy industries", ["auto"]),
    (r"finance|reserve bank|securities and exchange|insurance regulatory|pension fund", ["finance"]),
    (r"commerce|statistics|niti", ["macro"]),
]


def log(*a):
    print(*a, flush=True)


def clean(s):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


# ---------- connection: complete the site's certificate chain ----------
def context():
    """eGazette sends only its own certificate, not the intermediates. Fetch the
    missing ones from the issuer addresses in the certificates themselves (as
    browsers do) and add them to the normal trust store; verification stays on."""
    ctx = ssl.create_default_context()
    try:
        urllib.request.urlopen(urllib.request.Request(BASE, headers={"User-Agent": UA}), timeout=30, context=ctx).read(64)
        return ctx
    except OSError as exc:
        if not isinstance(getattr(exc, "reason", exc), ssl.SSLError):
            raise
    peek = ssl.create_default_context()
    peek.check_hostname = False
    peek.verify_mode = ssl.CERT_NONE   # only to read the certificate's issuer address; nothing is sent
    with socket.create_connection(("egazette.gov.in", 443), timeout=30) as s:
        with peek.wrap_socket(s, server_hostname="egazette.gov.in") as t:
            cert = t.getpeercert(binary_form=True)
    pems, seen = [], set()
    for _ in range(4):
        m = re.search(rb"http://[a-z0-9]+\.i\.lencr\.org/", cert)
        if not m or m.group(0) in seen:
            break
        seen.add(m.group(0))
        cert = urllib.request.urlopen(m.group(0).decode(), timeout=30).read()
        if cert.startswith(b"-----BEGIN"):
            cert = ssl.PEM_cert_to_DER_cert(cert.decode())
        pems.append(ssl.DER_cert_to_PEM_cert(cert))
        ctx = ssl.create_default_context()
        ctx.load_verify_locations(cadata="".join(pems))
        try:
            urllib.request.urlopen(urllib.request.Request(BASE, headers={"User-Agent": UA}), timeout=30, context=ctx).read(64)
            return ctx
        except OSError:
            continue
    raise RuntimeError("could not complete eGazette's certificate chain")


class Site:
    def __init__(self):
        self.opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=context()),
                                                  urllib.request.HTTPCookieProcessor())
        self.opener.addheaders = [("User-Agent", UA), ("Accept", "text/html,*/*")]
        self.url = None

    def go(self, url, data=None):
        time.sleep(PAUSE)
        req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode() if data is not None else None)
        if self.url:
            req.add_header("Referer", self.url)
        r = self.opener.open(req, timeout=90)
        body = r.read().decode("utf8", "ignore")
        self.url = r.geturl()
        if "error.aspx" in self.url.lower():
            raise RuntimeError("eGazette sent its error page for " + url)
        return body


def form_state(body):
    """Hidden ASP.NET fields and filled-in text boxes, sent back with a postback
    (the server re-checks the date boxes on every page turn)."""
    out = {}
    for tag in re.findall(r"<input[^>]+>", body, re.I):
        n = re.search(r'name="([^"]+)"', tag)
        t = re.search(r'type="([^"]+)"', tag, re.I)
        v = re.search(r'value="([^"]*)"', tag)
        if n and t and t.group(1).lower() in ("hidden", "text"):
            out[n.group(1)] = html.unescape(v.group(1)) if v else ""
    return out


# ---------- parsing the results ----------
def rows_of(body):
    """Each results row: S.No, ministry, department, office, subject, category,
    part & section, issue date, publish date, gazette ID, size."""
    out = []
    for row in re.findall(r"<tr.*?</tr>", body, re.S | re.I):
        cells = [clean(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S | re.I)]
        joined = " ".join(cells)
        m = ID_RX.search(joined)
        if not m or len(cells) < 9:
            continue
        i = next(k for k, c in enumerate(cells) if ID_RX.search(c))
        out.append({"ministry": cells[i - 8] if i >= 8 else "", "dept": cells[i - 7] if i >= 7 else "",
                    "office": cells[i - 6] if i >= 6 else "", "subject": cells[i - 5] if i >= 5 else "",
                    "kind": cells[i - 4] if i >= 4 else "", "part": cells[i - 3] if i >= 3 else "",
                    "issued": cells[i - 2] if i >= 2 else "", "published": cells[i - 1], "gid": m.group(0)})
    return out


def iso(d):
    try:
        return dt.datetime.strptime(d.strip(), "%d-%b-%Y").date().isoformat()
    except ValueError:
        return None


def short_ministry(name):
    n = re.sub(r"\s+", " ", name or "").strip()
    if not n or n.lower().startswith("this gazette may contain"):
        return "Several ministries (Weekly gazette)"
    n = re.sub(r"^Ministry of ", "", n)
    n = re.sub(r"^Department of ", "", n)
    return n.replace(" and ", " & ")


def kind_and_weight(r):
    """Type (as on the Notifications page) and whether it's a major policy item."""
    part, subj = r["part"].lower(), r["subject"]
    weekly = r["kind"].lower().startswith("weekly") or r["ministry"].lower().startswith("this gazette may contain")
    if weekly:
        return "Weekly gazette", False
    if "part ii-section 1" in part or "part ii-section 2" in part:
        typ = "Act / rules"
    elif re.search(r"draft", subj, re.I):
        typ = "Draft / consultation"
    elif re.search(r"quality control", subj, re.I):
        typ = "Quality control order"
    elif "sub-section (i)" in part and "sub-section (ii)" not in part:
        typ = "Act / rules"
    elif "part iii" in part and re.search(r"regulation", subj, re.I):
        typ = "Act / rules"
    else:
        typ = "Gazette notification"
    highway_land = re.search(r"road transport", r["ministry"], re.I) and HIGHWAY_LAND_RX.search(subj)
    railway_land = re.search(r"railways", r["ministry"], re.I) and not RAILWAY_POLICY_RX.search(subj)
    minor = (MINOR_RX.search(subj) or ROUTINE_RX.search(subj) or highway_land or railway_land or "part i-section 2" in part or "part i-section 4" in part
             or "part ii-section 4" in part or "part iv" in part or "sub-section (iii)" in part
             or re.search(r"recruitment rules", subj, re.I))
    major = not minor and (typ in ("Act / rules", "Draft / consultation", "Quality control order")
                           or "part i-section 1" in part or MAJOR_RX.search(subj) or "sub-section (ii)" in part)
    return typ, bool(major)


def to_item(r, today):
    m = ID_RX.search(r["gid"])
    num, year = m.group(5), m.group(4)
    url = BASE + "WriteReadData/%s/%s.pdf" % (year, num)
    typ, major = kind_and_weight(r)
    subject = r["subject"] if not r["subject"].lower().startswith("this gazette may contain") else \
        "Weekly gazette (" + (re.sub(r"-Section\s*", ", s.", re.sub(r"-Sub-Section\s*", "", r["part"]), count=1) or "several ministries") + ")"
    sectors = set(fn.classify(subject, "")) if typ != "Weekly gazette" else set()
    for rx, secs in MINISTRY_SECTORS:
        if re.search(rx, r["ministry"] + " " + r["dept"], re.I):
            sectors |= set(secs)
    dept = r["dept"] if r["dept"] and not r["dept"].lower().startswith(("not applicable", "this gazette")) else ""
    return {"id": hashlib.sha1(url.encode()).hexdigest()[:12], "t": subject, "u": url,
            "d": iso(r["published"]) or today, "dated": bool(iso(r["published"])), "no": r["gid"],
            "m": short_ministry(r["ministry"]), "dept": dept, "part": r["part"], "ty": typ, "maj": major,
            "s": sorted(sectors), "src": LABEL, "seen": today}


# ---------- the search ----------
def search(site, start, end):
    site.go(BASE + "Default.aspx")
    menu = site.go(BASE + "SearchMenu.aspx")
    data = form_state(menu)
    data["btnPublish"] = "Publish Date"
    form = site.go(BASE + "SearchMenu.aspx", data)
    if DEBUG:
        for name in ("txtDateFrom", "txtDateTo"):
            i = form.find(name)
            log("FORM %s: %s" % (name, form[max(0, i - 200):i + 400].replace("\n", " ")[:600]))
        log("FORM scripts mentioning dates:", re.findall(r"[Ff]ormat[\"']?\s*[:=]\s*[\"']([^\"']+)", form)[:5])
    post_url = site.url
    data = form_state(form)
    data.update({"txtDateFrom": start.strftime("%d-%b-%Y"), "txtDateTo": end.strftime("%d-%b-%Y"),
                 "ImgSubmit.x": "20", "ImgSubmit.y": "10"})
    page = site.go(post_url, data)
    results, pages = [], 0
    while True:
        pages += 1
        got = rows_of(page)
        if DEBUG and pages == 1:
            log("RESULTS url:", site.url, "rows on page 1:", len(got))
            log("RESULTS totals:", re.findall(r"Total[^<]{0,40}", clean(page))[:3])
            log("RESULTS pager links:", re.findall(r"__doPostBack\('([^']+)','([^']*)'\)", page.replace("&#39;", "'"))[:30])
            i = page.find("Page$")
            log("RESULTS pager html:", page[max(0, i - 300):i + 300].replace("\n", " ") if i >= 0 else "-")
            log("RESULTS inputs:", sorted(set(re.findall(r'<input[^>]+name="([^"]+)"', page)))[:40])
            for g in got[:3]:
                log("RESULTS row:", g)
        new = [g for g in got if g["gid"] not in {x["gid"] for x in results}]
        results += new
        if not new or pages >= MAX_PAGES:
            break
        nxt = next_page(page, pages)
        if not nxt:
            break
        data = form_state(page)
        data.update(nxt)
        if DEBUG:
            log("PAGE", pages + 1, "postback:", nxt, "| fields sent:", sorted(k for k in data if not k.startswith("__VIEWSTATE")))
        page = site.go(site.url, data)
    return results, pages


def next_page(page, current):
    """ASP.NET GridView paging: a postback link for the next page number (or '...')."""
    links = re.findall(r"__doPostBack\('([^']+)','(Page\$[^']+)'\)", page.replace("&#39;", "'"))
    want = "Page$%d" % (current + 1)
    for target, arg in links:
        if arg == want:
            return {"__EVENTTARGET": target, "__EVENTARGUMENT": arg}
    for target, arg in links:
        if arg in ("Page$Next", "Page$Last") or arg == "Page$..." :
            return {"__EVENTTARGET": target, "__EVENTARGUMENT": "Page$Next" if arg != "Page$Last" else want}
    return None


# ---------- merge into notifications.json ----------
def tokens(t):
    return {w for w in re.findall(r"[a-z0-9]{3,}", t.lower())} - {"the", "and", "for", "under", "notification", "gazette", "dated"}


def main():
    days = 4
    if "--days" in sys.argv:
        days = int(sys.argv[sys.argv.index("--days") + 1])
    data = json.load(open(OUT, encoding="utf8")) if os.path.exists(OUT) else {"items": [], "status": {}}
    items = data.get("items", [])
    if not any(r.get("src") == LABEL for r in items) and "--days" not in sys.argv:
        days = 30   # first run: build some history
    today = dt.date.today()
    start = today - dt.timedelta(days=days - 1)
    try:
        site = Site()
        rows, pages = search(site, start, today)
    except Exception as exc:
        log("FAILED eGazette:", exc)
        data.setdefault("status", {})[LABEL] = {"ok": False, "items": 0, "ministry": "All ministries", "url": BASE, "error": str(exc)[:200]}
        if not DEBUG:
            json.dump(data, open(OUT, "w", encoding="utf8"), ensure_ascii=False, separators=(",", ":"))
        return 0
    found = [to_item(r, today.isoformat()) for r in rows]
    by_url = {r["u"]: r for r in items}
    # A ministry page may list the same notification with its own PDF copy; skip the
    # eGazette copy when the titles largely match within a week of each other.
    others = [r for r in items if r.get("src") != LABEL]
    added = dup = 0
    for g in found:
        if g["u"] in by_url:
            g["seen"] = by_url[g["u"]].get("seen") or g["seen"]
            by_url[g["u"]].update(g)
            continue
        gt = tokens(g["t"])
        clash = any(gt and len(gt & tokens(o["t"])) / len(gt | tokens(o["t"])) >= 0.6
                    and abs((dt.date.fromisoformat(o["d"]) - dt.date.fromisoformat(g["d"])).days) <= 7
                    for o in others if o.get("d"))
        if clash:
            dup += 1
            continue
        items.append(g); by_url[g["u"]] = g; added += 1
    items.sort(key=lambda r: (r.get("d") or "", r["t"]), reverse=True)
    data["items"] = items
    data.setdefault("status", {})[LABEL] = {"ok": bool(rows), "items": len(rows), "ministry": "All ministries", "url": BASE,
                                            **({} if rows else {"error": "no gazettes found for these dates"})}
    log("eGazette: %d gazettes over %d days (%d pages), %d new, %d already listed by a ministry page; %d major" % (
        len(rows), days, pages, added, dup, sum(1 for g in found if g["maj"])))
    if DEBUG:
        import collections
        log("by ministry:", collections.Counter(g["m"] for g in found).most_common(15))
        log("by type:", collections.Counter((g["ty"], g["maj"]) for g in found).most_common())
        for g in found:
            log("  ", g["d"], "|", g["m"][:28], "|", g["ty"], "|", "MAJ" if g["maj"] else "min", "|", g["t"][:90])
    json.dump(data, open(OUT, "w", encoding="utf8"), ensure_ascii=False, separators=(",", ":"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
