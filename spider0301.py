# spider_abstract_1216_wiley_recent5_keep_rss.py
# 目标：
# - daily 跑，只抓“昨天+前天”（UTC）做日报（所有源都一样，包括 Wiley）
# - Wiley 日期校验：对进入池的 Wiley 条目（已是昨天/前天RSS）再查 Crossref；没日期再查 PubMed
# - 若校验日期存在且“在最近5天内”：保持 RSS 日期不动（不改时间、不drop）
# - 若校验日期存在但“超过最近5天”：drop（认为 RSS 日期明显标错/条目过旧）
# - 若无法校验日期：保持 RSS 日期不动（不改、不drop）
# - 导出 CSV 只保留 9 列：
# title, link, source, published_str, pub_date, doi, abstract, abstract_source, must_have_abstract

import os
import re
import time
import json
import random
from pathlib import Path
from datetime import date, datetime, timedelta, timezone
from html import unescape
from urllib.parse import urlsplit, urlunsplit
from xml.etree import ElementTree as ET

import feedparser
import pandas as pd
import requests
from playwright.sync_api import sync_playwright

# ================== 配置 ==================

FEED_LIST_FILE = Path("feeds1211.txt")
OUTPUT_DIR = Path("output")
OUTPUT_DIR.mkdir(exist_ok=True)

# 抓“运行基准日的昨天+前天”（UTC）。RUN_DATE 供缺失日报补抓使用；
# 未设置时保持原有行为，使用当前 UTC 日期。
def get_run_date() -> date:
    raw = os.getenv("RUN_DATE", "").strip()
    if not raw:
        return datetime.now(timezone.utc).date()
    try:
        return datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError("RUN_DATE must use YYYY-MM-DD format") from exc


today_utc = get_run_date()
yesterday_utc = today_utc - timedelta(days=1)
day_before_utc = today_utc - timedelta(days=2)
TARGET_DATES = {yesterday_utc, day_before_utc}

# Nature journals sometimes add an article to RSS several days after the
# article's declared online date. A strict yesterday/day-before filter therefore
# loses late-arriving entries permanently. Keep a seven-day window for direct
# Nature journal feeds; downstream aggregation already deduplicates by DOI.
NATURE_SUSTAINABILITY_FEED = "https://www.nature.com/natsustain.rss"
NATURE_JOURNAL_LOOKBACK_DAYS = int(
    os.getenv(
        "NATURE_JOURNAL_LOOKBACK_DAYS",
        os.getenv("NATURE_SUSTAINABILITY_LOOKBACK_DAYS", "7"),
    )
)

# ✅ Wiley 校验：canonical_date 在最近 N 天内，则保持 RSS 日期不动
WILEY_CANONICAL_RECENT_DAYS = 5

# 今日抓取基准时间（UTC 00:00）
TODAY_ANCHOR_DT = datetime(today_utc.year, today_utc.month, today_utc.day, tzinfo=timezone.utc)

# ✅ ScienceDirect 特殊源：pub_date 写“抓取日期的前一天”（UTC 00:00）
SD_ANCHOR_DT = TODAY_ANCHOR_DT - timedelta(days=1)
SD_ANCHOR_DATE = SD_ANCHOR_DT.date()

# 昨天CSV（用于复用&重试）
YESTERDAY_CSV = OUTPUT_DIR / f"news_with_abstract_{yesterday_utc.strftime('%Y-%m-%d')}.csv"
TODAY_CSV = OUTPUT_DIR / f"news_with_abstract_{today_utc.strftime('%Y-%m-%d')}.csv"

# API 配置
REQ_TIMEOUT = 15
API_SLEEP = 0.5
NCBI_TOOL = "literature_bot"
NCBI_EMAIL = os.getenv("NCBI_EMAIL", "qiaochuzhang@outlook.com")
ELSEVIER_API_KEY = os.getenv("ELSEVIER_API_KEY", "").strip()
THIRD_PARTY_READER_ENABLED = os.getenv("THIRD_PARTY_READER_ENABLED", "1") == "1"
THIRD_PARTY_READER_BASE = os.getenv("THIRD_PARTY_READER_BASE", "https://r.jina.ai").rstrip("/")
THIRD_PARTY_READER_MAX_PER_HOST = int(os.getenv("THIRD_PARTY_READER_MAX_PER_HOST", "5"))
RSS_REQUEST_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; literature-rss-spider/1.0; +https://github.com/)",
    "Accept": "application/rss+xml, application/xml, text/xml, */*",
}

# Playwright：CI 默认 headless
HEADLESS = os.getenv("PLAYWRIGHT_HEADLESS", "1") == "1"
IS_CI = (os.getenv("CI", "").lower() == "true")
BROWSER_CHANNEL = os.getenv("PLAYWRIGHT_CHANNEL", "").strip().lower()

# ✅ ScienceDirect 特殊源：发布日期不准 -> 直接抓最新 N 篇 + pub_date 写“抓取日期的前一天”
SD_FEED_APPLIED_ENERGY = "https://rss.sciencedirect.com/publication/science/03062619"
SD_FEED_ENERGY_POLICY = "https://rss.sciencedirect.com/publication/science/03014215"
PNAS_FEED_URL = "https://www.pnas.org/action/showFeed?ui=0&mi=eymic2&type=search&feed=rss&query=%2526access%253Don%2526content%253DarticlesChapters%2526publication%253Dpnas%2526sortBy%253DEarliest%2526target%253Ddefault"
SD_SPECIAL_LIMITS = {
    SD_FEED_APPLIED_ENERGY: 30, # Applied Energy
    SD_FEED_ENERGY_POLICY: 7, # Energy Policy
}
SD_SPECIAL_URLS = set(SD_SPECIAL_LIMITS.keys())

# Publisher RSS endpoints can be blocked or silently stop updating. When no
# usable record is found, query Crossref by journal ISSN as a second channel.
CROSSREF_FALLBACK_FEEDS = {
    "https://pubs.acs.org/action/showFeed?type=etoc&feed=rss&jc=chreay": {
        "issn": "0009-2665",
        "journal": "Chemical Reviews",
        "doi_prefix": "10.1021/",
        "source_suffix": ": Latest Articles (ACS Publications)",
    },
    "https://pubs.acs.org/action/showFeed?type=axatoc&feed=rss&jc=chreay": {
        "issn": "0009-2665",
        "journal": "Chemical Reviews",
        "doi_prefix": "10.1021/",
        "source_suffix": ": Latest Articles (ACS Publications)",
    },
    "https://pubs.acs.org/action/showFeed?type=etoc&feed=rss&jc=aelccp": {
        "issn": "2380-8195",
        "journal": "ACS Energy Letters",
        "doi_prefix": "10.1021/",
        "source_suffix": ": Latest Articles (ACS Publications)",
    },
    "https://pubs.acs.org/action/showFeed?type=axatoc&feed=rss&jc=aelccp": {
        "issn": "2380-8195",
        "journal": "ACS Energy Letters",
        "doi_prefix": "10.1021/",
        "source_suffix": ": Latest Articles (ACS Publications)",
    },
    "https://pubs.acs.org/action/showFeed?type=axatoc&feed=rss&jc=jacsat": {
        "issn": "0002-7863",
        "journal": "Journal of the American Chemical Society",
        "doi_prefix": "10.1021/",
        "source_suffix": ": Latest Articles (ACS Publications)",
    },
    "https://pubs.acs.org/action/showFeed?type=axatoc&feed=rss&jc=aamick": {
        "issn": "1944-8244",
        "journal": "ACS Applied Materials & Interfaces",
        "doi_prefix": "10.1021/",
        "source_suffix": ": Latest Articles (ACS Publications)",
    },
    "http://feeds.rsc.org/rss/cs": {
        "issn": "0306-0012",
        "journal": "Chemical Society Reviews",
        "doi_prefix": "10.1039/",
        "source_suffix": "",
        "date_source": "created",
    },
    "http://feeds.rsc.org/rss/ee": {
        "issn": "1754-5692",
        "journal": "Energy & Environmental Science",
        "doi_prefix": "10.1039/",
        "source_suffix": "",
        "date_source": "created",
    },
    PNAS_FEED_URL: {
        "issn": "1091-6490",
        "journal": "Proceedings of the National Academy of Sciences",
        "doi_prefix": "10.1073/",
        "source_suffix": "",
    },
    "https://iopscience.iop.org/journal/rss/0029-5515": {
        "issn": "0029-5515",
        "journal": "Nuclear Fusion",
        "doi_prefix": "10.1088/",
        "source_suffix": "",
    },
    "https://onlinelibrary.wiley.com/feed/15213773/most-recent": {
        "issn": "1521-3773",
        "journal": "Angewandte Chemie International Edition",
        "doi_prefix": "10.1002/",
        "source_suffix": "",
    },
    "https://advanced.onlinelibrary.wiley.com/feed/16146840/most-recent": {
        "issn": "1614-6840",
        "journal": "Advanced Energy Materials",
        "doi_prefix": "10.1002/",
        "source_suffix": "",
    },
    "https://advanced.onlinelibrary.wiley.com/feed/15214095/most-recent": {
        "issn": "1521-4095",
        "journal": "Advanced Materials",
        "doi_prefix": "10.1002/",
        "source_suffix": "",
    },
    "https://www.cell.com/chem/inpress.rss": {
        "issn": "2451-9294",
        "journal": "Chem",
        "doi_prefix": "10.1016/",
        "source_suffix": "",
        # Cell Press exposes only a month-level publication date in Crossref.
        # Use the full Crossref registration date when cell.com blocks CI RSS.
        "date_source": "created",
    },
    "https://www.cell.com/joule/inpress.rss": {
        "issn": "2542-4351",
        "journal": "Joule",
        "doi_prefix": "10.1016/",
        "source_suffix": "",
        "date_source": "created",
    },
    "https://www.cell.com/oneear/inpress.rss": {
        "issn": "2590-3322",
        "journal": "One Earth",
        "doi_prefix": "10.1016/",
        "source_suffix": "",
        "date_source": "created",
    },
    "https://www.cell.com/matter/inpress.rss": {
        "issn": "2590-2385",
        "journal": "Matter",
        "doi_prefix": "10.1016/",
        "source_suffix": "",
        "date_source": "created",
    },
    "https://ieeexplore.ieee.org/rss/TOC9424.XML": {
        "issn": "1941-0050",
        "journal": "IEEE Transactions on Industrial Informatics",
        "doi_prefix": "10.1109/",
        "source_suffix": "",
    },
    "https://ieeexplore.ieee.org/rss/TOC5165391.XML": {
        "issn": "1949-3037",
        "journal": "IEEE Transactions on Sustainable Energy",
        "doi_prefix": "10.1109/",
        "source_suffix": "",
    },
    "https://ieeexplore.ieee.org/rss/TOC60.XML": {
        "issn": "1558-0059",
        "journal": "IEEE Transactions on Energy Conversion",
        "doi_prefix": "10.1109/",
        "source_suffix": "",
    },
    "https://ieeexplore.ieee.org/rss/TOC5165411.XML": {
        "issn": "1949-3061",
        "journal": "IEEE Transactions on Smart Grid",
        "doi_prefix": "10.1109/",
        "source_suffix": "",
    },
    "https://ieeexplore.ieee.org/rss/TOC59.XML": {
        "issn": "1558-0679",
        "journal": "IEEE Transactions on Power Systems",
        "doi_prefix": "10.1109/",
        "source_suffix": "",
    },
    "https://ieeexplore.ieee.org/rss/TOC61.XML": {
        "issn": "1937-4208",
        "journal": "IEEE Transactions on Power Delivery",
        "doi_prefix": "10.1109/",
        "source_suffix": "",
    },
    "https://www.science.org/action/showFeed?type=etoc&feed=rss&jc=sciadv": {
        "issn": "2375-2548",
        "journal": "Science Advances",
        "doi_prefix": "10.1126/",
        "source_suffix": "",
    },
    "https://www.science.org/action/showFeed?type=etoc&feed=rss&jc=science": {
        "issn": "0036-8075",
        "journal": "Science",
        "doi_prefix": "10.1126/",
        "source_suffix": "",
    },
}
CROSSREF_FALLBACK_ROWS = 100

# IEEE early-access metadata often has only a publication year. Discover by
# registration time, but never present that timestamp as the publication date.
for _meta in CROSSREF_FALLBACK_FEEDS.values():
    if _meta["doi_prefix"] == "10.1109/":
        _meta["date_source"] = "created"

# ✅ Debug：作者抓取路径日志
DEBUG_AUTHOR = os.getenv("DEBUG_AUTHOR", "1") == "1"

# ================== 正则与工具 ==================

TAG_RE = re.compile(r"<[^>]+>")
ALT_IMG_RE = re.compile(
    r'<img\b[^>]*\balt\s*=\s*(?P<q>["\'])(?P<alt>.*?)(?P=q)[^>]*>',
    flags=re.IGNORECASE | re.DOTALL
)
AVAILABLE_ONLINE_RE = re.compile(
    r"Available\s+online\s+(\d{1,2}\s+[A-Za-z]+\s+\d{4})",
    flags=re.IGNORECASE
)

MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12
}

GENERIC_TITLES = {"graphical abstract", "table of contents", "toc", "cover image", "no title"}

ACS_TRASH_TITLES = {
    "issue editorial masthead",
    "issue publication information",
}

TITLE_EXCLUDE_KEYWORDS = [
    "editorial",
    "masthead",
    "issue information",
    "publication information",
    "information for authors",
    "society information",
    "table of contents",
    "contents list",
    "cover",
]

# OUP(NSR) RSS description 抽摘要
OUP_ABS_RE = re.compile(
    r'<div\b[^>]*class=["\'][^"\']*\bboxTitle\b[^"\']*["\'][^>]*>'
    r'\s*Abstract\s*</div>\s*(.*?)(?:</span>|$)',
    flags=re.IGNORECASE | re.DOTALL,
)

# ✅ Nature 页面源码里抓作者（你给的示例）
# 例："contentInfo":{"authors":["A","B","C"]}
NATURE_CONTENTINFO_AUTHORS_RE = re.compile(
    r'"contentInfo"\s*:\s*\{\s*"authors"\s*:\s*(\[[^\]]*\])',
    flags=re.IGNORECASE | re.DOTALL
)

def _dbg_author(msg: str):
    if DEBUG_AUTHOR:
        print(msg)

def clean_html_text(s: str) -> str:
    if not s:
        return ""
    s = unescape(s)
    s = TAG_RE.sub("", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip()

def get_entry_description_html(entry) -> str:
    """Return the richest RSS summary body, including content:encoded feeds."""
    for key in ("summary", "description"):
        value = entry.get(key) or ""
        if isinstance(value, str) and value.strip():
            return value

    content = entry.get("content") or []
    if isinstance(content, dict):
        content = [content]
    for item in content:
        if isinstance(item, dict):
            value = item.get("value") or ""
        else:
            value = str(item or "")
        if value.strip():
            return value
    return ""

def fix_mojibake(s: str) -> str:
    if not s:
        return s
    repl = {
        "鈥�": "'",
        "鈥": "'",
        "â": "'",
        "â": "-",
        "â": "-",
        "â": '"',
        "â": '"',
    }
    for k, v in repl.items():
        s = s.replace(k, v)
    return s

def looks_generic(title: str) -> bool:
    t = (title or "").strip().lower()
    if not t:
        return True
    return t in GENERIC_TITLES or len(t) < 5

def should_drop_by_title(title: str) -> bool:
    t = (title or "").strip().lower()
    if not t:
        return True
    if t in ACS_TRASH_TITLES:
        return True
    for kw in TITLE_EXCLUDE_KEYWORDS:
        if kw in t:
            return True
    return False

def extract_alt_from_html(html: str) -> str | None:
    if not html:
        return None
    m = ALT_IMG_RE.search(html)
    if not m:
        return None
    alt = clean_html_text(m.group("alt") or "")
    alt = fix_mojibake(alt)
    return alt or None

def parse_last_author_from_string(s: str) -> str:
    if not s:
        return ""
    s = fix_mojibake(clean_html_text(str(s)))
    if not s:
        return ""
    s = re.sub(r"^(author\(s\)|authors?)\s*:\s*", "", s, flags=re.IGNORECASE)
    s = s.replace("，", ",")
    s = s.replace(";", ",")
    s = re.sub(r"\s+and\s+", ", ", s, flags=re.IGNORECASE)
    s = s.replace("&", ",")
    s = s.replace(" et al.", "").replace(" et al", "")
    parts = [p.strip() for p in s.split(",") if p.strip()]
    if not parts:
        return ""
    return parts[-1]

def detect_publisher_bucket(source_title: str, link: str) -> str:
    src = (source_title or "").lower()
    ll = (link or "").lower()
    if "sciencedirect.com" in ll or "rss.sciencedirect.com" in ll or "elsevier" in src:
        return "sciencedirect"
    if "acs" in src or "pubs.acs.org" in ll:
        return "acs"
    if "nature" in src or "nature.com" in ll:
        return "nature"
    if "wiley" in src or "onlinelibrary.wiley.com" in ll:
        return "wiley"
    if "rsc" in src or "pubs.rsc.org" in ll or "rsc.org" in ll:
        return "rsc"
    if "cell" in src or "cell.com" in ll:
        return "cell"
    if "science.org" in ll or src.strip() == "science":
        return "science"
    return "generic"

def extract_sd_author_from_description(desc_html: str) -> str:
    if not desc_html:
        return ""
    desc_txt = fix_mojibake(clean_html_text(desc_html))
    if not desc_txt:
        return ""
    m = re.search(
        r"author\(s\)\s*:\s*(.+?)(?:\s*(?:available online|doi\s*:|source\s*:|$))",
        desc_txt,
        flags=re.IGNORECASE,
    )
    if not m:
        return ""
    return parse_last_author_from_string(m.group(1))

# ✅ creator list 统一取最后一个，并返回 trace
def extract_last_author_from_entry(entry, source_title: str = "", link: str = "", desc_html: str = "") -> tuple[str, str]:
    publisher = detect_publisher_bucket(source_title, link)

    if publisher == "sciencedirect":
        sd_author = extract_sd_author_from_description(desc_html)
        if sd_author:
            return sd_author, "rss:sd_description"

    authors = entry.get("authors")
    if isinstance(authors, list) and authors:
        names = []
        for a in authors:
            if isinstance(a, dict):
                name = (a.get("name") or "").strip()
                if name:
                    names.append(name)
            else:
                name = str(a).strip()
                if name:
                    names.append(name)
        if names:
            return parse_last_author_from_string(names[-1]), "rss:authors_list"

    author_detail = entry.get("author_detail")
    if isinstance(author_detail, dict):
        name = (author_detail.get("name") or "").strip()
        if name:
            return fix_mojibake(name), "rss:author_detail"

    for key in ("dc_creator", "dc:creator", "creator", "author"):
        val = entry.get(key)

        if isinstance(val, list) and val:
            cleaned = [fix_mojibake(str(v).strip()) for v in val if str(v).strip()]
            if not cleaned:
                continue
            picked = cleaned[-1]
            return parse_last_author_from_string(picked), f"rss:{key}_list_last"

        if isinstance(val, str) and val.strip():
            return parse_last_author_from_string(val), f"rss:{key}_str"

    if publisher == "sciencedirect":
        sd_author = extract_sd_author_from_description(desc_html)
        if sd_author:
            return sd_author, "rss:sd_description_fallback"

    return "", ""

def get_entry_title(entry) -> str:
    title_from_feed = fix_mojibake(clean_html_text(entry.get("title", "")))

    html_blobs = []
    if entry.get("content"):
        for c in entry.content:
            v = c.get("value") or ""
            if v:
                html_blobs.append(v)
    if entry.get("summary"):
        html_blobs.append(entry.get("summary"))

    alt_candidates = []
    for blob in html_blobs:
        alt_txt = extract_alt_from_html(blob)
        if alt_txt:
            alt_candidates.append(alt_txt)

    if looks_generic(title_from_feed) and alt_candidates:
        return max(alt_candidates, key=len)

    if title_from_feed and alt_candidates:
        best_alt = max(alt_candidates, key=len)
        if len(best_alt) >= len(title_from_feed) + 10 and not looks_generic(best_alt):
            return best_alt

    return title_from_feed or (alt_candidates[0] if alt_candidates else "")

def parse_date_strict(d: str):
    if not d:
        return None
    try:
        ts = pd.to_datetime(d, utc=True, errors="raise")
        return None if pd.isna(ts) else ts.to_pydatetime()
    except Exception:
        return None

def parse_available_online_date(description_html: str):
    if not description_html:
        return None
    desc_txt = clean_html_text(description_html)
    m = AVAILABLE_ONLINE_RE.search(desc_txt)
    if not m:
        return None
    date_str = m.group(1)
    parts = date_str.split()
    if len(parts) != 3:
        return parse_date_strict(date_str)
    day_s, month_s, year_s = parts
    try:
        day = int(day_s)
        month = MONTHS.get(month_s.lower())
        year = int(year_s)
        if not month:
            return parse_date_strict(date_str)
        return datetime(year, month, day, tzinfo=timezone.utc)
    except Exception:
        return parse_date_strict(date_str)

def get_entry_pub_date(entry):
    t = entry.get("published_parsed") or entry.get("updated_parsed")
    if t:
        return datetime(*t[:6], tzinfo=timezone.utc)

    dt = None
    for key in ("published", "updated", "date", "dc_date", "prism_publicationdate"):
        dt = parse_date_strict(entry.get(key))
        if dt:
            break

    if not dt:
        desc = entry.get("summary") or ""
        dt = parse_available_online_date(desc)

    return dt

def extract_doi_from_url(url: str) -> str:
    return normalize_doi(url)


def normalize_doi(value: str) -> str:
    """Return a canonical DOI for identity comparisons and CSV output."""
    raw = unescape(str(value or "")).strip()
    raw = re.sub(
        r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)",
        "",
        raw,
        flags=re.IGNORECASE,
    )
    match = re.search(r"10\.\d{4,9}/[^\s?#<>\"']+", raw, flags=re.IGNORECASE)
    if not match:
        return ""
    doi = match.group(0).rstrip(".,;:")
    for opening, closing in (("(", ")"), ("[", "]"), ("{", "}")):
        while doi.endswith(closing) and doi.count(opening) < doi.count(closing):
            doi = doi[:-1]
    return doi.casefold()

def extract_doi_from_entry(entry) -> str:
    for key in ("doi", "dc_identifier", "prism_doi", "dc:identifier", "id"):
        val = entry.get(key)
        if isinstance(val, list):
            for v in val:
                d = extract_doi_from_url(str(v))
                if d:
                    return d
        elif isinstance(val, str):
            d = extract_doi_from_url(val)
            if d:
                return d
    return extract_doi_from_url(entry.get("link") or "")

def normalize_link(url: str) -> str:
    if not url:
        return ""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))

def record_key(doi: str, link: str) -> str:
    d = normalize_doi(doi) or normalize_doi(link)
    if d:
        return f"doi:{d}"
    return f"url:{normalize_link(link).lower()}"

def safe_get(url: str, params=None, headers=None):
    try:
        resp = requests.get(url, params=params, headers=headers, timeout=REQ_TIMEOUT)
        if resp.status_code == 200:
            return resp
        print(f"⚠️ 请求 {url} 状态码 {resp.status_code}")
        return None
    except Exception as e:
        print(f"⚠️ 请求 {url} 失败: {e}")
        return None


def _non_retryable_http_status(exc: Exception) -> int | None:
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(status, int) and 400 <= status < 500 and status not in {408, 429}:
        return status
    return None


def parse_rss_feed(url: str):
    """Fetch RSS with tolerant decoding before handing it to feedparser.

    Some Nature feeds declare UTF-8 but intermittently contain legacy single-byte
    copyright/dash characters. Passing those bytes directly to feedparser can
    produce an empty feed with an ``invalid token`` error.
    """
    last_error = ""
    for attempt in range(1, 4):
        terminal_status = None
        try:
            response = requests.get(url, headers=RSS_REQUEST_HEADERS, timeout=REQ_TIMEOUT)
            response.raise_for_status()
            encoding = response.encoding or "utf-8"
            xml_text = response.content.decode(encoding, errors="replace")
            parsed = feedparser.parse(xml_text)
            if parsed.entries:
                if getattr(parsed, "bozo", False):
                    print(f"⚠️ RSS XML存在可恢复问题，已保留 {len(parsed.entries)} 条: {url}")
                return parsed
            last_error = str(getattr(parsed, "bozo_exception", "RSS returned no entries"))
        except Exception as exc:
            last_error = str(exc)
            terminal_status = _non_retryable_http_status(exc)
        print(f"⚠️ RSS读取失败，第 {attempt}/3 次: {url} ({last_error})")
        if terminal_status is not None:
            print(f"ℹ️ RSS返回不可重试的 HTTP {terminal_status}，停止重试: {url}")
            break
        if attempt < 3:
            time.sleep(attempt)

    if url in CROSSREF_FALLBACK_FEEDS:
        print(f"ℹ️ RSS无可用条目，将使用 Crossref 回退: {url} ({last_error})")
    else:
        print(f"❌ RSS无可用条目: {url} ({last_error})")
    return feedparser.FeedParserDict(feed=feedparser.FeedParserDict(), entries=[])

def within_days(pub_dt: datetime, days: int) -> bool:
    if pub_dt is None or pd.isna(pub_dt):
        return False
    if pub_dt.tzinfo is None:
        pub_dt = pub_dt.replace(tzinfo=timezone.utc)
    return (today_utc - pub_dt.date()).days <= days

def in_target_dates(pub_dt: datetime | None) -> bool:
    if pub_dt is None or pd.isna(pub_dt):
        return False
    if pub_dt.tzinfo is None:
        pub_dt = pub_dt.replace(tzinfo=timezone.utc)
    return pub_dt.date() in TARGET_DATES


def in_feed_date_window(feed_url: str, pub_dt: datetime | None) -> bool:
    """Return whether an RSS entry belongs in this run's collection window."""
    if not pub_dt:
        return False
    if pub_dt.tzinfo is None:
        pub_dt = pub_dt.replace(tzinfo=timezone.utc)
    parts = urlsplit(feed_url)
    is_direct_nature_journal = (
        parts.netloc.lower() in {"nature.com", "www.nature.com"}
        and bool(re.fullmatch(r"/[^/]+\.rss", parts.path.lower()))
    )
    if is_direct_nature_journal:
        age_days = (today_utc - pub_dt.date()).days
        return 0 <= age_days <= NATURE_JOURNAL_LOOKBACK_DAYS
    return pub_dt.date() in TARGET_DATES

# ================== Wiley 识别（用于日期校验） ==================

def is_wiley_record(source_title: str, link: str, doi: str) -> bool:
    ll = (link or "").lower()
    src = (source_title or "").lower()
    d = (doi or "").lower()
    return ("onlinelibrary.wiley.com" in ll) or ("wiley" in src) or d.startswith("10.1002/")

# ================== Publisher识别 + RSS抽摘要 ==================

def extract_oup_abstract_from_rss(desc_html: str) -> str:
    if not desc_html:
        return ""
    m = OUP_ABS_RE.search(desc_html)
    if not m:
        return ""
    return clean_html_text(m.group(1))

def is_nature_record(source_title: str, link: str) -> bool:
    raw = " ".join([source_title or "", link or ""]).lower()
    return "nature.com" in raw or "nature communications" in raw

def extract_nature_abstract_from_rss(desc_html: str, title: str = "") -> str:
    if not desc_html:
        return ""
    # Nature content:encoded starts with a citation paragraph followed by the
    # publisher-provided standfirst/abstract. Remove only that boilerplate.
    body = re.sub(
        r"^\s*<p\b[^>]*>.*?(?:published\s+online|doi\s*:).*?</p>\s*",
        "",
        desc_html,
        count=1,
        flags=re.IGNORECASE | re.DOTALL,
    )
    return extract_rss_description_abstract(body, title)

def extract_pnas_abstract_from_rss(desc_html: str, title: str = "") -> str:
    if not desc_html:
        return ""
    # PNAS descriptions start with volume/issue boilerplate. The remaining
    # text is an official Significance statement or abstract excerpt.
    body = re.sub(r"^.*?<br\s*/?>\s*", "", desc_html, count=1, flags=re.IGNORECASE | re.DOTALL)
    return extract_rss_description_abstract(body, title)

def is_trusted_rss_abstract_source(feed_url: str, source_title: str, link: str) -> bool:
    raw = " ".join([feed_url or "", source_title or "", link or ""]).lower()
    return any(
        marker in raw
        for marker in (
            "feeds.aps.org/rss/recent/",
            "ieeexplore.ieee.org/rss/toc",
            "iopscience.iop.org/journal/rss/",
            "nmlett.org/index.php/nml/gateway/plugin/webfeedgatewayplugin",
            "pubs.acs.org/action/showfeed",
            "rss.sciencedirect.com/publication/science/03702693",
        )
    )

def extract_sciencedirect_pii(link: str) -> str:
    m = re.search(r"/pii/([A-Z0-9]+)", link or "", flags=re.IGNORECASE)
    return (m.group(1) if m else "").upper()

def extract_rss_description_abstract(desc_html: str, title: str = "") -> str:
    text = fix_mojibake(clean_html_text(desc_html))
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return ""
    low = text.lower().strip()
    if low in {"null", "none", "no abstract", "n/a"}:
        return ""
    if title and low == (title or "").strip().lower():
        return ""
    if low.startswith("latest articles for ") or low.startswith("recent articles in "):
        return ""
    if len(text) < 80:
        return ""
    return text

CELL_INPRESS_JOURNALS = {"chem", "joule", "oneear", "matter"}

def is_cellpress_inpress_any(source_title: str, link: str) -> bool:
    ll = (link or "").lower()
    if "cell.com" not in ll:
        return False
    m = re.search(r"cell\.com/([^/]+)/", ll)
    if not m:
        return False
    j = m.group(1).strip().lower()
    return j in CELL_INPRESS_JOURNALS

def is_oup_nsr(source_title: str, link: str) -> bool:
    src = (source_title or "").lower()
    ll = (link or "").lower()
    return ("national science review" in src) or ("academic.oup.com" in ll and "/nsr/" in ll)

def is_pnas(source_title: str, link: str) -> bool:
    src = (source_title or "").lower()
    ll = (link or "").lower()
    return ("pnas" in src) or ("pnas.org" in ll)

def is_acs_energy_letters(source_title: str, link: str) -> bool:
    src = (source_title or "").lower()
    ll = (link or "").lower()
    return ("acs energy letters" in src) or ("acsenergylett" in ll)

# ================== API 摘要 & 日期：Crossref / S2 / OpenAlex / PubMed ==================

def _crossref_date_field(msg: dict, field: str, require_day: bool = False) -> datetime | None:
    obj = msg.get(field)
    if not isinstance(obj, dict):
        return None
    parts = obj.get("date-parts")
    if not parts or not isinstance(parts, list) or not parts[0]:
        return None
    ymd = parts[0]
    if require_day and len(ymd) < 3:
        return None
    try:
        y = int(ymd[0])
        m = int(ymd[1]) if len(ymd) >= 2 else 1
        d = int(ymd[2]) if len(ymd) >= 3 else 1
        return datetime(y, m, d, tzinfo=timezone.utc)
    except Exception:
        return None


def _crossref_pick_date(msg: dict, preferred_field: str = "") -> datetime | None:
    if preferred_field:
        preferred = _crossref_date_field(msg, preferred_field, require_day=True)
        if preferred:
            return preferred

    for k in ("published-online", "published-print", "issued", "created"):
        dt = _crossref_date_field(msg, k)
        if dt:
            return dt
    return None

def _crossref_pick_last_author(msg: dict) -> str:
    authors = msg.get("author")
    if not isinstance(authors, list) or not authors:
        return ""
    last = authors[-1]
    if isinstance(last, dict):
        given = (last.get("given") or "").strip()
        family = (last.get("family") or "").strip()
        name = (last.get("name") or "").strip()
        if given or family:
            return (f"{given} {family}".strip())
        if name:
            return name
    return ""

def query_crossref_info(doi: str) -> dict:
    """Crossref：返回 abstract + canonical_pub_date（若有）"""
    url = f"https://api.crossref.org/works/{doi}"
    headers = {"User-Agent": f"ccus-bot (mailto:{NCBI_EMAIL})"}
    resp = safe_get(url, headers=headers)
    time.sleep(API_SLEEP)
    if not resp:
        return {}
    try:
        msg = resp.json().get("message", {})
    except Exception:
        return {}

    abstract = (msg.get("abstract", "") or "").strip()
    if abstract:
        abstract = re.sub(r"<[^>]+>", "", abstract).strip()

    pub_dt = _crossref_pick_date(msg)
    last_author = _crossref_pick_last_author(msg)
    return {
        "abstract": abstract,
        "source": "crossref",
        "canonical_pub_date": pub_dt,
        "last_author": last_author,
    }


def _crossref_first_text(value) -> str:
    if isinstance(value, list):
        for item in value:
            txt = clean_html_text(str(item or ""))
            if txt:
                return txt
        return ""
    return clean_html_text(str(value or ""))

def _crossref_primary_url(msg: dict, doi: str) -> str:
    resource = msg.get("resource") if isinstance(msg, dict) else {}
    primary = resource.get("primary") if isinstance(resource, dict) else {}
    url = primary.get("URL") if isinstance(primary, dict) else ""
    if url:
        return normalize_link(url)
    url = (msg.get("URL") or "").strip()
    if url:
        return normalize_link(url)
    if doi:
        return f"https://doi.org/{doi}"
    return ""

def _crossref_work_to_record(msg: dict, meta: dict) -> dict | None:
    doi = (msg.get("DOI") or "").strip()
    if not doi or not doi.lower().startswith(meta["doi_prefix"].lower()):
        return None

    pub_date = _crossref_pick_date(msg, meta.get("date_source", ""))
    if not in_target_dates(pub_date):
        return None

    title = fix_mojibake(_crossref_first_text(msg.get("title")))
    if should_drop_by_title(title):
        return None

    container_title = _crossref_first_text(msg.get("container-title")) or meta["journal"]
    source_title = f"{container_title}{meta.get('source_suffix', '')}"
    link = _crossref_primary_url(msg, doi)
    published_str = pub_date.strftime("%Y-%m-%d %H:%M:%S %Z") if pub_date else ""

    discovery_date = pub_date.isoformat() if pub_date else ""
    if meta["doi_prefix"] == "10.1109/":
        pub_date = next((dt for field in ("published-online", "published-print", "issued")
                         if (dt := _crossref_date_field(msg, field, require_day=True))), None)
        published_str = pub_date.isoformat() if pub_date else ""

    abstract = (msg.get("abstract", "") or "").strip()
    if abstract:
        abstract = clean_html_text(abstract)

    last_author = _crossref_pick_last_author(msg)
    return {
        "title": title,
        "link": link,
        "source": source_title,
        "published_str": published_str,
        "pub_date": pub_date,
        "discovery_date": discovery_date,
        "doi": doi,
        "last_author": last_author,
        "last_author_source": "crossref" if last_author else "",
        "author_needs_api": not bool(last_author),
        "abstract": abstract,
        "abstract_source": "crossref" if abstract else "",
        "must_have_abstract": False,
        "rss_pub_date": pub_date,
        "rss_published_str": published_str,
        "_drop": False,
    }

def query_crossref_fallback_records(feed_url: str) -> list[dict]:
    meta = CROSSREF_FALLBACK_FEEDS.get(feed_url)
    if not meta:
        return []

    from_date = min(TARGET_DATES).isoformat()
    until_date = max(TARGET_DATES).isoformat()
    url = f"https://api.crossref.org/journals/{meta['issn']}/works"
    date_source = meta.get("date_source", "published")
    filter_name = "created-date" if date_source == "created" else "pub-date"
    sort_name = "created" if date_source == "created" else "published"
    params = {
        "filter": f"from-{filter_name}:{from_date},until-{filter_name}:{until_date},type:journal-article",
        "rows": CROSSREF_FALLBACK_ROWS,
        "sort": sort_name,
        "order": "desc",
    }
    headers = {"User-Agent": f"literature-rss-spider/1.0 (mailto:{NCBI_EMAIL})"}
    resp = None
    for attempt in range(1, 4):
        resp = safe_get(url, params=params, headers=headers)
        if resp:
            break
        if attempt < 3:
            time.sleep(attempt * 2)
    time.sleep(API_SLEEP)
    if not resp:
        return []

    try:
        items = resp.json().get("message", {}).get("items", [])
    except Exception:
        return []

    records = []
    seen = set()
    for msg in items:
        rec = _crossref_work_to_record(msg, meta)
        if not rec:
            continue
        key = record_key(rec.get("doi", ""), rec.get("link", ""))
        if key in seen:
            continue
        seen.add(key)
        records.append(rec)
    return records

def merge_crossref_fallback_record(base: dict, prev_by_key, prev_has_abs_keys, prev_no_abs_recent3_keys) -> dict:
    key = record_key(base.get("doi", ""), base.get("link", ""))
    if key in prev_has_abs_keys:
        rec = {**prev_by_key.get(key, {}), "must_have_abstract": False}
        for field in ("title", "link", "source", "published_str", "pub_date", "doi", "rss_pub_date", "rss_published_str", "discovery_date"):
            if base.get(field) not in (None, ""):
                rec[field] = base.get(field)
        for field in ("last_author", "last_author_source", "abstract", "abstract_source"):
            if not (rec.get(field) or "").strip() and (base.get(field) or "").strip():
                rec[field] = base.get(field)
        rec["author_needs_api"] = not bool((rec.get("last_author") or "").strip())
        rec["_drop"] = False
        return rec

    base["must_have_abstract"] = key in prev_no_abs_recent3_keys
    return base
def parse_elsevier_article_xml(xml_text: str) -> dict:
    try:
        root = ET.fromstring(xml_text or "")
    except Exception:
        return {}

    values: dict[str, list[str]] = {}
    for el in root.iter():
        local_name = el.tag.rsplit("}", 1)[-1].lower()
        text = " ".join("".join(el.itertext()).split()).strip()
        if text:
            values.setdefault(local_name, []).append(text)

    doi = ""
    for value in values.get("doi", []) + values.get("identifier", []):
        m = re.search(r"10\.\d{4,9}/\S+", value, flags=re.IGNORECASE)
        if m:
            doi = m.group(0).rstrip(".,;)")
            break

    abstract = ""
    for key in ("description", "abstract"):
        for value in values.get(key, []):
            candidate = clean_html_text(value)
            if len(candidate) >= 80:
                abstract = candidate
                break
        if abstract:
            break

    return {"doi": doi, "abstract": abstract, "source": "elsevier_api"}

def query_elsevier_pii_info(pii: str) -> dict:
    if not pii:
        return {}
    url = f"https://api.elsevier.com/content/article/PII:{pii}"
    params = {"httpAccept": "text/xml"}
    headers = {
        "Accept": "text/xml",
        "User-Agent": f"literature-rss-spider/1.0 (mailto:{NCBI_EMAIL})",
    }
    if ELSEVIER_API_KEY:
        headers["X-ELS-APIKey"] = ELSEVIER_API_KEY
    resp = safe_get(url, params=params, headers=headers)
    time.sleep(API_SLEEP)
    if not resp:
        return {}
    return parse_elsevier_article_xml(resp.text)

def extract_reader_markdown_abstract(markdown: str, title: str = "") -> tuple[str, bool]:
    text = (markdown or "").strip()
    lowered = text.lower()
    blocked_markers = (
        "are you a robot?",
        "requiring captcha",
        "captcha challenge",
        "just a moment...",
        "access denied",
    )
    if any(marker in lowered for marker in blocked_markers):
        return "", True

    match = re.search(
        r"(?ims)^#{1,6}\s+(?:abstract|summary)\s*$\s*(.+?)(?=^#{1,6}\s+|\Z)",
        text,
    )
    if not match:
        return "", False

    abstract = match.group(1)
    abstract = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", abstract)
    abstract = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", abstract)
    abstract = re.sub(r"[`*_>#]", " ", abstract)
    abstract = re.sub(r"\s+", " ", abstract).strip()
    if title and abstract.lower() == title.strip().lower():
        return "", False
    if len(abstract) < 80:
        return "", False
    return abstract, False

def query_third_party_reader_abstract(link: str, title: str = "") -> dict:
    if not THIRD_PARTY_READER_ENABLED or not link:
        return {}
    url = f"{THIRD_PARTY_READER_BASE}/{link}"
    headers = {
        "Accept": "text/plain",
        "User-Agent": "literature-rss-spider/1.0",
        "X-Retain-Images": "none",
        "X-Retain-Links": "text",
        "X-Max-Tokens": "6000",
    }
    resp = safe_get(url, headers=headers)
    time.sleep(API_SLEEP)
    if not resp:
        return {}
    abstract, blocked = extract_reader_markdown_abstract(resp.text, title)
    return {"abstract": abstract, "source": "jina_reader", "blocked": blocked}

def query_semanticscholar_abstract(doi: str) -> dict:
    url = f"https://api.semanticscholar.org/graph/v1/paper/DOI:{doi}"
    params = {"fields": "title,abstract,year,journal"}
    headers = {"User-Agent": f"ccus-bot (mailto:{NCBI_EMAIL})"}
    resp = safe_get(url, params=params, headers=headers)
    time.sleep(API_SLEEP)
    if not resp:
        return {}
    try:
        data = resp.json()
    except Exception:
        return {}
    return {"abstract": (data.get("abstract") or "").strip(), "source": "semanticscholar"}

def _openalex_reconstruct_abstract(inv_idx: dict) -> str:
    if not isinstance(inv_idx, dict) or not inv_idx:
        return ""
    pairs = []
    for w, poses in inv_idx.items():
        if not isinstance(poses, list):
            continue
        for p in poses:
            pairs.append((p, w))
    if not pairs:
        return ""
    pairs.sort(key=lambda x: x[0])
    return " ".join([w for _, w in pairs]).strip()

def query_openalex_abstract(doi: str) -> dict:
    url = f"https://api.openalex.org/works/https://doi.org/{doi}"
    headers = {"User-Agent": f"ccus-bot (mailto:{NCBI_EMAIL})"}
    resp = safe_get(url, headers=headers)
    time.sleep(API_SLEEP)
    if not resp:
        return {}
    try:
        data = resp.json()
    except Exception:
        return {}
    abstract = _openalex_reconstruct_abstract(data.get("abstract_inverted_index") or {})
    return {"abstract": (abstract or "").strip(), "source": "openalex"}

def query_openalex_last_author(doi: str) -> dict:
    url = f"https://api.openalex.org/works/https://doi.org/{doi}"
    headers = {"User-Agent": f"ccus-bot (mailto:{NCBI_EMAIL})"}
    resp = safe_get(url, headers=headers)
    time.sleep(API_SLEEP)
    if not resp:
        return {}
    try:
        data = resp.json()
    except Exception:
        return {}
    authorships = data.get("authorships") or []
    if not authorships:
        return {}
    last = authorships[-1]
    name = ""
    if isinstance(last, dict):
        author = last.get("author") or {}
        name = (author.get("display_name") or "").strip()
    return {"last_author": name, "source": "openalex"}

def query_semanticscholar_last_author(doi: str) -> dict:
    url = f"https://api.semanticscholar.org/graph/v1/paper/DOI:{doi}"
    params = {"fields": "authors"}
    headers = {"User-Agent": f"ccus-bot (mailto:{NCBI_EMAIL})"}
    resp = safe_get(url, params=params, headers=headers)
    time.sleep(API_SLEEP)
    if not resp:
        return {}
    try:
        data = resp.json()
    except Exception:
        return {}
    authors = data.get("authors") or []
    if not authors:
        return {}
    last = authors[-1]
    name = ""
    if isinstance(last, dict):
        name = (last.get("name") or "").strip()
    return {"last_author": name, "source": "semanticscholar"}

def get_last_author_via_apis(doi: str, crossref_cache: dict, openalex_cache: dict, s2_cache: dict) -> tuple[str, str]:
    if not doi:
        return "", ""

    info = crossref_cache.get(doi)
    if info is None:
        info = query_crossref_info(doi)
        crossref_cache[doi] = info
    last_author = (info.get("last_author") or "").strip()
    if last_author:
        return last_author, "crossref"

    info = openalex_cache.get(doi)
    if info is None:
        info = query_openalex_last_author(doi)
        openalex_cache[doi] = info
    last_author = (info.get("last_author") or "").strip()
    if last_author:
        return last_author, "openalex"

    info = s2_cache.get(doi)
    if info is None:
        info = query_semanticscholar_last_author(doi)
        s2_cache[doi] = info
    last_author = (info.get("last_author") or "").strip()
    if last_author:
        return last_author, "semanticscholar"

    return "", ""

def query_pubmed_info(doi: str) -> dict:
    """PubMed：返回 abstract + canonical_pub_date（若有）"""
    esearch_url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
    esearch_params = {
        "db": "pubmed",
        "term": f"{doi}[DOI]",
        "retmode": "json",
        "tool": NCBI_TOOL,
        "email": NCBI_EMAIL,
    }
    resp = safe_get(esearch_url, params=esearch_params)
    time.sleep(API_SLEEP)
    if not resp:
        return {}
    try:
        data = resp.json()
        idlist = data.get("esearchresult", {}).get("idlist", [])
        if not idlist:
            return {}
        pmid = idlist[0]
    except Exception:
        return {}

    efetch_url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
    efetch_params = {
        "db": "pubmed",
        "id": pmid,
        "retmode": "xml",
        "tool": NCBI_TOOL,
        "email": NCBI_EMAIL,
    }
    resp2 = safe_get(efetch_url, params=efetch_params)
    time.sleep(API_SLEEP)
    if not resp2:
        return {}
    try:
        root = ET.fromstring(resp2.text)
    except Exception:
        return {}

    article = root.find(".//PubmedArticle/MedlineCitation/Article")
    if article is None:
        return {}

    abstract = ""
    abs_list = article.findall("Abstract/AbstractText")
    if abs_list:
        parts = []
        for el in abs_list:
            text = "".join(el.itertext()).strip()
            if text:
                parts.append(text)
        abstract = "\n".join(parts).strip()

    pub_dt = None
    for ad in root.findall(".//PubmedArticle/MedlineCitation/Article/ArticleDate"):
        dtype = (ad.get("DateType") or "").lower()
        if dtype == "electronic":
            y = ad.findtext("Year") or ""
            m = ad.findtext("Month") or "1"
            d = ad.findtext("Day") or "1"
            try:
                pub_dt = datetime(int(y), int(m), int(d), tzinfo=timezone.utc)
                break
            except Exception:
                pass

    if not pub_dt:
        pd_el = root.find(".//PubmedArticle/MedlineCitation/Article/Journal/JournalIssue/PubDate")
        if pd_el is not None:
            y = pd_el.findtext("Year")
            m = pd_el.findtext("Month") or "1"
            d = pd_el.findtext("Day") or "1"
            if y:
                try:
                    mm = m
                    if isinstance(mm, str) and mm.isalpha():
                        mm = MONTHS.get(mm.lower(), 1)
                    pub_dt = datetime(int(y), int(mm), int(d), tzinfo=timezone.utc)
                except Exception:
                    pass

    return {"abstract": abstract, "source": "pubmed", "canonical_pub_date": pub_dt}

def get_abstract_via_apis(doi: str, aggressive: bool = False) -> tuple[str, str]:
    if not doi:
        return "", ""
    print(f" [API] DOI={doi} (aggressive={aggressive})")

    if aggressive:
        order = (query_semanticscholar_abstract, query_openalex_abstract, query_crossref_info, query_pubmed_info)
    else:
        order = (query_crossref_info, query_semanticscholar_abstract, query_openalex_abstract, query_pubmed_info)

    for fn in order:
        info = fn(doi)
        abs_txt = (info.get("abstract") or "").strip()
        if abs_txt:
            return abs_txt, info.get("source", "")
    return "", ""

# ================== Playwright：Nature / RSC ==================

def maybe_human_like_wait():
    if IS_CI:
        return
    time.sleep(random.uniform(0.6, 1.6))

def clean_nature_abstract_text(text: str) -> str:
    text = clean_html_text(text or "")
    text = re.sub(r"^Abstract\s*", "", text, flags=re.IGNORECASE).strip()
    return text

def extract_nature_abstract_from_heading(page) -> str:
    try:
        return page.evaluate(
            """
            () => {
              const isHeading = (el) => /^H[1-6]$/i.test(el.tagName || "");
              const isAbstractHeading = (el) =>
                isHeading(el) && (el.textContent || "").trim().toLowerCase() === "abstract";
              const heading = Array.from(document.querySelectorAll("h1,h2,h3,h4,h5,h6"))
                .find(isAbstractHeading);
              if (!heading) return "";

              const parts = [];
              let node = heading.nextElementSibling;
              while (node) {
                if (isHeading(node)) break;
                const text = (node.innerText || node.textContent || "").trim();
                if (text) parts.push(text);
                node = node.nextElementSibling;
              }
              return parts.join("\\n");
            }
            """
        ) or ""
    except Exception:
        return ""

def extract_nature_abstract(page) -> str:
    try:
        page.wait_for_timeout(500)
        selectors = [
            'section[data-title="Abstract"] .c-article-section__content',
            'section[data-title="Abstract"]',
            'section[aria-labelledby="Abs1"] .c-article-section__content',
            'section[aria-labelledby="Abs1"]',
            "#Abs1-content",
            '[data-test="abstract"]',
        ]
        for sel in selectors:
            el = page.query_selector(sel)
            if not el:
                continue
            text = clean_nature_abstract_text(el.inner_html())
            if text:
                return text

        for sel in ('meta[name="dc.description"]', 'meta[name="description"]'):
            el = page.query_selector(sel)
            if not el:
                continue
            text = clean_nature_abstract_text(el.get_attribute("content") or "")
            if text:
                return text

        return clean_nature_abstract_text(extract_nature_abstract_from_heading(page))
    except Exception:
        return ""

def extract_rsc_abstract(page) -> str:
    try:
        page.wait_for_timeout(500)
        el = page.query_selector("div.capsule__text")
        if not el:
            el = page.query_selector("h3.article-abstract__heading + div.capsule__column-wrapper div.capsule__text")
        if not el:
            return ""
        return clean_html_text(el.inner_html())
    except Exception:
        return ""

# ✅ 新增：从 Nature 页面源码里抓 contentInfo.authors 的最后一位
def extract_nature_last_author_from_page_source(page) -> str:
    try:
        html = page.content() or ""
    except Exception:
        return ""
    if not html:
        return ""

    m = NATURE_CONTENTINFO_AUTHORS_RE.search(html)
    if not m:
        return ""

    arr_str = m.group(1)
    try:
        authors = json.loads(arr_str)
        if isinstance(authors, list) and authors:
            last = authors[-1]
            if isinstance(last, str) and last.strip():
                return last.strip()
    except Exception:
        return ""
    return ""

# ✅ 改造：同时返回 abstract_source + (可选) nature_last_author
def get_html_abstract_and_nature_author(page, link: str) -> tuple[str, str, str]:
    """
    永远返回三元组：(abstract, abstract_source, nature_last_author)
    - abstract_source: "nature_html" / "rsc_html" / ""
    - nature_last_author: 仅 Nature 尝试从页面源码 contentInfo.authors[-1] 解析，失败则 ""
    """
    ll = (link or "").lower()
    if not ll:
        return "", "", ""

    is_nature = "nature.com" in ll
    is_rsc = ("rsc.org" in ll) or ("pubs.rsc.org" in ll)
    if not (is_nature or is_rsc):
        return "", "", ""

    print(f"   [HTML] {link}")
    try:
        maybe_human_like_wait()
        page.goto(link, wait_until="load", timeout=60_000)
        maybe_human_like_wait()
    except Exception as e:
        print(f"   ⚠️ HTML打开失败: {e}")
        return "", "", ""

    if is_nature:
        abs_txt = extract_nature_abstract(page) or ""
        la = extract_nature_last_author_from_page_source(page) or ""
        return abs_txt, ("nature_html" if abs_txt.strip() else ""), la.strip()

    if is_rsc:
        abs_txt = extract_rsc_abstract(page) or ""
        return abs_txt, ("rsc_html" if abs_txt.strip() else ""), ""

    return "", "", ""

def launch_browser(p):
    kwargs = dict(headless=HEADLESS, slow_mo=0 if HEADLESS else random.randint(50, 120))
    if BROWSER_CHANNEL in ("chrome", "msedge", "edge"):
        kwargs["channel"] = "chrome" if BROWSER_CHANNEL == "chrome" else "msedge"
    return p.chromium.launch(**kwargs)

# ================== 昨日缓存 ==================

def load_yesterday_cache(path: Path):
    prev_by_key = {}
    prev_has_abs_keys = set()
    prev_no_abs_recent3_keys = set()

    if not path.exists():
        print(f"ℹ️ 昨日CSV不存在：{path}")
        return prev_by_key, prev_has_abs_keys, prev_no_abs_recent3_keys

    df = pd.read_csv(path, encoding="utf-8-sig", keep_default_na=False)
    if df.empty:
        return prev_by_key, prev_has_abs_keys, prev_no_abs_recent3_keys

    df["pub_date"] = pd.to_datetime(df.get("pub_date", ""), utc=True, errors="coerce")

    for _, row in df.iterrows():
        doi = str(row.get("doi", "") or "").strip()
        link = str(row.get("link", "") or "").strip()
        key = record_key(doi, link)

        pub_dt = row.get("pub_date")
        pub_dt = (
            pub_dt.to_pydatetime()
            if pd.notna(pub_dt) and hasattr(pub_dt, "to_pydatetime")
            else None
        )

        abstract = str(row.get("abstract", "") or "").strip()

        rec = {
            "title": str(row.get("title", "") or ""),
            "link": link,
            "source": str(row.get("source", "") or ""),
            "published_str": str(row.get("published_str", "") or ""),
            "pub_date": pub_dt,
            "discovery_date": str(row.get("discovery_date", "") or "").strip(),
            "doi": doi,
            "last_author": str(row.get("last_author", "") or ""),
            "last_author_source": str(row.get("last_author_source", "") or ""),
            "author_needs_api": False,
            "abstract": abstract,
            "abstract_source": str(row.get("abstract_source", "") or ""),
            "must_have_abstract": False,
        }
        prev_by_key[key] = rec

        if abstract:
            prev_has_abs_keys.add(key)
        else:
            if pub_dt and within_days(pub_dt, 3):
                prev_no_abs_recent3_keys.add(key)

    print(f"✅ 昨日缓存：{len(prev_by_key)} 条；有摘要 {len(prev_has_abs_keys)}；需重试 {len(prev_no_abs_recent3_keys)}")
    return prev_by_key, prev_has_abs_keys, prev_no_abs_recent3_keys

# ================== RSS 收集 ==================

def read_feed_list(path: Path) -> list[str]:
    if not path.exists():
        raise FileNotFoundError(f"RSS 源文件不存在: {path}")
    with path.open("r", encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip()]

def collect_rss_records(prev_by_key, prev_has_abs_keys, prev_no_abs_recent3_keys):
    urls = read_feed_list(FEED_LIST_FILE)
    today_records = {}
    crossref_fallback_done = set()

    for feed_url in urls:
        print(f"\n📡 RSS: {feed_url}")
        feed = parse_rss_feed(feed_url)
        source_title = feed.feed.get("title", feed_url)

        is_sd_special = feed_url in SD_SPECIAL_URLS
        special_limit = SD_SPECIAL_LIMITS.get(feed_url, 0)
        special_taken = 0
        feed_added = 0

        if is_sd_special:
            print(f" ✅ ScienceDirect特殊策略：抓最新 {special_limit} 条；pub_date 统一写抓取日期的前一天 {SD_ANCHOR_DATE} (UTC)")

        for entry in feed.entries:
            if is_sd_special:
                if special_taken >= special_limit:
                    break
                pub_date = SD_ANCHOR_DT
                published_str = pub_date.strftime("%Y-%m-%d %H:%M:%S %Z")
            else:
                pub_date = get_entry_pub_date(entry)
                if not in_feed_date_window(feed_url, pub_date):
                    continue
                published_str = pub_date.strftime("%Y-%m-%d %H:%M:%S %Z")

            title = get_entry_title(entry)
            if should_drop_by_title(title):
                continue

            link = entry.get("link") or ""
            desc_html = get_entry_description_html(entry)
            doi = extract_doi_from_entry(entry)
            key = record_key(doi, link)

            # ✅ 昨日复用不挡作者补全
            reused_prev = False
            base_prev = None
            if key in prev_has_abs_keys:
                reused_prev = True
                base_prev = prev_by_key.get(key, {}).copy()

                rec = {**base_prev, "must_have_abstract": False}
                if rec.get("pub_date") is None and pub_date is not None:
                    rec["pub_date"] = pub_date
                if not (rec.get("published_str") or "").strip() and published_str:
                    rec["published_str"] = published_str

                rec["rss_pub_date"] = pub_date
                rec["rss_published_str"] = published_str
                rec["_drop"] = False

                if (rec.get("last_author") or "").strip():
                    today_records[key] = rec
                    feed_added += 1
                    _dbg_author(f" [AUTHOR] reuse-yesterday ✅ {rec.get('last_author')} (kept) | key={key}")
                    if is_sd_special:
                        special_taken += 1
                    continue
                else:
                    today_records[key] = rec
                    feed_added += 1
                    _dbg_author(f" [AUTHOR] reuse-yesterday ⚠️ empty -> will try refill via RSS/API | key={key}")

            if reused_prev and key in today_records:
                r = today_records[key]
                r["title"] = title
                r["link"] = link
                r["source"] = source_title
                r["doi"] = doi
                r["pub_date"] = r.get("pub_date") or pub_date
                r["published_str"] = (r.get("published_str") or "").strip() or published_str
            else:
                r = None

            abstract = (r.get("abstract") or "").strip() if r else ""
            abstract_source = (r.get("abstract_source") or "").strip() if r else ""

            last_author = (r.get("last_author") or "").strip() if r else ""
            last_author_source = (r.get("last_author_source") or "").strip() if r else ""
            author_needs_api = bool(r.get("author_needs_api")) if r else False

            if is_oup_nsr(source_title, link) or is_pnas(source_title, link):
                author_needs_api = True
            else:
                if not last_author:
                    la, trace = extract_last_author_from_entry(
                        entry,
                        source_title=source_title,
                        link=link,
                        desc_html=desc_html,
                    )
                    if la:
                        last_author = la
                        last_author_source = "rss"
                        _dbg_author(f" [AUTHOR] rss ✅ {last_author} via {trace} | {source_title}")
                    else:
                        author_needs_api = True
                        _dbg_author(f" [AUTHOR] rss ❌ not found -> mark author_needs_api | {source_title}")

            if not abstract and is_cellpress_inpress_any(source_title, link):
                abstract = clean_html_text(desc_html)
                abstract_source = "rss_cell"
            elif not abstract and is_oup_nsr(source_title, link):
                abs_txt = extract_oup_abstract_from_rss(desc_html)
                if abs_txt:
                    abstract = abs_txt
                    abstract_source = "rss_oup"
            elif not abstract and is_nature_record(source_title, link):
                abs_txt = extract_nature_abstract_from_rss(desc_html, title)
                if abs_txt:
                    abstract = abs_txt
                    abstract_source = "rss_nature"
            elif not abstract and is_pnas(source_title, link):
                abs_txt = extract_pnas_abstract_from_rss(desc_html, title)
                if abs_txt:
                    abstract = abs_txt
                    abstract_source = "rss_pnas_summary"
            elif not abstract and is_trusted_rss_abstract_source(feed_url, source_title, link):
                abs_txt = extract_rss_description_abstract(desc_html, title)
                if abs_txt:
                    abstract = abs_txt
                    abstract_source = "rss_description"

            must_have_abstract = (key in prev_no_abs_recent3_keys) or bool(r.get("must_have_abstract")) if r else (key in prev_no_abs_recent3_keys)

            out = {
                "title": title,
                "link": link,
                "source": source_title,
                "published_str": published_str,
                "pub_date": pub_date,
                "doi": doi,
                "last_author": (last_author or "").strip(),
                "last_author_source": (last_author_source or "").strip(),
                "author_needs_api": bool(author_needs_api),
                "abstract": (abstract or "").strip(),
                "abstract_source": (abstract_source or "").strip(),
                "must_have_abstract": bool(must_have_abstract),
                "rss_pub_date": pub_date,
                "rss_published_str": published_str,
                "_drop": False,
            }

            today_records[key] = out
            feed_added += 1

            if is_sd_special:
                special_taken += 1

        if is_sd_special:
            print(f" ✅ 特殊源实际收录：{special_taken}/{special_limit} 条（标题过滤/去重后可能少于limit）")

        fallback_meta = CROSSREF_FALLBACK_FEEDS.get(feed_url)
        fallback_done_key = fallback_meta.get("issn") if fallback_meta else ""
        if fallback_meta and fallback_done_key not in crossref_fallback_done:
            print(
                f"  Checking Crossref completeness channel for {fallback_meta['journal']} "
                f"({fallback_done_key}); RSS added {feed_added} record(s)"
            )
            fallback_records = query_crossref_fallback_records(feed_url)
            added = 0
            for base in fallback_records:
                key = record_key(base.get("doi", ""), base.get("link", ""))
                normalized_title = re.sub(r"[^0-9a-z]+", " ", (base.get("title") or "").casefold()).strip()
                matching_key = next(
                    (
                        existing_key
                        for existing_key, existing in today_records.items()
                        if normalized_title
                        and re.sub(
                            r"[^0-9a-z]+",
                            " ",
                            (existing.get("title") or "").casefold(),
                        ).strip()
                        == normalized_title
                    ),
                    "",
                )
                if key in today_records or matching_key:
                    existing_key = key if key in today_records else matching_key
                    existing = today_records.pop(existing_key)
                    for field, value in base.items():
                        if field == "doi" or existing.get(field) in (None, ""):
                            existing[field] = value
                    today_records[key] = existing
                    continue
                rec = merge_crossref_fallback_record(base, prev_by_key, prev_has_abs_keys, prev_no_abs_recent3_keys)
                today_records[key] = rec
                added += 1
            crossref_fallback_done.add(fallback_done_key)
            print(f"  Crossref fallback added {added}/{len(fallback_records)} records")

    return today_records

def carry_over_prev_with_abstract(today_records, prev_by_key, prev_has_abs_keys):
    moved = 0
    for key in prev_has_abs_keys:
        rec = prev_by_key.get(key)
        if not rec:
            continue
        pub_dt = rec.get("pub_date")
        if pub_dt and within_days(pub_dt, 2):
            if key not in today_records:
                today_records[key] = {**rec, "must_have_abstract": False}
                moved += 1
    print(f"✅ 搬运昨日（2天内且有摘要）：{moved} 条")

def build_retry_records(prev_by_key, prev_no_abs_recent3_keys, today_records):
    retry = []
    for key in prev_no_abs_recent3_keys:
        if key in today_records:
            continue
        rec = prev_by_key[key].copy()
        rec["must_have_abstract"] = True
        if rec.get("pub_date"):
            retry.append(rec)
    print(f"✅ 重试列表（昨日3天内无摘要 & 今日RSS未出现）：{len(retry)} 条")
    return retry

# ================== 摘要补全 + Wiley 日期复核（recent5 规则） ==================

def enrich_with_html_then_api(records: list[dict]):
    # ✅ 改动：Nature 若作者为空，也进入 HTML 阶段（即使已有摘要）
    need_html = any(
        (
            ("nature.com" in (r.get("link","").lower()) and not (r.get("last_author") or "").strip())
            or
            ((("nature.com" in (r.get("link","").lower())) or ("rsc.org" in (r.get("link","").lower())) or ("pubs.rsc.org" in (r.get("link","").lower())))
             and not (r.get("abstract") or "").strip())
        )
        for r in records
    )

    if need_html:
        print("\n🔧 HTML阶段：抓 Nature/RSC（headless适配）...（Nature作者为空也会尝试从页面源码抓最后作者）")
        with sync_playwright() as p:
            browser = launch_browser(p)
            context = browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/123.0.0.0 Safari/537.36"
                ),
                viewport={"width": 1400, "height": 900},
            )
            page = context.new_page()

            for r in records:
                ll = (r.get("link") or "").lower()
                is_nature = "nature.com" in ll
                is_rsc = ("rsc.org" in ll) or ("pubs.rsc.org" in ll)

                need_this = False
                if is_nature and not (r.get("last_author") or "").strip():
                    need_this = True
                if (is_nature or is_rsc) and not (r.get("abstract") or "").strip():
                    need_this = True

                if not need_this:
                    continue

                abs_txt, abs_src, nature_la = get_html_abstract_and_nature_author(page, r.get("link", ""))

                if abs_txt and not (r.get("abstract") or "").strip():
                    r["abstract"] = abs_txt.strip()
                    r["abstract_source"] = abs_src

                # ✅ 新增规则：Nature 作者为空 -> 用页面源码 contentInfo.authors[-1]
                if is_nature and not (r.get("last_author") or "").strip() and nature_la:
                    r["last_author"] = nature_la.strip()
                    r["last_author_source"] = "nature_html"
                    _dbg_author(f" [AUTHOR] html ✅ {r['last_author']} via nature_html(contentInfo.authors[-1])")

            browser.close()

    crossref_cache: dict[str, dict] = {}
    pubmed_cache: dict[str, dict] = {}
    openalex_cache: dict[str, dict] = {}
    s2_cache: dict[str, dict] = {}
    elsevier_cache: dict[str, dict] = {}
    reader_blocked_hosts: set[str] = set()
    reader_host_attempts: dict[str, int] = {}

    print(f"\n🔧 API阶段：补全剩余摘要 + Wiley日期复核（canonical在最近{WILEY_CANONICAL_RECENT_DAYS}天内则不改RSS；否则drop）...")
    for r in records:
        doi = (r.get("doi") or "").strip()

        pii = extract_sciencedirect_pii(r.get("link", ""))
        if pii and (not doi or not (r.get("abstract") or "").strip()):
            info = elsevier_cache.get(pii)
            if info is None:
                info = query_elsevier_pii_info(pii)
                elsevier_cache[pii] = info
            if not doi and (info.get("doi") or "").strip():
                doi = info["doi"].strip()
                r["doi"] = doi
            if not (r.get("abstract") or "").strip() and (info.get("abstract") or "").strip():
                r["abstract"] = info["abstract"].strip()
                r["abstract_source"] = "elsevier_api"

        # Wiley 日期复核（仅对已入池的 Wiley：即RSS已是昨天/前天）
        if doi and is_wiley_record(r.get("source",""), r.get("link",""), doi):
            if r.get("rss_pub_date") in ("", None):
                r["rss_pub_date"] = r.get("pub_date")
            if not (r.get("rss_published_str") or "").strip():
                r["rss_published_str"] = r.get("published_str","") or ""

            rss_dt = r.get("rss_pub_date")

            info = crossref_cache.get(doi)
            if info is None:
                info = query_crossref_info(doi)
                crossref_cache[doi] = info
            canonical_dt = info.get("canonical_pub_date")

            if not canonical_dt:
                info2 = pubmed_cache.get(doi)
                if info2 is None:
                    info2 = query_pubmed_info(doi)
                    pubmed_cache[doi] = info2
                canonical_dt = info2.get("canonical_pub_date")

            if canonical_dt:
                if within_days(canonical_dt, WILEY_CANONICAL_RECENT_DAYS):
                    r["pub_date"] = rss_dt
                    r["published_str"] = r.get("rss_published_str") or ""
                    r["_drop"] = False
                else:
                    r["_drop"] = True
            else:
                r["pub_date"] = rss_dt
                r["published_str"] = r.get("rss_published_str") or ""
                r["_drop"] = False

            if not (r.get("abstract") or "").strip():
                abs_txt = (info.get("abstract") or "").strip()
                if abs_txt:
                    r["abstract"] = abs_txt
                    r["abstract_source"] = "crossref"

            if not (r.get("last_author") or "").strip() and (r.get("author_needs_api") or is_oup_nsr(r.get("source",""), r.get("link","")) or is_pnas(r.get("source",""), r.get("link",""))):
                last_author = (info.get("last_author") or "").strip()
                if last_author:
                    r["last_author"] = last_author
                    r["last_author_source"] = "crossref"
                    _dbg_author(f" [AUTHOR] api ✅ {last_author} via crossref (wiley-fast)")

        if doi and not (r.get("last_author") or "").strip() and (r.get("author_needs_api") or is_oup_nsr(r.get("source",""), r.get("link","")) or is_pnas(r.get("source",""), r.get("link",""))):
            last_author, a_src = get_last_author_via_apis(doi, crossref_cache, openalex_cache, s2_cache)
            if last_author:
                r["last_author"] = last_author
                r["last_author_source"] = a_src
                _dbg_author(f" [AUTHOR] api ✅ {last_author} via {a_src}")

        current_abstract = (r.get("abstract") or "").strip()
        provisional_rss = (r.get("abstract_source") or "") in {"rss_nature", "rss_pnas_summary"}
        if current_abstract and not provisional_rss:
            continue

        if doi:
            aggressive = is_acs_energy_letters(r.get("source",""), r.get("link",""))
            abs_txt, src = get_abstract_via_apis(doi, aggressive=aggressive)
            if abs_txt and (not current_abstract or len(abs_txt.strip()) > len(current_abstract)):
                r["abstract"] = abs_txt.strip()
                r["abstract_source"] = src

        if (r.get("abstract") or "").strip():
            continue

        link = (r.get("link") or "").strip()
        host = urlsplit(link).netloc.lower()
        attempts = reader_host_attempts.get(host, 0)
        if not link or host in reader_blocked_hosts or attempts >= THIRD_PARTY_READER_MAX_PER_HOST:
            continue
        reader_host_attempts[host] = attempts + 1
        reader_info = query_third_party_reader_abstract(link, r.get("title", ""))
        if reader_info.get("blocked"):
            reader_blocked_hosts.add(host)
            print(f" [READER] blocked by challenge page; disabling host for this run: {host}")
            continue
        reader_abstract = (reader_info.get("abstract") or "").strip()
        if reader_abstract:
            r["abstract"] = reader_abstract
            r["abstract_source"] = reader_info.get("source", "jina_reader")

# ================== 导出（只保留9列） ==================

def print_missing_abstract_report(records: list[dict]):
    missing = [r for r in records if not (r.get("abstract") or "").strip()]
    if not missing:
        print("\nAbstract completeness: 100%")
        return

    counts: dict[str, int] = {}
    for r in missing:
        source = (r.get("source") or "(unknown source)").strip()
        counts[source] = counts.get(source, 0) + 1
    print(f"\nMissing abstracts: {len(missing)}/{len(records)}")
    for source, count in sorted(counts.items(), key=lambda item: (-item[1], item[0])):
        print(f" - {source}: {count}")
    if any(extract_sciencedirect_pii(r.get("link", "")) for r in missing) and not ELSEVIER_API_KEY:
        print(" Info: configure ELSEVIER_API_KEY for complete ScienceDirect abstracts; public APIs remain enabled as fallback.")


def _record_fill_score(record: dict) -> int:
    fields = [
        "title",
        "link",
        "source",
        "published_str",
        "pub_date",
        "doi",
        "last_author",
        "abstract",
        "abstract_source",
    ]
    return sum(
        1
        for field in fields
        if record.get(field) is not None
        and (not isinstance(record.get(field), str) or record.get(field).strip())
    )


def merge_duplicate_records(records: list[dict]) -> list[dict]:
    """Merge by DOI and attach DOI-less copies through an unambiguous URL."""
    dois_by_link: dict[str, set[str]] = {}
    for record in records:
        doi = normalize_doi(record.get("doi", "")) or normalize_doi(record.get("link", ""))
        link = normalize_link((record.get("link") or "").strip()).lower()
        if doi and link:
            dois_by_link.setdefault(link, set()).add(doi)

    groups: dict[str, list[dict]] = {}
    for index, record in enumerate(records):
        item = record.copy()
        doi = normalize_doi(item.get("doi", "")) or normalize_doi(item.get("link", ""))
        link = normalize_link((item.get("link") or "").strip()).lower()
        if doi:
            item["doi"] = doi
            key = f"doi:{doi}"
        else:
            known_dois = dois_by_link.get(link, set()) if link else set()
            if len(known_dois) == 1:
                doi = next(iter(known_dois))
                item["doi"] = doi
                key = f"doi:{doi}"
            elif len(known_dois) > 1:
                # A shared landing page must not collapse distinct papers.
                key = f"row:{index}"
            else:
                key = f"url:{link}" if link else f"row:{index}"
        groups.setdefault(key, []).append(item)

    merged = []
    for items in groups.values():
        items = sorted(items, key=_record_fill_score, reverse=True)
        base = items[0].copy()
        for other in items[1:]:
            for field in (
                "title",
                "link",
                "source",
                "published_str",
                "doi",
                "last_author",
                "last_author_source",
                "abstract",
                "abstract_source",
            ):
                if not (base.get(field) or "").strip():
                    value = other.get(field)
                    if not isinstance(value, str) or value.strip():
                        base[field] = value
            if base.get("pub_date") is None and other.get("pub_date") is not None:
                base["pub_date"] = other.get("pub_date")
            base["must_have_abstract"] = bool(base.get("must_have_abstract")) or bool(
                other.get("must_have_abstract")
            )
        canonical_doi = normalize_doi(base.get("doi", "")) or normalize_doi(base.get("link", ""))
        if canonical_doi:
            base["doi"] = canonical_doi
        merged.append(base)
    return merged

def export_records(today_records: dict):
    if not today_records:
        print("⚠️ 没有记录可导出。")
        return

    source_records = list(today_records.values())
    merged_records = merge_duplicate_records(source_records)
    if len(merged_records) != len(source_records):
        print(f"🧹 DOI去重：合并 {len(source_records) - len(merged_records)} 条重复记录")
    df_all = pd.DataFrame(merged_records)

    keep_cols = [
        "title",
        "link",
        "source",
        "published_str",
        "pub_date",
        "doi",
        "last_author",
        "abstract",
        "abstract_source",
        "must_have_abstract",
        "discovery_date",
    ]

    df = df_all.loc[:, [c for c in keep_cols if c in df_all.columns]]
    for c in keep_cols:
        if c not in df.columns:
            df[c] = ""

    df["pub_date"] = pd.to_datetime(df["pub_date"], utc=True, errors="coerce")

    for col in ["title", "link", "source", "published_str", "doi", "last_author", "abstract", "abstract_source"]:
        df[col] = df[col].fillna("").astype(str)

    df["must_have_abstract"] = df["must_have_abstract"].fillna(False).astype(bool).astype(int)

    df = df.sort_values(by="pub_date")
    df = df[keep_cols]

    df.to_csv(TODAY_CSV, index=False, encoding="utf-8-sig")
    print(f"\n✅ 导出：{len(df)} 条 -> {TODAY_CSV}")

# ================== 主流程 ==================

def main():
    print("▶ spider_abstract_1216_wiley_recent5_keep_rss.py 启动")
    print(f"▶ CI={IS_CI}, HEADLESS={HEADLESS}, CHANNEL='{BROWSER_CHANNEL or 'playwright-chromium'}'")
    print(f"▶ 目标日期(UTC)：{sorted(TARGET_DATES)}")
    print(f"▶ Wiley复核规则：canonical_date 在最近{WILEY_CANONICAL_RECENT_DAYS}天内 => 保持RSS日期；否则 drop")
    print(f"▶ 昨日CSV：{YESTERDAY_CSV}")
    print(f"▶ 今日输出：{TODAY_CSV}")
    print(f"▶ DEBUG_AUTHOR={DEBUG_AUTHOR}")
    print("▶ ScienceDirect 特殊源限制 + pub_date写抓取日期的前一天：")
    for k, v in SD_SPECIAL_LIMITS.items():
        print(f" - {k} -> latest {v}, pub_date={SD_ANCHOR_DATE} (UTC)")

    prev_by_key, prev_has_abs_keys, prev_no_abs_recent3_keys = load_yesterday_cache(YESTERDAY_CSV)

    today_records = collect_rss_records(prev_by_key, prev_has_abs_keys, prev_no_abs_recent3_keys)

    carry_over_prev_with_abstract(today_records, prev_by_key, prev_has_abs_keys)

    records_list = list(today_records.values())
    enrich_with_html_then_api(records_list)

    records_list = merge_duplicate_records(records_list)
    today_records = {record_key(r.get("doi",""), r.get("link","")): r for r in records_list}

    drop_keys = [k for k, r in today_records.items() if r.get("_drop")]
    for k in drop_keys:
        today_records.pop(k, None)
    if drop_keys:
        print(f"🧹 Wiley复核：canonical_date 非最近{WILEY_CANONICAL_RECENT_DAYS}天 -> 丢弃 {len(drop_keys)} 条")

    retry_records = build_retry_records(prev_by_key, prev_no_abs_recent3_keys, today_records)
    if retry_records:
        enrich_with_html_then_api(retry_records)
        added = 0
        for r in retry_records:
            if not (r.get("abstract") or "").strip():
                continue
            if r.get("_drop"):
                continue
            k = record_key(r.get("doi",""), r.get("link",""))
            today_records[k] = r
            added += 1
        print(f"✅ 重试成功加入今日：{added} 条（失败的不加入 / Wiley过旧的不加入）")

    drop = [k for k, r in today_records.items() if r.get("must_have_abstract") and not (r.get("abstract") or "").strip()]
    for k in drop:
        today_records.pop(k, None)
    if drop:
        print(f"🧹 丢弃 must_have_abstract 且无摘要：{len(drop)} 条")

    print_missing_abstract_report(list(today_records.values()))
    export_records(today_records)

if __name__ == "__main__":
    main()

