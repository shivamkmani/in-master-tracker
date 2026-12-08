#!/usr/bin/env python3
"""Second one-off eGazette check: read the home page's latest-gazette entries in
full, see what a download button returns, and open the search pages by moving
through the site as a visitor does (same session, coming from its own pages).
About a dozen requests, 1.5 s apart."""
import html
import re
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, "pipeline")
import probe_egazette as p1  # noqa: E402  (certificate handling and logging)

BASE = p1.BASE
log, clean = p1.log, p1.clean


def fields(body):
    out = {}
    for tag in re.findall(r"<input[^>]+>", body, re.I):
        n = re.search(r'name="([^"]+)"', tag)
        v = re.search(r'value="([^"]*)"', tag)
        t = re.search(r'type="([^"]+)"', tag, re.I)
        if n and (not t or t.group(1).lower() in ("hidden", "text")):
            out[n.group(1)] = html.unescape(v.group(1)) if v else ""
    return out


def selects(body):
    res = {}
    for name, inner in re.findall(r'<select[^>]+name="([^"]+)"[^>]*>(.*?)</select>', body, re.S | re.I):
        opts = [(html.unescape(v), clean(t)) for v, t in re.findall(r'<option[^>]*value="([^"]*)"[^>]*>(.*?)</option>', inner, re.S | re.I)]
        res[name] = opts
    return res


def show(name, r):
    status, final, ctype, body = r
    log("\n=== %s  status=%s  final=%s  type=%s  bytes=%d" % (name, status, final, ctype, len(body)))
    if "html" not in (ctype or "") and body:
        log("  (not html)", body[:120] if isinstance(body, str) else "")
        return
    log("  viewstate:", "__VIEWSTATE" in body, "| captcha mentions:", len(re.findall(r"captcha", body, re.I)))
    links = sorted(set(u for u in re.findall(r'href="([^"#]+\.aspx[^"]*)"', body, re.I)))
    log("  aspx links:", links[:40])
    for n, opts in selects(body).items():
        log("  select", n, len(opts), "options:", [t for _, t in opts][:25])
    names = [n for n in fields(body) if not n.startswith("__")]
    log("  inputs:", names[:30])
    buttons = sorted(set(re.findall(r'<input[^>]+type="(?:submit|image|button)"[^>]+name="([^"]+)"', body, re.I)))
    log("  buttons:", buttons[:30])
    for row in re.findall(r"<tr.*?</tr>", body, re.S | re.I)[:12]:
        t = clean(row)
        if t:
            log("   row:", t[:240])


def main():
    ctx = p1.context()
    jar = urllib.request.HTTPCookieProcessor()
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx), jar)
    opener.addheaders = [("User-Agent", p1.UA), ("Accept", "text/html,application/pdf,*/*")]

    def go(url, data=None, referer=None):
        time.sleep(p1.PAUSE)
        req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode() if data else None)
        if referer:
            req.add_header("Referer", referer)
        try:
            r = opener.open(req, timeout=60)
            ctype = r.headers.get("Content-Type", "")
            raw = r.read()
            body = raw.decode("utf8", "ignore") if "html" in ctype or "text" in ctype else ("<%d bytes binary>" % len(raw))
            return r.status, r.geturl(), ctype, body
        except urllib.error.HTTPError as exc:
            return exc.code, url, "", exc.read().decode("utf8", "ignore")[:300]
        except OSError as exc:
            return None, url, "", repr(exc)

    home = go(BASE + "Default.aspx")
    body = home[3]
    log("=== home entries around each gazette ID")
    for gid in sorted(set(re.findall(r"CG-[A-Z]{2}-[EW]-\d{8}-\d+", body))):
        i = body.find(gid)
        log("  ", gid, "|", clean(body[max(0, i - 1500):i + 600])[-500:])

    # What does the first Extraordinary download button do?
    f = fields(body)
    btn = "rpt_Extra$ctl01$ImgDownLoadE"
    data = {k: v for k, v in f.items() if k.startswith("__")}
    data.update({btn + ".x": "10", btn + ".y": "10"})
    show("download button postback", go(BASE + "Default.aspx", data, referer=BASE + "Default.aspx"))

    # Search, reached from the home page.
    s = go(BASE + "SearchMenu.aspx", referer=BASE + "Default.aspx")
    show("Search menu (from home)", s)
    nxt = [u for u in re.findall(r'href="([^"#]+\.aspx[^"]*)"', s[3], re.I) if re.search(r"search|extra|ministry|date|week|recent", u, re.I)]
    seen = set()
    for u in nxt:
        full = urllib.parse.urljoin(s[1], html.unescape(u))
        if full in seen or len(seen) >= 6:
            continue
        seen.add(full)
        show(u, go(full, referer=s[1]))
    # Recent uploads, reached from the home page this time.
    show("Recent uploads: Bills & Acts (from home)", go(BASE + "RecentUploads.aspx?Category=1", referer=BASE + "Default.aspx"))
    p1.finish()


if __name__ == "__main__":
    main()
