#!/usr/bin/env python3
"""Third one-off eGazette check: parse the five Recent Uploads lists into columns,
test whether gazette PDFs sit at a predictable address, and open the search-by-
publish-date form. About a dozen requests, 1.5 s apart."""
import html
import re
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, "pipeline")
import probe_egazette as p1  # noqa: E402
import probe_egazette2 as p2  # noqa: E402

BASE, log, clean = p1.BASE, p1.log, p1.clean


def table_rows(body):
    out = []
    for row in re.findall(r"<tr.*?</tr>", body, re.S | re.I):
        cells = [clean(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S | re.I)]
        if len(cells) >= 8 and re.search(r"CG-[A-Z]{2}-[EW]-\d{8}-\d+", " ".join(cells)):
            out.append(cells)
    return out


def main():
    ctx = p1.context()
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx), urllib.request.HTTPCookieProcessor())
    opener.addheaders = [("User-Agent", p1.UA), ("Accept", "text/html,application/pdf,*/*")]

    def go(url, data=None, referer=None, head=False):
        time.sleep(p1.PAUSE)
        req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode() if data else None)
        if referer:
            req.add_header("Referer", referer)
        if head:
            req.add_header("Range", "bytes=0-1023")
        try:
            r = opener.open(req, timeout=60)
            ctype = r.headers.get("Content-Type", "")
            raw = r.read()
            return r.status, r.geturl(), ctype, (raw.decode("utf8", "ignore") if "html" in ctype or "text" in ctype else raw[:8])
        except urllib.error.HTTPError as exc:
            return exc.code, url, "", ""
        except OSError as exc:
            return None, url, "", repr(exc)

    home = go(BASE + "Default.aspx")
    ids = sorted(set(re.findall(r"CG-[A-Z]{2}-[EW]-\d{8}-(\d+)", home[3])))
    names = {1: "Bills & Acts", 2: "Election", 3: "Land Acquisition", 4: "Delhi Master Plan", 5: "Recruitment Rules"}
    for c, label in names.items():
        r = go(BASE + "RecentUploads.aspx?Category=%d" % c, referer=BASE + "Default.aspx")
        rows = table_rows(r[3]) if isinstance(r[3], str) else []
        total = re.search(r"Total No\. of Gazettes\s*:\s*(\d+)", clean(r[3]) if isinstance(r[3], str) else "")
        dates = sorted({x[-3] for x in rows if len(x) >= 3})
        log("\n=== Recent uploads: %s  status=%s  rows parsed=%d  total=%s  publish dates %s .. %s" % (
            label, r[0], len(rows), total.group(1) if total else "?", dates[0] if dates else "-", dates[-1] if dates else "-"))
        for x in rows[:4]:
            log("   ", " | ".join(x)[:300])
        cats = {}
        for x in rows:
            cats[x[5] if len(x) > 5 else "?"] = cats.get(x[5] if len(x) > 5 else "?", 0) + 1
        log("   category column counts:", cats)
        sections = {}
        for x in rows:
            sections[x[6] if len(x) > 6 else "?"] = sections.get(x[6] if len(x) > 6 else "?", 0) + 1
        log("   part & section counts:", dict(sorted(sections.items(), key=lambda kv: -kv[1])[:8]))

    # Predictable PDF address? Try the common WriteReadData pattern for a home-page ID.
    for n in ids[:2]:
        for path in ("WriteReadData/2026/%s.pdf" % n, "WriteReadData/2026/%s.PDF" % n):
            r = go(BASE + path, head=True)
            log("\n=== PDF guess", path, "status=%s type=%s starts=%r" % (r[0], r[2], r[3][:5] if isinstance(r[3], bytes) else r[3][:40]))

    # Search by publish date, reached through the search menu.
    s = go(BASE + "SearchMenu.aspx", referer=BASE + "Default.aspx")
    f = {k: v for k, v in p2.fields(s[3]).items() if k.startswith("__")}
    f["btnPublish"] = "Publish Date"
    r = go(BASE + "SearchMenu.aspx", data=f, referer=BASE + "SearchMenu.aspx")
    p2.show("search by publish date (form)", r)
    p1.finish()


if __name__ == "__main__":
    main()
