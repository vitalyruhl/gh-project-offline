# SPDX-License-Identifier: GPL-3.0-only
"""Read one project view through gh and search its private local snapshot."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

from . import db
from .config import parse_project_url

FIELDS = ("sequence", "priority", "effort", "status")
REPO = r"[A-Za-z0-9-]+/[\w.-]+"
MAX_ITEMS = 500


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def get(path, *, pages=False):
    gh = shutil.which("gh")
    require(gh, "GitHub CLI not found")
    args = [gh, "api", "--hostname", "github.com", "--method", "GET", path]
    if pages:
        args += ["--paginate", "--slurp"]
    env = {**os.environ, "GH_PROMPT_DISABLED": "1"}
    env.pop("GH_DEBUG", None)
    response = subprocess.run(
        args, check=True, capture_output=True, timeout=90, env=env, stdin=subprocess.DEVNULL
    )
    return json.loads(response.stdout)


def rows(path, key):
    pages = get(path, pages=True)
    require(pages, "missing response")
    for page in pages:
        entries = page[key] if isinstance(page, dict) else page
        require(isinstance(entries, list), "invalid page")
        yield from entries


def raw(value):
    if isinstance(value, dict):
        return raw(value.get("name", value.get("raw")))
    return value


def repository(content):
    name = (content.get("repository") or {}).get("full_name")
    if not name:
        url = content.get("repository_url") or content.get("url") or content.get("html_url")
        path = urlparse(url or "").path.removeprefix("/repos/")
        name = "/".join(path.strip("/").split("/")[:2])
    require(re.fullmatch(REPO, name) and not name.endswith(("/.", "/..")), "missing repository")
    return name


def scrub(text):
    """Mask common credential formats, not a substitute for private storage."""
    return re.sub(
        r"(?i)(?:\b(?:github_pat_|gh[pousr]_)[\w-]+|\bbearer\s+\S+|"
        r"\b(?:password|token|secret|api[_-]?key)\s*[:=]\s*\S+)",
        "[redacted]", text,
    )


def project_card(item, names, allowed):
    content = item["content"]
    kind = item["content_type"]
    require(kind in ("Issue", "PullRequest", "DraftIssue"), "unsupported content")
    card = {"id": str(int(item["id"])), "type": kind, "comments": []}
    for field in item.get("fields", []):
        key = names.get(str(field["id"]))
        if key:
            value = raw(field.get("value"))
            card[key] = scrub(value) if isinstance(value, str) else value
    if kind != "DraftIssue":
        repo = repository(content)
        require(repo.lower() in allowed, "linked repository outside approved scope")
        number = int(content["number"])
        link = f"repos/{repo}/issues/{number}"
        card["source"] = f"{repo}#{number}"
        if "body" not in content or not isinstance(content.get("comments"), int):
            content = get(link)
            require(content["number"] == number and repository(content).lower() == repo.lower(),
                    "linked issue changed")
        if content["comments"]:
            comments = list(rows(f"{link}/comments?per_page=100", "comments"))
            require(len({c["id"] for c in comments}) == len(comments) == content["comments"],
                    "comments changed during refresh")
            card["comments"] = [scrub(c["body"] or "") for c in comments]
    card.update(title=scrub(content["title"]), body=scrub(content["body"] or ""))
    return card


def fetch(url, project_id, allowed):
    ref = parse_project_url(url)
    require(ref.view_number and re.fullmatch(r"[a-zA-Z0-9-]+", ref.owner), "explicit view required")
    scope = "users" if ref.owner_type == "user" else "orgs"
    base = f"{scope}/{ref.owner}/projectsV2/{ref.project_number}"
    project = get(base)
    require(project["node_id"] == project_id and project["number"] == ref.project_number
            and project["owner"]["login"].lower() == ref.owner.lower(), "wrong project")
    names = {}
    for field in rows(f"{base}/fields?per_page=100", "fields"):
        name = raw(field["name"]).lower()
        if name in FIELDS:
            require(name not in names.values(), "ambiguous field")
            names[str(int(field["id"]))] = name
    require(names, "no supported fields found")
    endpoint = f"{base}/views/{ref.view_number}/items?per_page=100&fields={','.join(names)}"
    cards = {}
    for item in rows(endpoint, "items"):
        key = str(item["id"])
        require(key not in cards and len(cards) < MAX_ITEMS, "duplicate item or oversized view")
        cards[key] = project_card(item, names, allowed)
    return cards


def cache_file(folder, create):
    folder = folder.absolute()
    require(not any((p / ".git").exists() for p in (folder, *folder.parents)),
            "cache must be outside Git")
    if create and not folder.exists():
        require(os.name != "nt" or sys.version_info >= (3, 13), "use Python 3.13 on Windows")
        folder.mkdir(mode=0o700)
    elif create:
        require((folder / "view.sqlite3").is_file(), "choose a fresh private directory")
    require(folder.resolve(strict=True) == folder and folder.is_dir(), "use a real directory")
    if os.name == "posix":
        info = folder.stat()
        require(info.st_uid == os.getuid() and not stat.S_IMODE(info.st_mode) & 0o077,
                "private directory required")
    path = folder / "view.sqlite3"
    require(not path.is_symlink() and (not path.exists() or path.stat().st_nlink == 1),
            "linked cache")
    return path


def refresh(folder, url, project_id, repos):
    allowed = {r.lower() for r in repos}
    scope = json.dumps([url, project_id, sorted(allowed)])
    path = cache_file(folder, True)
    with db.connect(path) as con:
        con.execute("pragma secure_delete=on")
        con.execute("begin immediate")
        previous = db.get_cache_meta(con, "scope")
        require(previous in (None, scope), "use a separate directory for each view and scope")
        cards = fetch(url, project_id, allowed)
        prior = {row[0]: json.loads(row[1]) for row in con.execute(
            "select item_key,item_json from cached_view_items"
        )}
        db.replace_view_items(con, project_key_value=project_id,
                              view_number=parse_project_url(url).view_number,
                              payloads=list(cards.values()))
        db.set_cache_meta(con, "scope", scope)
        stamp = db.utc_now()
        db.set_cache_meta(con, "refreshed", stamp)
    return {"refreshed": stamp, "items": len(cards), "added": len(cards.keys() - prior.keys()),
            "removed": len(prior.keys() - cards.keys()),
            "changed": sum(cards[k] != prior[k] for k in cards.keys() & prior.keys())}


def ordering(card):
    try:
        number = float(card.get("sequence"))
    except (TypeError, ValueError):
        number = math.inf
    return number if math.isfinite(number) else math.inf, card["id"]


def find(args):
    path = cache_file(args.cache, False)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        con.execute("begin")
        stamp = db.get_cache_meta(con, "refreshed")
        age = (datetime.now(UTC) - datetime.fromisoformat(stamp)).total_seconds()
        cards = [json.loads(row[0]) for row in con.execute("select item_json from cached_view_items")]
    hits = []
    for card in sorted(cards, key=ordering):
        if args.item and card["id"] != args.item:
            continue
        if any(getattr(args, k) and str(card.get(k)).casefold() not in
               {v.strip().casefold() for v in getattr(args, k).split(",")} for k in FIELDS):
            continue
        texts = [card["title"], card.pop("body"), *card.pop("comments")]
        match = next((t for t in texts if args.text.casefold() in t.casefold()), None)
        if match is None:
            continue
        card["title"] = card["title"][:160]
        if args.excerpt:
            text = match if args.text else texts[1]
            start = max(0, text.casefold().find(args.text.casefold()) - 40)
            card["excerpt"] = text[start:start + 240]
        hits.append(card)
    return {"refreshed": stamp, "stale": not 0 <= age <= args.max_age * 60,
            "matches": len(hits), "items": hits[:args.limit]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True, help="dedicated private directory")
    commands = parser.add_subparsers(dest="action", required=True)
    sync = commands.add_parser("refresh", help="GET a verified view via GitHub CLI")
    sync.add_argument("url")
    sync.add_argument("--project-id", required=True, help="expected ProjectV2 node ID")
    sync.add_argument("--repo", action="append", default=[], help="approved owner/repo (repeatable)")
    search = commands.add_parser("find", help="offline JSON results")
    search.add_argument("--text", default="")
    search.add_argument("--item")
    search.add_argument("--excerpt", action="store_true")
    for key in FIELDS:
        search.add_argument("--" + key, help="comma-separated exact alternatives")
    search.add_argument("--limit", type=int, default=10)
    search.add_argument("--max-age", type=int, default=60, help="minutes")
    args = parser.parse_args()
    try:
        if args.action == "refresh":
            result = refresh(args.cache, args.url, args.project_id, args.repo)
        else:
            require(1 <= args.limit <= 50 and args.max_age >= 0, "invalid query bounds")
            result = find(args)
    except (ValueError, KeyError, TypeError, AttributeError, OSError, sqlite3.Error,
            subprocess.SubprocessError):
        parser.exit(1, "View unavailable. Check scope, cache, CLI access and response format.\n")
    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    main()
