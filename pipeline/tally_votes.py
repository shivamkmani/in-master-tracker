#!/usr/bin/env python3
"""Tally colleagues' importance votes into site/data/votes.json.

Votes are comments on one locked GitHub issue ("India Dashboard votes"),
posted by the site through fine-grained tokens that act as the repo owner and
can only use Issues on this repo. Each comment's first line is

    vote item=<item id> value=<1|0|-1> voter=<token fingerprint>

and, when someone signs in or edits their settings, a profile comment

    voter fp=<token fingerprint> name=<first name> initial=<last-name initial>

The fingerprint is the first 16 hex characters of the token's SHA-256;
site/data/voters.json lists the fingerprints allowed to vote. Only comments by
the repo owner's account count, so other GitHub users can't vote, and only
listed fingerprints count. Each person's latest vote on an item wins (0
withdraws it), and their latest profile gives their display name: first name,
plus the last initial when two voters share a first name. Full last names
never leave the voter's browser.

Creates and locks the issue on the first run. Writes
{issue, updated, names: {fp: display name}, items: {item id: {fp: [vote, time]}}}. Standard library only;
needs GITHUB_TOKEN (issues: write) and GITHUB_REPOSITORY, as in GitHub Actions.
"""
import datetime as dt
import json
import os
import re
import sys
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "site", "data", "votes.json")
VOTERS = os.path.join(ROOT, "site", "data", "voters.json")
TITLE = "India Dashboard votes"
LABEL = "votes"
API = "https://api.github.com"
VOTE_RX = re.compile(r"^vote item=([0-9a-f]{6,16}) value=(-1|0|1) voter=([0-9a-f]{16})\b")
PROFILE_RX = re.compile(r"^voter fp=([0-9a-f]{16}) name=([^\n]{1,40}?) initial=([^\s]?)\s*(?:\n|$)")


def clean_name(n):
    n = re.sub(r"[^\w .'-]", "", n, flags=re.UNICODE).strip()
    return n[:30] or "Voter"


def display_names(profiles, labels):
    """First names, with the last initial added where two voters share one."""
    first = {fp: clean_name(p[0]) for fp, p in profiles.items()}
    for fp, label in labels.items():
        first.setdefault(fp, clean_name(label.split()[0]) if label else "Voter")
    counts = {}
    for n in first.values():
        counts[n.lower()] = counts.get(n.lower(), 0) + 1
    out = {}
    for fp, n in first.items():
        ini = (profiles.get(fp, ("", ""))[1] or "").strip()[:1].upper()
        out[fp] = n + (" " + ini + "." if counts[n.lower()] > 1 and ini else "")
    return out


def call(method, path, token, body=None):
    req = urllib.request.Request(API + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                                          "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "india-dashboard-votes"})
    with urllib.request.urlopen(req, timeout=60) as r:
        raw = r.read()
        return json.loads(raw) if raw else None


def find_or_create_issue(repo, token):
    found = call("GET", "/repos/%s/issues?labels=%s&state=all&per_page=20" % (repo, LABEL), token) or []
    for issue in found:
        if issue.get("title") == TITLE and "pull_request" not in issue:
            return issue["number"]
    issue = call("POST", "/repos/%s/issues" % repo, token, {
        "title": TITLE, "labels": [LABEL],
        "body": "Importance votes from India Dashboard. The site posts one comment per vote; please don't edit or "
                "delete them by hand. The daily update tallies them into site/data/votes.json."})
    n = issue["number"]
    try:   # locked: only people with write access (the owner's tokens) can comment
        call("PUT", "/repos/%s/issues/%d/lock" % (repo, n), token, {"lock_reason": "resolved"})
    except urllib.error.HTTPError as exc:
        print("votes: could not lock the issue:", exc)
    print("votes: created issue #%d" % n)
    return n


def main():
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        print("votes: GITHUB_TOKEN and GITHUB_REPOSITORY are needed; skipping")
        return 0
    owner = repo.split("/")[0].lower()
    labels = {v["fp"]: v.get("name", "") for v in json.load(open(VOTERS, encoding="utf8")).get("voters", [])} if os.path.exists(VOTERS) else {}
    try:
        n = find_or_create_issue(repo, token)
        comments, page = [], 1
        while True:
            batch = call("GET", "/repos/%s/issues/%d/comments?per_page=100&page=%d" % (repo, n, page), token) or []
            comments += batch
            if len(batch) < 100:
                break
            page += 1
    except Exception as exc:
        print("votes: FAILED", exc)
        return 0
    items, profiles, counted, skipped = {}, {}, 0, 0
    for c in comments:   # oldest first, so later votes and profiles replace earlier ones
        if (c.get("user") or {}).get("login", "").lower() != owner:
            continue
        body = (c.get("body") or "").strip()
        pm = PROFILE_RX.match(body)
        if pm and pm.group(1) in labels:
            profiles[pm.group(1)] = (pm.group(2), pm.group(3))
            continue
        m = VOTE_RX.match(body)
        if not m:
            continue
        item, value, fp = m.group(1), int(m.group(2)), m.group(3)
        if fp not in labels:
            skipped += 1
            continue
        votes = items.setdefault(item, {})
        if value:
            votes[fp] = [value, c["created_at"]]
        else:
            votes.pop(fp, None)
        counted += 1
    items = {k: v for k, v in items.items() if v}
    names = display_names(profiles, labels)
    with open(OUT, "w", encoding="utf8") as fh:
        json.dump({"issue": n, "updated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                   "names": names, "items": items},
                  fh, ensure_ascii=False, separators=(",", ":"))
    print("votes: issue #%d, %d vote comments counted, %d from tokens not on the voter list, %d items with votes" % (
        n, counted, skipped, len(items)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
