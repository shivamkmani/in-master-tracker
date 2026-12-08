#!/usr/bin/env python3
"""One-off check of eGazette (egazette.gov.in) from GitHub's servers, before
building a daily fetcher. Reports, for its main pages: whether they load,
robots.txt, whether listings need form postbacks or a CAPTCHA, and what a
gazette entry looks like. Polite: about 15 requests, 1.5 s apart.

The site serves an incomplete certificate chain (no intermediate), so the
missing Let's Encrypt intermediate is fetched from the address in the site's
own certificate (its Authority Information Access field) and added to the
normal trust store. Verification stays fully on.
"""
import html
import re
import socket
import ssl
import sys
import time
import urllib.parse
import urllib.request

BASE = "https://egazette.gov.in/"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"
PAUSE = 1.5
OUT = []


def log(*a):
    line = " ".join(str(x) for x in a)
    print(line, flush=True)
    OUT.append(line)


def clean(s):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def context():
    ctx = ssl.create_default_context()
    try:
        urllib.request.urlopen(urllib.request.Request(BASE, headers={"User-Agent": UA}), timeout=30, context=ctx).read(100)
        log("TLS: verifies with the default trust store")
        return ctx
    except OSError as exc:
        reason = getattr(exc, "reason", exc)
        if not isinstance(reason, ssl.SSLError):
            log("Connection error:", exc)
            raise
        log("TLS: default verification failed (expected, missing intermediate):", reason)
    # Read the leaf certificate without verifying, only to find its issuer URL.
    raw = ssl.create_default_context()
    raw.check_hostname = False
    raw.verify_mode = ssl.CERT_NONE
    with socket.create_connection(("egazette.gov.in", 443), timeout=30) as s:
        with raw.wrap_socket(s, server_hostname="egazette.gov.in") as t:
            der = t.getpeercert(binary_form=True)
    # Follow issuer links up the chain (leaf -> intermediate -> any cross-signed
    # certificate) until the normal trust store can verify the site.
    pems, seen = [], set()
    cert = der
    for _ in range(4):
        m = re.search(rb"http://[A-Za-z0-9./-]+\.(?:lencr\.org|letsencrypt\.org)[A-Za-z0-9./-]*", cert)
        if not m or m.group(0) in seen:
            break
        url = m.group(0).decode(); seen.add(m.group(0))
        cert = urllib.request.urlopen(url, timeout=30).read()
        if cert.startswith(b"-----BEGIN"):
            cert = ssl.PEM_cert_to_DER_cert(cert.decode())
        pems.append(ssl.DER_cert_to_PEM_cert(cert))
        log("TLS: fetched issuer certificate from", url, len(cert), "bytes")
        ctx = ssl.create_default_context()
        ctx.load_verify_locations(cadata="".join(pems))
        try:
            urllib.request.urlopen(urllib.request.Request(BASE, headers={"User-Agent": UA}), timeout=30, context=ctx).read(100)
            log("TLS: verifies with", len(pems), "added certificate(s)")
            return ctx
        except OSError as exc:
            log("TLS: still failing:", repr(getattr(exc, "reason", exc)))
    raise RuntimeError("could not complete the certificate chain")
    return ctx


def get(opener, url):
    time.sleep(PAUSE)
    try:
        r = opener.open(url, timeout=60)
        body = r.read().decode("utf8", "ignore")
        return r.status, r.geturl(), body
    except urllib.error.HTTPError as exc:
        return exc.code, url, exc.read().decode("utf8", "ignore")
    except OSError as exc:
        return None, url, repr(exc)


def describe(name, status, final, body):
    log("\n=== %s  status=%s  final=%s  bytes=%d" % (name, status, final, len(body)))
    if not status or status >= 400:
        log("  body:", (clean(body) or body)[:300])
        return
    t = re.search(r"<title[^>]*>(.*?)</title>", body, re.S | re.I)
    log("  title:", clean(t.group(1)) if t else "-")
    log("  viewstate:", "__VIEWSTATE" in body, "| captcha mentions:", len(re.findall(r"captcha", body, re.I)),
        "| forms:", len(re.findall(r"<form", body, re.I)))
    names = sorted(set(re.findall(r'<(?:input|select)[^>]+name="([^"]+)"', body, re.I)))
    log("  form fields:", [n for n in names if not n.startswith("__")][:40])
    ids = sorted(set(re.findall(r"CG-[A-Z]{2}-[EW]-\d{8}-\d+", body)))
    log("  gazette IDs seen:", len(ids), ids[:5])
    pdfs = sorted(set(re.findall(r'href="([^"]+\.pdf)"', body, re.I)))
    log("  pdf links:", len(pdfs), pdfs[:5])
    rows = re.findall(r"<tr.*?</tr>", body, re.S | re.I)
    log("  table rows:", len(rows))
    for r in rows[:6]:
        log("   row:", clean(r)[:220])


def main():
    try:
        ctx = context()
    except Exception as exc:
        log("STOP: could not connect:", exc)
        return finish()
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx), urllib.request.HTTPCookieProcessor())
    opener.addheaders = [("User-Agent", UA), ("Accept", "text/html,*/*")]
    s, f, b = get(opener, BASE + "robots.txt")
    log("\n=== robots.txt status=%s" % s)
    log(b[:800] if s == 200 else b[:300])
    s, f, home = get(opener, BASE)
    describe("home", s, f, home)
    if not s or s >= 400:
        return finish()
    links = []
    for href, text in re.findall(r'<a[^>]+href="([^"#]+)"[^>]*>(.*?)</a>', home, re.S | re.I):
        label = clean(text)
        u = urllib.parse.urljoin(f, html.unescape(href))
        if "egazette.gov.in" in u and u not in [x[0] for x in links]:
            links.append((u, label))
    log("\n=== home links (%d):" % len(links))
    for u, label in links[:80]:
        log("  ", label[:50], "->", u)
    want = re.compile(r"recent|latest|extra|weekly|search|gazette|today|ministry|department|archive", re.I)
    picks = [(u, l) for u, l in links if want.search(l + " " + u) and not u.lower().endswith(".pdf")][:10]
    for u, label in picks:
        s, f2, b = get(opener, u)
        describe(label[:40] or u, s, f2, b)
    finish()


def finish():
    with open("egazette-report.txt", "w", encoding="utf8") as fh:
        fh.write("\n".join(OUT) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
