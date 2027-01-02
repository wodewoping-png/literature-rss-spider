#!/usr/bin/env python3
"""Verify Nature journal RSS coverage against Nature's own article-listing pages.

The website listing is an independent discovery channel. Crossref supplies
structured metadata after a DOI is discovered on the publisher website; it is
not used as a substitute for the website check.
"""
from __future__ import annotations

import argparse
import csv
import html
import os
import re
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests

try:
    from scripts.check_nature_sustainability import (
        DEFAULT_FIELDS, clean_text, date_range, load_observed_keys,
        normalize_doi, record_key, repair_daily_file, write_github_outputs,
    )
except ModuleNotFoundError:
    from check_nature_sustainability import (
        DEFAULT_FIELDS, clean_text, date_range, load_observed_keys,
        normalize_doi, record_key, repair_daily_file, write_github_outputs,
    )

BASE = "https://www.nature.com"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; literature-rss-spider/1.0; +https://github.com/)",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}
CROSSREF_HEADERS = {"User-Agent": "literature-rss-spider/1.0 (mailto:literature-bot@example.org)"}
DROP = ("editorial", "masthead", "issue information", "publication information",
        "information for authors", "society information", "table of contents", "cover")
# Nature RSS slugs are also the publisher's journal URL slugs, except these aliases.
SLUG_ALIASES = {"nnano": "nnano", "natchemeng": "natchemeng", "ncomms": "ncomms"}


class ArticleLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = set()

    def handle_starttag(self, tag, attrs):
        if tag.lower() != "a":
            return
        href = dict(attrs).get("href", "")
        match = re.search(r"/articles/([^/?#\"'<>]+)", href, re.I)
        if not match:
            return
        article_id = match.group(1)
        doi = normalize_doi(article_id)
        if not doi and re.fullmatch(r"s[0-9a-z-]+", article_id, re.I):
            doi = normalize_doi("10.1038/" + article_id)
        if doi.startswith("10.1038/"):
            self.links.add(doi)


class MetaTags(HTMLParser):
    def __init__(self):
        super().__init__()
        self.meta = {}

    def handle_starttag(self, tag, attrs):
        if tag.lower() != "meta":
            return
        values = {k.lower(): v for k, v in attrs}
        key = (values.get("name") or values.get("property") or "").lower()
        value = values.get("content") or ""
        if key and value:
            self.meta[key] = html.unescape(value).strip()


def request(url, params=None, headers=None):
    last = ""
    for attempt in range(1, 4):
        try:
            response = requests.get(url, params=params, headers=headers or HEADERS, timeout=35)
            response.raise_for_status()
            return response
        except Exception as exc:
            last = str(exc)
            if attempt < 3:
                time.sleep(attempt * 2)
    raise RuntimeError(f"GET failed after 3 attempts: {url}: {last}")


def direct_nature_feeds(feed_list: Path):
    feeds = []
    for line in feed_list.read_text(encoding="utf-8").splitlines():
        url = line.strip()
        parts = urlsplit(url)
        if parts.netloc.lower() not in {"nature.com", "www.nature.com"}:
            continue
        if parts.path.endswith(".rss") and re.fullmatch(r"/[^/]+\.rss", parts.path):
            slug = parts.path.rsplit("/", 1)[-1][:-4]
            feeds.append((slug, url))
        elif "/subjects/" in parts.path and parts.path.endswith("/ncomms.rss"):
            feeds.append(("ncomms", url))
    # One website listing per unique journal; four subject RSS feeds map to ncomms.
    unique = {}
    for slug, feed in feeds:
        unique.setdefault(slug, feed)
    return sorted(unique.items())


def website_dois(slug: str, start: date, end: date):
    found = set()
    month = date(start.year, start.month, 1)
    while month <= end:
        url = f"{BASE}/{slug}/articles"
        params = {"type": "article", "year": month.year, "month": month.month}
        page_seen = set()
        for page_no in range(1, 6):
            page_params = dict(params, page=page_no)
            response = request(url, page_params)
            parser = ArticleLinks()
            parser.feed(response.text)
            new = parser.links - page_seen
            page_seen.update(parser.links)
            found.update(parser.links)
            if not new or len(parser.links) < 10:
                break
        month = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
    return found


def crossref_record(doi: str, journal_slug: str):
    response = request(f"https://api.crossref.org/works/{doi}", params=None, headers=CROSSREF_HEADERS)
    message = response.json().get("message", {})
    title_value = message.get("title") or []
    title = clean_text(title_value[0] if isinstance(title_value, list) and title_value else title_value)
    container = message.get("container-title") or []
    source = clean_text(container[0] if isinstance(container, list) and container else container)
    date_value = None
    for field in ("published-online", "published-print", "issued"):
        parts = (message.get(field) or {}).get("date-parts") or []
        if parts and parts[0]:
            p = parts[0]
            try:
                date_value = date(int(p[0]), int(p[1]) if len(p) > 1 else 1,
                                  int(p[2]) if len(p) > 2 else 1)
                break
            except (TypeError, ValueError):
                pass
    if not title or not date_value:
        # Publisher article page is the final source for its displayed citation metadata.
        page = request(f"{BASE}/{journal_slug}/articles/{doi}")
        parser = MetaTags()
        parser.feed(page.text)
        title = title or clean_text(parser.meta.get("citation_title", ""))
        raw_date = parser.meta.get("citation_publication_date") or parser.meta.get("dc.date")
        if raw_date:
            for fmt in ("%Y/%m/%d", "%Y-%m-%d", "%Y-%m"):
                try:
                    date_value = datetime.strptime(raw_date[:10], fmt).date()
                    break
                except ValueError:
                    pass
    if not title or not date_value:
        raise RuntimeError(f"Missing title/publication date for website DOI {doi}")
    if any(word in title.casefold() for word in DROP):
        return None
    return {
        "title": title,
        "link": f"{BASE}/{journal_slug}/articles/{doi}",
        "source": source or journal_slug,
        "published_str": date_value.isoformat(),
        "pub_date": date_value.isoformat() + " 00:00:00+00:00",
        "doi": doi,
        "last_author": "",
        "abstract": clean_text(message.get("abstract", "")),
        "abstract_source": "crossref" if message.get("abstract") else "",
        "must_have_abstract": "0",
    }, date_value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--feed-list", type=Path, default=Path("feeds1211.txt"))
    parser.add_argument("--output-dir", type=Path, default=Path("output"))
    parser.add_argument("--start-date", type=lambda x: date.fromisoformat(x), required=True)
    parser.add_argument("--end-date", type=lambda x: date.fromisoformat(x), required=True)
    parser.add_argument("--repair-date", type=lambda x: date.fromisoformat(x))
    parser.add_argument("--github-output", type=Path)
    parser.add_argument("--fail-on-missing", action="store_true")
    args = parser.parse_args()
    if args.start_date > args.end_date:
        parser.error("--start-date must be <= --end-date")

    github_output = args.github_output or (Path(os.environ["GITHUB_OUTPUT"]) if os.getenv("GITHUB_OUTPUT") else None)
    try:
        feeds = direct_nature_feeds(args.feed_list)
        if not feeds:
            raise RuntimeError("No direct Nature journal feeds found")
        expected = {}
        journal_counts = Counter()
        website_errors = []
        for slug, _feed in feeds:
            try:
                dois = website_dois(slug, args.start_date, args.end_date)
                for doi in sorted(dois):
                    try:
                        result = crossref_record(doi, slug)
                        if not result:
                            continue
                        item, pub_date = result
                        if args.start_date <= pub_date <= args.end_date:
                            key = record_key(item["doi"], item["link"])
                            expected[key] = item
                            journal_counts[item["source"]] += 1
                    except Exception as exc:
                        website_errors.append(f"{slug}/{doi}: {exc}")
            except Exception as exc:
                website_errors.append(f"{slug} website listing: {exc}")
        if website_errors:
            raise RuntimeError("Website verification incomplete: " + " | ".join(website_errors[:12]))

        observed_days = date_range(args.end_date, (args.end_date - args.start_date).days + 1)
        observed_days.append(args.end_date + timedelta(days=1))
        observed = load_observed_keys(args.output_dir, observed_days)
        missing = {key: item for key, item in expected.items() if key not in observed}
        initial_missing = len(missing)
        added = 0
        if args.repair_date and missing:
            target = args.output_dir / f"news_with_abstract_{args.repair_date.isoformat()}.csv"
            added = repair_daily_file(target, missing)
            observed = load_observed_keys(args.output_dir, observed_days)
            missing = {key: item for key, item in expected.items() if key not in observed}

        missing_counts = Counter(item["source"] for item in missing.values())
        values = {
            "website_checked_journals": len(feeds),
            "website_expected_count": len(expected),
            "website_initial_missing_count": initial_missing,
            "website_repaired_count": added,
            "website_missing_count": len(missing),
            "website_missing_dois": " ".join(x["doi"] for x in missing.values()),
            "website_missing_journals": "; ".join(f"{k}={v}" for k, v in sorted(missing_counts.items())),
            "website_error": "",
        }
        print(f"Nature website coverage {args.start_date}..{args.end_date}: journals={len(feeds)} expected={len(expected)} initially_missing={initial_missing} repaired={added} remaining={len(missing)}")
        for item in missing.values():
            print(f"WEBSITE_MISSING {item['source']} {item['doi']} {item['title']}")
        if github_output:
            write_github_outputs(github_output, values)
        return 1 if args.fail_on_missing and missing else 0
    except Exception as exc:
        message = f"{type(exc).__name__}: {exc}"
        print(f"Nature website verification failed: {message}")
        if github_output:
            write_github_outputs(github_output, {
                "website_checked_journals": 0, "website_expected_count": 0,
                "website_initial_missing_count": 0, "website_repaired_count": 0,
                "website_missing_count": 1, "website_missing_dois": "website-check-failed",
                "website_missing_journals": "website-check-failed", "website_error": message,
            })
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
