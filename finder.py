"""Podcast contact finder.

For each podcast: find its RSS feed, check it is still active, collect contact
emails from the feed and the show's website, match the company on Companies
House, and give a UK email-rules (PECR) verdict.

Usage:
    python finder.py input.csv -o results
Input CSV columns: show (required), url (optional), host (optional).
Companies House key: sent by the cloud proxy, or set COMPANIES_HOUSE_API_KEY.
"""

import argparse
import csv
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from lxml import etree

ACTIVE_DAYS = 45
TIMEOUT = 15
# One honest identity. Sites that refuse it are reported, not worked around.
UA = "Mozilla/5.0 (compatible; PodcastContactFinder/1.0)"
CH_API = "https://api.company-information.service.gov.uk"
ITUNES_NS = "http://www.itunes.com/dtds/podcast-1.0.dtd"
CONTENT_NS = "http://purl.org/rss/1.0/modules/content/"

HOSTING_DOMAINS = (
    "buzzsprout.com", "anchor.fm", "spotify.com", "podbean.com", "libsyn.com",
    "captivate.fm", "acast.com", "apple.com", "redcircle.com", "spreaker.com",
    "simplecast.com", "megaphone.fm", "transistor.fm", "podomatic.com",
    "riverside.com", "riverside.fm", "kajabi.com", "rss.com", "podnews.net",
    "youtube.com", "google.com", "soundcloud.com", "audioboom.com",
    "omny.fm", "art19.com", "pinecast.com", "fireside.fm", "squarespace.com",
    # link-in-bio, newsletter and show-page platforms: their pages carry the platform's
    # own addresses (privacy@linktr.ee, GDPR contacts), not the show's
    "linktr.ee", "linktree.com", "flow.page", "beacons.ai", "bio.link", "linkin.bio",
    "carrd.co", "substack.com", "podpage.com", "podcastpage.io", "podcast.show",
    "podcasts.com", "blubrry.com", "podbean.com", "castos.com", "captivate.fm",
    "linkedin.com", "facebook.com", "instagram.com", "x.com", "twitter.com", "tiktok.com",
    "medium.com", "beehiiv.com", "mailchimp.com", "eventbrite.com", "calendly.com",
)
PLATFORM_STEMS = {"audioboom", "acast", "anchor", "buzzsprout", "libsyn", "spotify", "podbean",
                  "captivate", "redcircle", "spreaker", "simplecast", "megaphone", "transistor",
                  "riverside", "omny", "linktree", "substack", "apple", "soundcloud", "blubrry",
                  "podpage", "castos", "iheart", "stitcher", "audible"}
# Sites that republish other people's podcasts; never the show's own feed.
BAD_FEED_DOMAINS = ("booksreader.space", "thebookvoice.com", "player.fm",
                    "podcastaddict.com", "listennotes.com", "podchaser.com")
FREEMAIL = ("gmail.com", "googlemail.com", "hotmail.com", "hotmail.co.uk",
            "outlook.com", "live.com", "live.co.uk", "yahoo.com", "yahoo.co.uk",
            "icloud.com", "me.com", "aol.com", "protonmail.com", "proton.me",
            "btinternet.com")
JUNK_EMAIL = re.compile(
    r"(\.(png|jpe?g|gif|webp|svg)$|example\.|domain\.com|email\.com|sentry|"
    r"wixpress|noreply|no-reply|donotreply|privacy@anchor|"
    r"@(anchor|buzzsprout|libsyn|captivate|acast|podbean|spotify|redcircle|"
    r"spreaker|simplecast|megaphone|transistor|riverside|kajabi|rss)\.)",
    re.I)
# Placeholder addresses left in website templates and form builders (filler@godaddy.com,
# yourname@..., user@...): never a real contact.
PLACEHOLDER_EMAIL = re.compile(
    r"^(filler|yourname|your\.?name|your\.?email|youremail|name|user|username|someone|somebody|"
    r"firstname|first\.last|firstname\.lastname|john\.?doe|jane\.?doe|test|sample|"
    r"placeholder|xxx+)@"
    r"|@(godaddy|wix|squarespace|weebly|mysite|yoursite|yourdomain|yourcompany|company|"
    r"website|site|test|sample|placeholder)\.(com|net|org)$", re.I)
ROLE_PREFIX = ("info", "hello", "contact", "enquiries", "enquiry", "admin",
               "office", "support", "team", "mail", "sales", "help", "studio",
               "podcast", "press", "media", "marketing", "accounts", "clients",
               "recruitment", "general", "connect", "succeed", "ops", "operations",
               "booking", "bookings", "guests", "guest", "inquiries", "inquiry",
               "partnerships", "sponsors", "sponsorship", "editor", "producer", "events")
AVOID_LOCAL = re.compile(
    r"(support|legal|privacy|finance|payroll|purchasing|procurement|orders|gdpr|dpo|dataprotection|data\.?protection|compliance|billing|"
    r"invoices?|accounts?payable|careers?|jobs|recruit(ing|ment)?|hr|abuse|webmaster|"
    r"unsubscribe|bounce|postmaster|noreply|security|copyright|dmca|orders?|returns)([._-]|$)", re.I)
# Production companies, studios and networks that publish their own address in shows they make
PRODUCER_DOMAIN = re.compile(
    r"(productions?|podcasting|podcastproduction|podproduction|podcaststudio|podstudio|"
    r"podcastediting|podwheels|launchpod|lowerstreet|proudmouth|podsquad|podfly|"
    r"dragonsflightstudio|podcastco|podcastfactory)", re.I)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
CO_NUM_RE = re.compile(
    r"(?:company|registration|registered|reg\.?|crn)[^0-9A-Za-z]{0,3}"
    r"(?:no\.?|number|num\.?|#)?\s*(?:in\s+england[^0-9]{0,40})?[:.\s]*"
    r"((?:SC|NI|OC|SO|NC)?\d{6,8})\b", re.I)
US_ENTITY_RE = re.compile(
    r"\b([A-Z0-9][A-Za-z0-9&'.\- ]{1,50}?,?\s(?:LLC|L\.L\.C\.|Inc\.?|Incorporated|"
    r"Corp\.?|Corporation|PLLC|LLP|P\.C\.))(?![A-Za-z])")
CO_NAME_RE = re.compile(
    r"\b([A-Z0-9][A-Za-z0-9&'.\- ]{1,60}?\s(?:Limited|Ltd\.?|LLP|PLC))\b")
PAGE_HINT = re.compile(
    r"contact|about|privacy|legal|terms|imprint|guest|team|work-with|"
    r"sponsor|podcast|get-in-touch|enquir", re.I)
TOP_PAGE = re.compile(r"contact|get-in-touch|enquir|about|team|work-with", re.I)
LEGAL_PAGE = re.compile(r"privacy|legal|terms|imprint", re.I)
PRODUCER_HINT = re.compile(
    r"(produced by|production by|edited by|editing by|our producer|"
    r"podcast production|in association with)[^.\n]{0,80}", re.I)
AGENCY_HINT = re.compile(
    r"(marketing agency|digital agency|pr agency|creative agency|seo agency|"
    r"social media agency|branding agency|content agency)", re.I)


session = requests.Session()
session.headers["User-Agent"] = UA


RETRY_HOSTS = ("company-information.service.gov.uk", "itunes.apple.com", "dns.google")


def get(url, **kw):
    """GET a URL; returns the response on 200, else None. http:// links are
    tried as https:// first (most sites support it, some networks block http).
    429 (too many requests) is retried with a pause everywhere; Companies House,
    Apple and DNS lookups also retry 403, which they send when rate limiting."""
    tries = [url]
    if url.startswith("http://"):
        tries.insert(0, "https://" + url[7:])
    patient = any(h in url for h in RETRY_HOSTS)
    get.last_status[url] = None
    for attempt in range(5 if patient else 2):
        wait = 2
        for u in tries:
            try:
                r = session.get(u, timeout=TIMEOUT, allow_redirects=True, **kw)
                get.last_status[url] = r.status_code
                if r.status_code == 200:
                    return r
                if r.status_code == 429 or (patient and r.status_code == 403):
                    ra = r.headers.get("Retry-After", "")
                    wait = min(int(ra), 60) if ra.isdigit() else 5 * (attempt + 1)
                    continue
                if r.status_code in (403, 404, 410):
                    return None  # a real refusal; retrying will not help
            except requests.RequestException:
                pass
        if attempt == 1 and not patient:
            break
        time.sleep(wait)
    return None


get.last_status = {}


def domain_of(url_or_email):
    s = url_or_email.split("@")[-1] if "@" in url_or_email and "//" not in url_or_email else urlparse(url_or_email).netloc
    s = s.lower().split(":")[0]
    return s[4:] if s.startswith("www.") else s


NOT_SHOW_SITE = ("youtu.be", "amzn.to", "amazon.com", "amazon.co.uk", "bit.ly", "tinyurl.com",
                 "wikipedia.org", "gov.uk", "nhs.uk", "bbc.co.uk", "zoom.us", "pootle.app",
                 "podtrac.com", "chrt.fm", "pdst.fm", "mgln.ai", "goo.gl", "forms.gle",
                 "threads.net", "wa.me", "ow.ly", "lnkd.in", "github.com", "wordpress.com",
                 # link shorteners, QR-code and link-in-bio services
                 "cutt.ly", "bitly.com", "rb.gy", "t.co", "buff.ly", "shorturl.at", "tiny.cc",
                 "is.gd", "rebrand.ly", "qrco.de", "uniqode.com", "beaconstac.com", "linktr.ee",
                 "beacons.ai", "lnk.bio", "tap.bio", "linkin.bio", "msha.ke", "snipfeed.co",
                 "hoo.be", "bio.link", "flowcode.com", "qr-code-generator.com", "short.io",
                 "smarturl.it", "geni.us", "lnk.to", "ffm.to", "fanlink.to", "pod.link",
                 "calendly.com", "eventbrite.com", "docs.google.com", "drive.google.com",
                 "dropbox.com", "paypal.com", "paypal.me", "venmo.com", "cash.app",
                 "facebook.com", "instagram.com", "linkedin.com", "twitter.com", "x.com",
                 "tiktok.com", "youtube.com", "apple.com", "spotify.com", "google.com")


def registered_domain(d):
    """shop.example.co.uk -> example.co.uk; training.example.com -> example.com."""
    parts = d.split(".")
    n = 3 if len(parts) >= 3 and parts[-2] in ("co", "org", "ac", "gov", "ltd", "plc", "me", "com", "net") \
        and len(parts[-1]) == 2 else 2
    return ".".join(parts[-n:])


def site_from_notes(notes, names=()):
    """The firm's own website when the feed links only to its hosting platform: the domain
    the episode notes link to most (subdomains counted together). Taken when it shares a word
    with the show, author or owner, or when no other site is linked even half as often
    (guests' sites are usually linked once each)."""
    counts = {}
    for u in re.findall(r"https?://[^\s\"'<>)\]]+", notes or ""):
        d = domain_of(u)
        if not d or is_hosting(u) or any(d == x or d.endswith("." + x) for x in NOT_SHOW_SITE):
            continue
        r = registered_domain(d)
        counts[r] = counts.get(r, 0) + 1
    if not counts:
        return ""
    ranked = sorted(counts.items(), key=lambda kv: -kv[1])
    top, n = ranked[0]
    second = ranked[1][1] if len(ranked) > 1 else 0
    label = re.sub(r"[^a-z]", "", top.split(".")[0])
    words = {w for t in names for w in re.findall(r"[a-z]{4,}", (t or "").lower())
             if w not in {"podcast", "show", "with", "from", "limited", "solicitors"}}
    if any(w in label for w in words) or (n >= 2 and second * 2 <= n):
        return "https://" + top
    return ""


def is_hosting(url):
    d = domain_of(url)
    return any(d == h or d.endswith("." + h) for h in HOSTING_DOMAINS)


def norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


# ---------------------------------------------------------------- emails

def decode_cfemail(hexstr):
    try:
        key = int(hexstr[:2], 16)
        return "".join(chr(int(hexstr[i:i + 2], 16) ^ key)
                       for i in range(2, len(hexstr), 2))
    except ValueError:
        return ""


HOSTING_EMAIL_DOMAINS = ("acast.com", "anchor.fm", "buzzsprout.com", "libsyn.com", "captivate.fm",
                         "podbean.com", "spotify.com", "redcircle.com", "spreaker.com", "simplecast.com",
                         "megaphone.fm", "transistor.fm", "riverside.fm", "kajabi.com", "rss.com",
                         "omny.fm", "audioboom.com", "art19.com", "soundcloud.com", "podigee.io",
                         "beehiiv.com", "substack.com", "fireside.fm", "pinecast.com", "castos.com",
                         "linktr.ee", "linktree.com", "flow.page", "beacons.ai", "podpage.com",
                         "blubrry.com", "podcast.show", "apple.com", "privaterelay.appleid.com")


def is_hosting_email(e):
    dom = e.split("@")[-1].lower()
    return any(dom == h or dom.endswith("." + h) for h in HOSTING_EMAIL_DOMAINS)


# Regulators and government bodies named in privacy policies ("complain to the ICO at ...")
REGULATOR_EMAIL = re.compile(
    r"@(?:[a-z0-9-]+\.)*(?:gov|gov\.uk|mil|ico\.org\.uk|fca\.org\.uk|ofcom\.org\.uk|"
    r"sra\.org\.uk|asa\.org\.uk|ftc\.gov|edpb\.europa\.eu|europa\.eu)$", re.I)


def extract_emails(text):
    if not text:
        return set()
    t = re.sub(r"\s*[\[(]\s*at\s*[\])]\s*", "@", text, flags=re.I)
    t = re.sub(r"\s*[\[({]\s*(?:dot|dotted|period)\s*[\]})]\s*", ".", t, flags=re.I)
    # plain-word form: "jane at acme dot com"
    t = re.sub(r"\b([A-Za-z0-9._%+-]+)\s+at\s+([A-Za-z0-9-]+(?:\s+dot\s+[A-Za-z0-9-]+)*)\s+dot\s+([a-z]{2,})\b",
               lambda m: f"{m.group(1)}@{re.sub(r'\\s+dot\\s+', '.', m.group(2))}.{m.group(3)}", t)
    found = set()
    for e in EMAIL_RE.findall(t):
        e = e.strip(".").lower()
        if not JUNK_EMAIL.search(e) and not PLACEHOLDER_EMAIL.search(e) \
                and not is_hosting_email(e) and not REGULATOR_EMAIL.search(e):
            found.add(e)
    return found


def emails_from_html(html_text):
    soup = BeautifulSoup(html_text, "lxml")
    found = set()
    for a in soup.select("a[href^=mailto]"):
        href = extract_emails(a["href"][7:].split("?")[0])
        shown = extract_emails(a.get_text(" "))
        # a typo in the link ("mailto:nfo@" under the text "info@") is the site's slip: the
        # address readers see is the published one
        found |= shown if shown and not (shown & href) else href
    for el in soup.select("[data-cfemail]"):
        found |= extract_emails(decode_cfemail(el["data-cfemail"]))
    for a in soup.select("a[href*='/cdn-cgi/l/email-protection#']"):
        found |= extract_emails(decode_cfemail(a["href"].split("#")[-1]))
    found |= extract_emails(soup.get_text(" "))
    return found, soup


# ---------------------------------------------------------------- feed

def find_feed(show, country="gb"):
    r = get("https://itunes.apple.com/search",
            params={"term": show, "media": "podcast", "entity": "podcast",
                    "country": country, "limit": 10})
    if not r:
        return None
    target = norm(show)
    best, best_score = None, 0
    for res in r.json().get("results", []):
        name = norm(res.get("collectionName"))
        if not res.get("feedUrl") or any(
                b in domain_of(res["feedUrl"]) for b in BAD_FEED_DOMAINS):
            continue
        if name == target:
            score = 3
        elif target in name or name in target:
            score = 2
        else:
            overlap = len(set(re.findall(r"\w+", show.lower())) &
                          set(re.findall(r"\w+", res["collectionName"].lower())))
            score = 1 if overlap >= 2 else 0
        recent = res.get("releaseDate", "")
        if score > best_score or (score == best_score and score and
                                  recent > (best or {}).get("releaseDate", "")):
            best, best_score = res, score
    if not best:
        return None
    return {"feed": best["feedUrl"], "apple": best.get("collectionViewUrl"),
            "apple_name": best.get("collectionName"),
            "apple_artist": best.get("artistName"), "match": best_score,
            "release": best.get("releaseDate", "")}


def apple_lookup(url):
    """Exact feed for an Apple Podcasts link (…/id123456789)."""
    m = re.search(r"podcasts\.apple\.com/.*?id(\d{5,})", url or "")
    if not m:
        return None
    r = get("https://itunes.apple.com/lookup", params={"id": m.group(1), "entity": "podcast"})
    for res in (r.json().get("results", []) if r else []):
        if res.get("feedUrl"):
            return {"feed": res["feedUrl"], "apple": res.get("collectionViewUrl"),
                    "apple_name": res.get("collectionName"),
                    "apple_artist": res.get("artistName"), "match": 3,
                    "release": res.get("releaseDate", "")}
    return None


def guess_feed_from_url(url):
    if not url:
        return None
    m = re.search(r"buzzsprout\.com/(\d+)", url)
    if m:
        return f"https://feeds.buzzsprout.com/{m.group(1)}.rss"
    if re.search(r"\.(rss|xml)$|/feed/?$|/rss/?$", url):
        return url
    return None


def parse_feed(url):
    r = get(url)
    if not r:
        return None
    try:
        root = etree.fromstring(r.content, etree.XMLParser(recover=True))
    except (etree.XMLSyntaxError, ValueError):
        return None
    if root is None:
        return None
    ch = root.find("channel")
    if ch is None:
        return None
    ns = {"itunes": ITUNES_NS, "content": CONTENT_NS}
    txt = lambda el, path: (el.findtext(path, namespaces=ns) or "").strip()
    items = []
    for it in ch.findall("item")[:200]:
        try:
            when = parsedate_to_datetime(txt(it, "pubDate"))
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            when = None
        body = " ".join(filter(None, [txt(it, "description"),
                                      txt(it, "content:encoded"),
                                      txt(it, "itunes:summary")]))
        items.append({"title": txt(it, "title"), "date": when, "body": body})
    dated = sorted([i for i in items if i["date"]], key=lambda i: i["date"],
                   reverse=True)
    recent = dated[:5] if dated else items[:5]
    notes = " ".join([txt(ch, "description"), txt(ch, "itunes:summary")] +
                     [BeautifulSoup(i["body"], "lxml").get_text(" ")
                      for i in recent])
    return {
        "title": txt(ch, "title"),
        "link": txt(ch, "link"),
        "author": txt(ch, "itunes:author"),
        "owner_name": txt(ch, "itunes:owner/itunes:name"),
        "owner_email": txt(ch, "itunes:owner/itunes:email").lower(),
        "latest_title": recent[0]["title"] if recent else "",
        "latest_date": recent[0]["date"] if recent and recent[0]["date"] else None,
        "episode_count": len(items),
        "notes": notes,
        "new_feed": txt(ch, "itunes:new-feed-url"),
    }


# ---------------------------------------------------------------- website

def crawl_site(url, max_pages=8, extra=()):
    out = {"emails": {}, "co_numbers": set(), "co_names": set(),
           "pages": [], "blocked": False, "text": ""}
    home = get(url)
    if not home:
        out["blocked"] = True
        return out
    base = home.url
    site = domain_of(base)
    queue, seen = [base], set()
    candidates = [u for u in extra if domain_of(u) == site]
    for path in ("/contact", "/contact-us", "/about", "/privacy-policy", "/privacy"):
        candidates.append(urljoin(base, path))
    first = True
    while queue and len(seen) < max_pages:
        u = queue.pop(0)
        if u in seen:
            continue
        seen.add(u)
        r = home if first else get(u)
        first = False
        if not r or "html" not in r.headers.get("content-type", "html"):
            continue
        found, soup = emails_from_html(r.text)
        for e in found:
            out["emails"].setdefault(e, u)
        text = soup.get_text(" ")
        out["text"] += " " + text[:20000]
        # Guests' firms ("In conversation with Jo Bloggs from Acme Ltd") are not the show's company
        text = re.sub(r"[^.\n]{0,120}\b(in conversation with|joined by|interview with|interviews|"
                      r"speaks? (to|with)|talks? (to|with)|chats? with|featuring|our guest|guest is|"
                      r"welcomes?)\b[^.\n]{0,160}", " ", text, flags=re.I)
        # "Website by Frank Holmes Ltd" names the designer, not the show's company
        text = re.sub(r"(website|web site|site|web design|designed|built|developed|powered|hosted|"
                      r"seo|marketing)\s*(by|:)[^.\n|]{0,80}", " ", text, flags=re.I)
        out["co_numbers"] |= {n.upper() for n in CO_NUM_RE.findall(text)}
        out["co_names"] |= {re.sub(r"\s+", " ", n).strip()
                            for n in CO_NAME_RE.findall(text)}
        out["pages"].append(u)
        if u == base or u == home.url:
            found_links = []
            for a in soup.select("a[href]"):
                href = urljoin(base, a["href"].split("#")[0])
                if domain_of(href) == site and (
                        PAGE_HINT.search(href) or PAGE_HINT.search(a.get_text())):
                    if href not in queue and href not in seen and href not in found_links:
                        found_links.append(href)
            # Contact, about and legal pages first; episode and article pages rarely list emails
            # and used to use up the page budget before /contact was reached.
            ordered = sorted(found_links + [c for c in candidates if c not in found_links],
                             key=lambda h: (0 if TOP_PAGE.search(h) else 1 if LEGAL_PAGE.search(h) else 2))
            queue.extend(ordered)
    return out


# ---------------------------------------------------------------- companies house

def ch_get(path, **params):
    auth = None
    key = os.environ.get("COMPANIES_HOUSE_API_KEY")
    if key and key != "proxy-injected":
        auth = (key, "")
    for attempt in range(4):
        try:
            r = requests.get(CH_API + path, params=params, auth=auth, timeout=TIMEOUT)
            if r.status_code == 200:
                return r.json()
            if r.status_code != 429:
                return None
        except requests.RequestException:
            pass
        time.sleep(5 * (attempt + 1))  # rate limited (600 requests per 5 minutes)
    return None


CH_WEB = "https://find-and-update.company-information.service.gov.uk"
_ch_api_ok = None  # None until the first API call tells us whether a key is available


def ch_api_works():
    global _ch_api_ok
    if _ch_api_ok is None:
        auth = None
        key = os.environ.get("COMPANIES_HOUSE_API_KEY")
        if key and key != "proxy-injected":
            auth = (key, "")
        try:
            r = requests.get(CH_API + "/company/00000006", auth=auth, timeout=TIMEOUT)
            _ch_api_ok = r.status_code not in (401, 403)
        except requests.RequestException:
            _ch_api_ok = False
        if not _ch_api_ok:
            print("Companies House API key not available here: using the public website instead",
                  file=sys.stderr)
    return _ch_api_ok


WEB_TYPES = {"private limited company": "ltd", "public limited company": "plc",
             "limited liability partnership": "llp",
             "private limited by guarantee without share capital": "private-limited-guarant-nsc",
             "private limited by guarantee without share capital, use of 'limited' exemption":
                 "private-limited-guarant-nsc-limited-exemption",
             "private unlimited company": "private-unlimited",
             "limited partnership": "limited-partnership",
             "scottish partnership": "scottish-partnership"}


def ch_web_profile(number):
    """Same fields as the API, read from the public Companies House website."""
    r = get(f"{CH_WEB}/company/{number}")
    if not r:
        return None
    soup = BeautifulSoup(r.text, "lxml")
    title = soup.title.get_text(strip=True) if soup.title else ""
    name = title.split(" overview")[0].strip()
    st = soup.find(id="company-status")
    ty = soup.find(id="company-type")
    status = st.get_text(" ", strip=True).lower() if st else ""
    status = {"active": "active", "dissolved": "dissolved"}.get(status, status.replace(" ", "-"))
    ctype = ty.get_text(" ", strip=True).lower() if ty else ""
    officers = []
    o = get(f"{CH_WEB}/company/{number}/officers")
    if o:
        os_ = BeautifulSoup(o.text, "lxml")
        for i in range(1, 51):
            n = os_.find(id=f"officer-name-{i}")
            if not n:
                break
            tag = os_.find(id=f"officer-status-tag-{i}")
            if not tag or tag.get_text(strip=True).lower() == "active":
                officers.append(n.get_text(" ", strip=True))
    return {"number": number, "name": name, "status": status,
            "type": WEB_TYPES.get(ctype, ctype), "officers": list(dict.fromkeys(officers)),
            "via": "public website"}


def ch_profile(number):
    number = number.upper()
    if number.isdigit():
        number = number.zfill(8)
    if not ch_api_works():
        return ch_web_profile(number)
    p = ch_get(f"/company/{number}")
    if not p:
        return None
    officers = ch_get(f"/company/{number}/officers", items_per_page=50) or {}
    return {
        "number": p.get("company_number"),
        "name": p.get("company_name"),
        "status": p.get("company_status"),
        "type": p.get("type"),
        "officers": [o.get("name", "") for o in officers.get("items", [])
                     if not o.get("resigned_on")],
    }


def ch_search_exact(name):
    name = re.sub(r"['’]s\b", "", name)
    if not ch_api_works():
        r = get(f"{CH_WEB}/search/companies", params={"q": name})
        items = []
        if r:
            for li in BeautifulSoup(r.text, "lxml").select("#results li")[:5]:
                a = li.find("a")
                if a and "/company/" in a.get("href", ""):
                    items.append({"title": a.get_text(" ", strip=True),
                                  "company_number": a["href"].rstrip("/").split("/")[-1]})
        res = {"items": items}
    else:
        res = ch_get("/search/companies", q=name, items_per_page=5) or {}
    target = norm(re.sub(r"\b(limited liability partnership|limited|ltd|llp|l\.l\.p|plc)\b\.?", "", name, flags=re.I))
    for item in res.get("items", []):
        title = norm(re.sub(r"\b(limited liability partnership|limited|ltd|llp|l\.l\.p|plc)\b\.?", "",
                            item.get("title", ""), flags=re.I))
        if title and title == target:
            return item.get("company_number")
    return None


GENERIC_CO_WORDS = {"podcast", "podcasts", "the", "co", "pty", "uk", "company", "group", "media",
                    "services", "solutions", "consulting", "holdings", "digital", "studio", "studios",
                    "and", "of", "a", "my", "our", "your", "limited", "ltd", "llp", "plc", "web", "design"}


def plausible_company_name(name):
    if any(st in norm(name) for st in PLATFORM_STEMS):
        return False  # "Audioboom Limited" in a footer is the host platform, not the show's firm
    words = [w for w in re.findall(r"[A-Za-z0-9&']+", name)]
    core = [w for w in words if w.lower() not in GENERIC_CO_WORDS]
    return bool(core) and len(" ".join(core)) >= 4 and not name.strip().startswith(".")


def match_company(site, hint_names):
    """Return (profile, how) using numbers on the site, names on the site,
    then the site's domain name as a last guess."""
    for num in sorted(site["co_numbers"]):
        prof = ch_profile(num)
        if prof:
            site["matched_src"] = site.get("co_src", {}).get(num, "")
            return prof, f"number {num} on website"
    # Page text often runs into the name ("Follow us Acme Ltd"), so try the
    # name's last 6..2 words, longest first. Keep an inactive match only as
    # a fallback in case an active one turns up.
    tried, fallback = set(), None
    stems = {norm(d.split(".")[0]) for d in site.get("domains", [])}

    def domain_first(n):
        core = norm(re.sub(r"\b(limited liability partnership|limited|ltd|llp|l\.l\.p|plc)\b\.?", "", n, flags=re.I))
        hit = any(len(st) >= 4 and (st in core or (len(core) >= 4 and core in st)) for st in stems)
        return (0 if hit else 1, len(n))
    for raw in sorted(site["co_names"], key=domain_first):
        words = raw.split()
        for n in range(min(len(words), 6), 1, -1):
            name = " ".join(words[-n:])
            if name.lower() in tried or len(tried) > 30:
                continue
            tried.add(name.lower())
            if not plausible_company_name(name):
                continue
            num = ch_search_exact(name)
            if not num:
                continue
            prof = ch_profile(num)
            if prof and prof["status"] == "active":
                site["matched_src"] = site.get("co_src", {}).get(raw, "")
                return prof, f"name '{name}' on website"
            fallback = fallback or (prof, f"name '{name}' on website")
            break  # a longer name matched; shorter endings are less specific
    # A name-only guess that finds only a dissolved or closed firm is probably the wrong firm:
    # report "no company found" rather than a misleading SKIP.
    for name in hint_names:
        if not name or len(name) < 5 or name.lower() in GENERIC_CO_WORDS \
                or any(st in norm(name) for st in PLATFORM_STEMS):
            continue
        num = ch_search_exact(name)
        if num:
            prof = ch_profile(num)
            if prof and prof["status"] == "active":
                return prof, f"name match on '{name}' (unconfirmed)"
    return None, ""


# ---------------------------------------------------------------- mail checks

COMPANY_WORDS = re.compile(
    r"\b(llc|l\.l\.c|inc|incorporated|corp|corporation|co|company|ltd|limited|llp|pllc|plc|p\.c|"
    r"group|partners|associates|advisors|advisers|financial|wealth|law|legal|firm|realty|"
    r"consulting|solutions|services|agency|media|studios?|productions?|network|podcasts?|show|"
    r"radio|team|enterprises?|holdings|capital|management|marketing|academy|institute|"
    r"foundation|club|hq|official|the|solicitors|accountants|accountancy|recruitment|dental|"
    r"clinic|estates?|properties|property|lettings|homes|international|uk|global|trust|"
    r"council|university|college|school|charity|centre|center|systems|technologies|tech|"
    r"digital|labs?|works|collective|hub|insights|training|coaching|planning|planners?|"
    r"partnership|manager|retirement|insurance|investments?|advisory|ventures|brands|builders|"
    r"consultants|consultancy|roofing|landscaping|construction|contractors|software|logistics|"
    r"nerds|geeks|guys|experts|pros|crew|squad|therapy|medical|healthcare|wellness|nation)\b", re.I)


def looks_like_person(name):
    """True for 'Jane Smith', 'Dr. Jane Smith, CFP'; False for 'Smith Wealth Group LLC'."""
    n = re.sub(r",.*$", "", (name or "").strip())          # drop ", CFP" style suffixes
    n = re.sub(r"^(dr|mr|mrs|ms|mx|prof)\.?\s+", "", n, flags=re.I)
    words = re.findall(r"[A-Za-z][A-Za-z'.\-]*", n)
    if not 2 <= len(words) <= 4 or COMPANY_WORDS.search(n) or re.search(r"[&@/|:0-9]", n):
        return False
    if re.search(r"'s\b|\u2019s\b", n) or words[0].lower().rstrip(".") in ("st", "saint", "mr", "mrs", "ms"):
        return False  # "Raven's Nest", "St Helens Chamber"
    return all(w[0].isupper() for w in words if len(w) > 2)


ENTITY_STOP = {"llc", "inc", "corp", "corporation", "incorporated", "pllc", "llp", "the", "and",
               "of", "company", "group", "services", "solutions", "partners", "associates",
               "podcast", "show", "media", "llc.", "inc.", "pc", "co", "us", "usa", "america",
               "american", "national", "global", "international", "financial", "law", "firm"}


ENTITY_LEAD = {"a", "an", "this", "information", "conditions", "terms", "copyright", "privacy",
               "policy", "rights", "reserved", "all", "contact", "about", "home", "menu", "site",
               "website", "page", "disclaimer", "disclosures", "notice", "legal", "c", "if",
               "our", "we", "by", "for", "from", "with", "and", "or", "to", "at", "is", "are",
               "copyrighted", "visit", "call", "email", "owned", "operated", "provided", "see"}


def clean_entity(name):
    """'2026 The Acme Group, LLC' -> 'The Acme Group, LLC'; 'is copyrighted by Acme, Inc.' ->
    'Acme, Inc.': drop the page words that run into the name (years, the copyright sign,
    lowercase words, 'Information', 'Conditions' ...). Blank when only the suffix is left."""
    words = name.replace("\u00a9", " ").replace("(c)", " ").replace("(C)", " ").split()
    # a sentence ending inside the match ("... James. Acme, LLC") starts the name afresh
    for i, w in enumerate(words[:-1]):
        if re.fullmatch(r"[A-Za-z]{3,}[.!?:]", w) and not re.fullmatch(r"(?i)(inc|corp|co|ltd|bros|mrs|sen|rep|gov|mtn|ave)\.", w):
            words = words[i + 1:] if i + 1 < len(words) else words
            break
    while words and (re.fullmatch(r"[\d\-\u2013,.]+", words[0]) or not words[0][:1].isupper()
                     and not words[0][:1].isdigit()
                     or words[0].lower().strip(",.:") in ENTITY_LEAD):
        words.pop(0)
    out = " ".join(words)
    rest = re.sub(r",?\s*(LLC|L\.L\.C\.|Inc\.?|Incorporated|Corp\.?|Corporation|PLLC|LLP|P\.C\.)$",
                  "", out).strip(" ,")
    return out if re.search(r"[A-Za-z]{2,}", rest) else ""


def us_entity_belongs(name, show, feed, host, domains):
    """A US entity name seen on the site counts only when it shares a distinctive word with
    the show's own domain, title, feed author or host (not a vendor, client or big firm
    named in a privacy policy or footer)."""
    words = {w for w in re.findall(r"[a-z]{3,}", name.lower()) if w not in ENTITY_STOP}
    if not words:
        return False
    ours = " ".join([show, feed.get("title", ""), feed.get("author", ""),
                     feed.get("owner_name", ""), host or ""]).lower()
    our_words = {w for w in re.findall(r"[a-z]{3,}", ours) if w not in ENTITY_STOP}
    stems = {d.split(".")[0] for d in domains}
    return bool(words & our_words) or any(w in st for w in words if len(w) >= 4 for st in stems)


def pick_host(given, author, owner_name, show_title="", owner_email=""):
    """The person who hosts the show. Feed author and owner fields often hold the company
    or show name; prefer a field that looks like a person's name."""
    if given and given.strip():
        return given.strip(), ""
    for cand in (author, owner_name):
        cand = re.sub(r",\s*[A-Z][A-Za-z.]{1,6}(\s*,\s*[A-Z][A-Za-z.]{1,6})*$", "", (cand or "").strip())
        parts = re.split(r"\s*(?:&|\band\b|\+|/|\|)\s*", cand)
        # a name that is part of the show title ("Acme Training" of "Acme Training
        # Podcast") is the firm's or the show's, not the host's
        in_title = bool(norm(cand)) and norm(cand) in norm(show_title)
        if in_title:
            # kept only with support: the owner's address uses the name (jane.doe@), or the
            # title says "Name's ..." or "... with Name"
            local = (owner_email or "").split("@")[0].lower()
            words = [w.lower() for w in re.findall(r"[A-Za-z]{3,}", cand)]
            in_title = not (any(w in local for w in words) or
                            re.search(re.escape(cand) + r"['\u2019]s\b|\bwith\s+" + re.escape(cand),
                                      show_title or "", re.I))
        if any(looks_like_person(p) for p in parts) and not in_title:
            # "Jim & Jane Doe" stays whole; "Jane Doe | Doe Law Group" keeps the person
            if len(parts) > 1 and not COMPANY_WORDS.search(cand):
                return cand, ""
            return next(p for p in parts if looks_like_person(p)).strip(), ""
    fallback = (owner_name or author or "").strip()
    return "", (f"host not named in the feed (feed lists \"{fallback}\", a company or show name)"
                if fallback else "host not named in the feed")


def brand_words(*texts):
    """Words of a show name or domain (4+ letters): an address built from them is the
    show's or the firm's own, not a person's (theshowname@, show.name.here@)."""
    out = set()
    for t in texts:
        for w in re.findall(r"[a-z]{3,}", (t or "").lower()):
            if w not in {"the", "and", "with", "for", "your", "com", "net", "org", "www"}:
                out.add(w)
    return out


BUSINESS_LOCAL = re.compile(r"enterprise|group|media|studio|consult|llc|holdings|ventures|"
                            r"productions|solutions|services|agency|company|books|realty|"
                            r"academy|podcast|radio|network")


def is_brand_local(local, brand):
    letters = re.sub(r"[^a-z]", "", local.lower())
    if BUSINESS_LOCAL.search(letters):
        return True
    hits = [w for w in brand if len(w) >= 4 and w in letters]
    return bool(hits) and (len("".join(hits)) * 2 >= len(letters) or len(hits) >= 2)


def contact_first_name(email, host="", brand=()):
    """First name of the person an address belongs to, when the address shows it:
    the host's own address -> the host's first name; sam.lee@ / ana.g@ -> Sam / Ana.
    Blank for shared inboxes (info@, podcast@) and for addresses that do not show a name."""
    local = email.split("@")[0].lower()
    if any(local == p or local.startswith(p + ".") for p in ROLE_PREFIX) or AVOID_LOCAL.match(local):
        return ""
    hw = re.findall(r"[A-Za-z]{2,}", re.sub(r"^(dr|mr|mrs|ms|mx|prof)\.?\s+", "", host or "",
                                             flags=re.I)) if looks_like_person(host) else []
    host_first = host_first_name(host or "")
    if host_first and len(host_first) >= 3 and host_first.lower() in local:
        return host_first
    # j.doe@ / jdoe@ for Jane Doe: the host's initial and surname
    if host_first and len(hw) >= 2 and len(hw[-1]) >= 3 and \
            re.fullmatch(re.escape(host_first[0].lower()) + r"[._\-]?" + re.escape(hw[-1].lower()) + r"\d*",
                         local):
        return host_first
    if is_brand_local(local, brand):
        return ""
    m = re.match(r"([a-z]{3,})[._\-]", local)
    if m and m.group(1) not in {"the", "mrs", "miss", "team", "podcast", "show"} | set(brand):
        return m.group(1).title()
    return ""


def host_first_name(host):
    """'Dr. Jane Smith, CFP' -> 'Jane'. Blank unless the host is a person with a usable first
    name (not an initial like 'L.', not a firm)."""
    if not looks_like_person(host):
        return ""
    words = re.sub(r"^(dr|mr|mrs|ms|mx|prof)\.?\s+", "", host.strip(), flags=re.I).split()
    first = words[0].strip(",") if words else ""
    return first if len(re.sub(r"[^A-Za-z]", "", first)) >= 2 and not first.endswith(".") else ""


def short_show_name(title):
    """A show name short enough for an email: drop taglines after ':', ' - ', '|' and
    ' with <host>', and bracketed parts. Unchanged when it is already short."""
    t = re.sub(r"\s*[\(\[][^)\]]*[\)\]]", "", (title or "").strip())
    t = re.sub(r"[®™©]", "", t).strip()
    if len(t) <= 40:
        return t
    for sep in (r"\s*:\s+", r"\s+[-–—|]\s+", r"\s+\|\s*", r"\s+with\s+[A-Z]"):
        head = re.split(sep, t, maxsplit=1)[0].strip()
        if 3 <= len(head) < len(t) and len(head.split()) >= 1:
            t = head
            if len(t) <= 40:
                break
    return t


US_STATES = {"AL": "Central", "AK": "Alaska", "AZ": "Mountain (no DST)", "AR": "Central",
             "CA": "Pacific", "CO": "Mountain", "CT": "Eastern", "DE": "Eastern", "DC": "Eastern",
             "FL": "Eastern", "GA": "Eastern", "HI": "Hawaii", "ID": "Mountain", "IL": "Central",
             "IN": "Eastern", "IA": "Central", "KS": "Central", "KY": "Eastern", "LA": "Central",
             "ME": "Eastern", "MD": "Eastern", "MA": "Eastern", "MI": "Eastern", "MN": "Central",
             "MS": "Central", "MO": "Central", "MT": "Mountain", "NE": "Central", "NV": "Pacific",
             "NH": "Eastern", "NJ": "Eastern", "NM": "Mountain", "NY": "Eastern", "NC": "Eastern",
             "ND": "Central", "OH": "Eastern", "OK": "Central", "OR": "Pacific", "PA": "Eastern",
             "RI": "Eastern", "SC": "Eastern", "SD": "Central", "TN": "Central", "TX": "Central",
             "UT": "Mountain", "VT": "Eastern", "VA": "Eastern", "WA": "Pacific", "WV": "Eastern",
             "WI": "Central", "WY": "Mountain"}
# First three ZIP digits -> state, to confirm an address ("Austin, TX 78701") is real
ZIP3 = [(5, 5, "NY"), (6, 9, "PR"), (10, 27, "MA"), (28, 29, "RI"), (30, 38, "NH"), (39, 49, "ME"),
        (50, 59, "VT"), (60, 69, "CT"), (70, 89, "NJ"), (100, 149, "NY"), (150, 196, "PA"),
        (197, 199, "DE"), (200, 205, "DC"), (206, 219, "MD"), (220, 246, "VA"), (247, 268, "WV"),
        (270, 289, "NC"), (290, 299, "SC"), (300, 319, "GA"), (320, 349, "FL"), (350, 369, "AL"),
        (370, 385, "TN"), (386, 397, "MS"), (398, 399, "GA"), (400, 427, "KY"), (430, 459, "OH"),
        (460, 479, "IN"), (480, 499, "MI"), (500, 528, "IA"), (530, 549, "WI"), (550, 567, "MN"),
        (569, 569, "DC"), (570, 577, "SD"), (580, 588, "ND"), (590, 599, "MT"), (600, 629, "IL"),
        (630, 658, "MO"), (660, 679, "KS"), (680, 693, "NE"), (700, 715, "LA"), (716, 729, "AR"),
        (730, 749, "OK"), (750, 799, "TX"), (800, 816, "CO"), (820, 831, "WY"), (832, 838, "ID"),
        (840, 847, "UT"), (850, 865, "AZ"), (870, 884, "NM"), (885, 885, "TX"), (889, 898, "NV"),
        (900, 961, "CA"), (967, 968, "HI"), (970, 979, "OR"), (980, 994, "WA"), (995, 999, "AK")]
ADDRESS_RE = re.compile(r"\b([A-Z]{2}),?\s+(\d{5})(?:-\d{4})?\b")


def us_state(text):
    """The state of the business address on the site: 'City, ST 12345' where the ZIP code
    belongs to that state. The most frequent one wins; blank when none is found."""
    counts = {}
    for st, z in ADDRESS_RE.findall(text or ""):
        if st not in US_STATES:
            continue
        z3 = int(z[:3])
        if any(lo <= z3 <= hi and zs == st for lo, hi, zs in ZIP3):
            counts[st] = counts.get(st, 0) + 1
    return max(counts, key=counts.get) if counts else ""


def has_mx(domain, cache={}):
    if domain not in cache:
        r = get("https://dns.google/resolve", params={"name": domain, "type": "MX"})
        cache[domain] = bool(r and r.json().get("Answer"))
    return cache[domain]


def rank_emails(cands, company_domains, host_names=(), brand=(), host=""):
    # only names of people: a feed owner field like "Acme Partnership" would otherwise make
    # every acme...@ address look like the host's own
    host_parts = {p.lower() for h in host_names if looks_like_person(h or "")
                  for p in re.findall(r"[A-Za-z]{3,}", h or "")}
    # the colleague check uses only the chosen host (a person), not feed owner fields
    person_parts = {p.lower() for h in ([host] if host else []) if looks_like_person(h)
                    for p in re.findall(r"[A-Za-z]{3,}", h or "")}
    ranked = []
    for email, info in cands.items():
        local, dom = email.split("@", 1)
        score = {"rss_owner": 3, "website": 2, "episode_notes": 2}.get(info["source"], 1)
        hosts_own = bool(person_parts) and any(p in local.lower() for p in person_parts)
        # the feed owner's address, or an address found only on the feed owner's site, at a
        # firm other than the show's own (a producer, network or marketing partner)
        def ours(d):
            return any(d == c or d.endswith("." + c) or c.endswith("." + d) for c in company_domains)
        other_firm_owner = company_domains and dom not in FREEMAIL and not hosts_own and \
            not ours(dom) and (info["source"] == "rss_owner" or info["source"] == "website"
                               and not ours(domain_of(info.get("where") or "")))
        if other_firm_owner:
            score -= 2  # feed owner at another firm's domain: often the producer, not the host
        if dom in company_domains:
            score += 2
        is_role = any(local == p or local.startswith(p + ".") for p in ROLE_PREFIX)
        if not is_role:
            score += 1
        if host_parts and any(p in local for p in host_parts):
            score += 2  # the host's own address
        if AVOID_LOCAL.match(local):
            score -= 3  # support@, legal@, privacy@, careers@ ...: below hello@ / info@
        producer = PRODUCER_DOMAIN.search(dom) or (dom in FREEMAIL and PRODUCER_DOMAIN.search(local))
        if producer and not (company_domains and dom in company_domains):
            score -= 2
        if dom in FREEMAIL:
            score -= 2
        # A named address that is not the host's: a colleague at the same business
        # (only when the host is a known person, and not for the show's or firm's own address)
        colleague = bool(person_parts) and not is_role and not AVOID_LOCAL.match(local) and \
            not any(p in local for p in host_parts) and len(re.sub(r"[^a-z]", "", local)) >= 2 \
            and not is_brand_local(local, set(brand) | brand_words(dom.rsplit(".", 1)[0])) \
            and not any(re.fullmatch(p[0] + r"[._\-]?" + p2 + r"\d*", local.lower())
                        for p in person_parts for p2 in person_parts if p != p2)
        if info["source"] == "episode_notes" and dom not in company_domains:
            continue  # usually a guest's or sponsor's address, not the show's
        mx = has_mx(dom)
        if not mx:
            continue  # domain cannot receive mail (often a scraping typo)
        ranked.append({"email": email, "source": info["source"],
                       "note": ("looks like a podcast producer, studio or network address, not the "
                                "show's own business; prefer another address"
                                if producer and not (company_domains and dom in company_domains) else
                                "role address for support, legal or privacy, not business enquiries"
                                if AVOID_LOCAL.match(local) else
                                ("feed owner at a different domain from the show's site; may be a "
                                 "producer or network, confirm" if info["source"] == "rss_owner" else
                                 "found on another firm's site (the feed owner's), not the show's "
                                 "own; may be a producer, network or marketing partner, confirm")
                                if other_firm_owner else
                                "named address that is not the host's; may belong to a colleague, "
                                "address the email to its owner or find the host's own"
                                if colleague else ""),
                       "where": info["where"], "kind": "generic" if is_role else "named",
                       "freemail": dom in FREEMAIL, "mx": mx, "score": score})
    return sorted(ranked, key=lambda x: -x["score"])


# ---------------------------------------------------------------- verdicts

CORPORATE_TYPES = {"ltd", "plc", "llp", "private-limited-guarant-nsc",
                   "private-limited-guarant-nsc-limited-exemption",
                   "private-unlimited", "private-limited-shares-section-30-exemption",
                   "scottish-partnership", "royal-charter"}


def pecr_verdict(prof, how):
    if not prof:
        return "HOLD: no company found (may be sole trader, needs consent)"
    if prof["status"] != "active":
        return f"SKIP: company {prof['status']}"
    if prof["type"] not in CORPORATE_TYPES:
        return f"CHECK: company type {prof['type']}"
    if "unconfirmed" in how:
        return "CHECK: company matched by name only, confirm it runs the show"
    if "not the show's own site" in how:
        return "CHECK: company found on another firm's website (producer or network?), confirm it runs the show"
    return "OK: active corporate subscriber"


def host_is_officer(host_names, officers):
    for h in host_names:
        parts = [p for p in re.findall(r"[A-Za-z]+", h or "") if len(p) > 2]
        if len(parts) < 2:
            continue
        sur = parts[-1].upper()
        for o in officers:
            if o.upper().startswith(sur + ",") and parts[0].upper() in o.upper():
                return o
    return None


# ---------------------------------------------------------------- main

def process(row, country="uk"):
    show = row["show"].strip()
    given_url = (row.get("url") or "").strip()
    out = {"show": show, "input_url": given_url, "issues": []}

    feed_url = guess_feed_from_url(given_url)
    exact = apple_lookup(given_url)
    if exact:
        feed_url = exact["feed"]
        out["apple"] = exact["apple"]
    apple = exact or find_feed(show, "us" if country == "us" else "gb")
    if apple and (not feed_url or apple["match"] >= 2):
        feed_url = feed_url or apple["feed"]
        out["apple"] = apple.get("apple")
    feed = parse_feed(feed_url) if feed_url else None
    if apple and feed is None and apple["feed"] != feed_url:
        feed = parse_feed(apple["feed"])
    if feed and feed.get("new_feed") and feed["new_feed"] != feed_url:
        moved = parse_feed(feed["new_feed"])  # the show moved host and said so in its old feed
        if moved:
            feed_url, feed = feed["new_feed"], moved
    if feed and exact and feed["latest_date"] and \
            (datetime.now(timezone.utc) - feed["latest_date"]).days > ACTIVE_DAYS:
        # Apple sometimes still lists a show's old feed; a newer feed under the same name wins.
        alt = find_feed(show, "us" if country == "us" else "gb")
        if alt and alt["feed"] != feed_url and alt["match"] >= 2:
            alt_feed = parse_feed(alt["feed"])
            if alt_feed and alt_feed["latest_date"] and alt_feed["latest_date"] > feed["latest_date"]:
                out["issues"].append(f"Apple link points to an old feed ({feed_url}); "
                                     f"used the newer feed with the same name")
                feed_url, feed = alt["feed"], alt_feed
    out["feed"] = feed_url
    if not feed:
        code = get.last_status.get(feed_url) if feed_url else None
        if code in (401, 403, 429, 503):
            # The host's site refuses automated visits. Do not get round it: use what Apple
            # publishes about the show (latest release date, artist) and say so.
            out["issues"].append(f"feed refused the tool (HTTP {code}) at {feed_url}; "
                                 "latest episode date taken from Apple; check the site by hand")
        else:
            out["issues"].append("feed not found")
        latest = None
        if apple and apple.get("release"):
            try:
                latest = datetime.fromisoformat(apple["release"].replace("Z", "+00:00"))
            except ValueError:
                latest = None
        link = ""
        if feed_url and code in (401, 403, 429, 503):
            pu = urlparse(feed_url)
            link = f"{pu.scheme}://{pu.netloc}/" if not is_hosting(feed_url) else ""
        feed = {"title": (apple or {}).get("apple_name", ""), "link": link,
                "author": (apple or {}).get("apple_artist", "") or "", "owner_name": "",
                "owner_email": "", "latest_title": "", "latest_date": latest,
                "episode_count": 0, "notes": ""}

    # activity
    if feed["latest_date"]:
        days = (datetime.now(timezone.utc) - feed["latest_date"]).days
        out["latest_episode"] = feed["latest_date"].date().isoformat()
        out["days_since"] = days
        out["active"] = days <= ACTIVE_DAYS
    else:
        out["active"] = None
    out["latest_title"] = feed["latest_title"]
    out["host"], host_note = pick_host(row.get("host"), feed["author"], feed["owner_name"],
                                       feed.get("title") or show, feed["owner_email"])
    if host_note:
        out["issues"].append(host_note)

    # candidate emails
    cands = {}
    if feed["owner_email"] and not JUNK_EMAIL.search(feed["owner_email"]) \
            and not PLACEHOLDER_EMAIL.search(feed["owner_email"]) \
            and not is_hosting_email(feed["owner_email"]):
        cands[feed["owner_email"]] = {"source": "rss_owner", "where": feed_url}
    for e in extract_emails(feed["notes"]):
        cands.setdefault(e, {"source": "episode_notes", "where": feed_url})

    # websites to crawl: the show's link, the given URL, the owner's domain
    sites = []
    for u in (feed["link"], given_url):
        if u and u.startswith("http") and not is_hosting(u):
            sites.append(u)
    notes_site = ""
    if not sites:
        # the feed links only to its hosting platform: use the site its episode notes link to
        notes_site = site_from_notes(feed["notes"], [feed.get("title") or show, feed["author"],
                                                     feed["owner_name"], out["host"]])
        if notes_site:
            sites.append(notes_site)
            out["issues"].append(f"website taken from links in the episode notes: {domain_of(notes_site)}")
    od = domain_of(feed["owner_email"]) if feed["owner_email"] else ""
    if od and od not in FREEMAIL and not any(od.endswith(h) for h in HOSTING_DOMAINS):
        sites.append(f"https://{od}")
    merged = {"emails": {}, "co_numbers": set(), "co_names": set(),
              "pages": [], "text": "", "co_src": {}}
    by_domain = {}
    for s in sites:
        by_domain.setdefault(domain_of(s), []).append(s)
    seen_dom = set(by_domain)
    for d, urls in by_domain.items():
        crawl = crawl_site(urls[0], extra=urls[1:])
        if crawl["blocked"]:
            out["issues"].append(f"site blocked or down: {d}")
        for e, where in crawl["emails"].items():
            cands.setdefault(e, {"source": "website", "where": where})
        for k in ("co_numbers", "co_names"):
            merged[k] |= crawl[k]
            for item in crawl[k]:
                merged["co_src"].setdefault(item, d)
        merged["pages"] += crawl["pages"]
        merged["text"] += crawl["text"]
        merged.setdefault("text_by", {})[d] = crawl["text"]
    out["websites"] = sorted(seen_dom)
    merged["domains"] = sorted(seen_dom)

    # company
    if country == "us":
        # The feed owner's domain, when it is another firm's (a producer, network or marketing
        # partner) and not the host's own address, is no evidence of the show's company.
        own = {domain_of(u) for u in (feed["link"], given_url, notes_site)
               if u and u.startswith("http") and not is_hosting(u)}
        host_bits = [w.lower() for w in re.findall(r"[A-Za-z]{3,}", out["host"] or "")]
        owner_local = (feed["owner_email"] or "").split("@")[0].lower()
        skip = {od} if od and own and od not in own and not any(w in owner_local for w in host_bits) \
            else set()
        ent_text = " ".join(t for d, t in merged.get("text_by", {}).items() if d not in skip)
        names = sorted({re.sub(r"\s+", " ", m).strip()
                        for m in US_ENTITY_RE.findall(ent_text)}, key=len)
        out["company"] = None
        # page text often runs into the name, so keep its last 5 words
        names = [re.sub(r"^(?:and|the|by|of|from|at|&)\s+", "", " ".join(n.split()[-5:]), flags=re.I)
                 for n in names]
        names = [c for c in (clean_entity(n) for n in names) if c]
        names = list({n.lower().rstrip("."): n for n in reversed(names)}.values())[::-1]  # one per spelling
        out["us_entity"] = "; ".join(dict.fromkeys(
            [n for n in names if us_entity_belongs(n, show, feed, out["host"], seen_dom - skip)][:3]))
        out["pecr"] = ("US: CAN-SPAM applies (truthful subject and sender, "
                       "postal address, working opt-out)")
        prof, how = None, ""
        out["company_match"] = ""
    else:
        # Names to try on Companies House when the site gives none: the feed's author and owner,
        # and the show title without "podcast"/"show"; exact matches only, active firms only.
        freemail_names = [e.split("@")[0] for e in cands
                          if e.split("@")[-1] in FREEMAIL and re.fullmatch(r"[a-z]{6,}", e.split("@")[0])]
        show_names = freemail_names + [feed.get("author", ""), feed.get("owner_name", ""),
                      re.sub(r"\b(the|podcast|show|with .*)$", "", feed.get("title", "") or show,
                             flags=re.I)]
        prof, how = match_company(merged, [n.strip() for n in show_names if n and n.strip()] +
                                  [d.split(".")[0] for d in seen_dom])
    # The show's own domains come from its feed link or the given page. The feed owner's
    # domain is crawled too, but it is not counted as the show's own: it is often the producer's.
    show_dom = {domain_of(u) for u in (feed["link"], given_url, notes_site)
                if u and u.startswith("http") and not is_hosting(u)}
    src = merged.get("matched_src", "")
    if prof and src and show_dom and src not in show_dom:
        # Company details found only on another firm's site (often the producer or network
        # that owns the feed email), not on the show's own website.
        how += f" (found on {src}, not the show's own site)"
    if country != "us":
        out["company"] = prof
        out["company_match"] = how
    if prof:
        out["host_is_director"] = host_is_officer(
            [out["host"], feed["owner_name"], feed["author"]], prof["officers"])
        if out["host_is_director"] and "unconfirmed" in how:
            how = how.replace("(unconfirmed)", "(host is a director)")
            out["company_match"] = how
        if out["host_is_director"] and "not the show's own site" in how:
            how = re.sub(r" \(found on [^)]*\)", " (host is a director)", how)
            out["company_match"] = how
    if country != "us":
        out["pecr"] = pecr_verdict(prof, how)

    # emails
    if feed["owner_email"] and not has_mx(domain_of(feed["owner_email"])):
        out["issues"].append(
            f"feed email {feed['owner_email']} cannot receive mail (domain has no mail server)")
    brand = brand_words(row.get("show") or "", feed.get("title") or "",
                        *[d.rsplit(".", 1)[0] for d in (show_dom or set())])
    ranked = rank_emails(cands, show_dom or (seen_dom | ({od} if od else set())),
                         [row.get("host") or "", out["host"] or "", feed["owner_name"]], brand,
                         out["host"] or "")
    out["emails"] = ranked
    out["best_email"] = ranked[0]["email"] if ranked and ranked[0]["score"] > 0 else None
    out["contact_first_name"] = contact_first_name(out["best_email"], out["host"], brand) \
        if out["best_email"] else ""
    out["freemail"] = bool(out["best_email"]) and out["best_email"].split("@")[1] in FREEMAIL
    out["short_show"] = short_show_name(feed.get("title") or show)
    if country == "us":
        out["state"] = us_state(merged["text"] + " " + feed["notes"])
        out["time_zone"] = US_STATES.get(out["state"], "")

    # hints for the human / Claude review
    blob = feed["notes"] + " " + merged["text"]
    # "Website by X Digital Agency" style credits are the web designer, not the show's owner
    blob = re.sub(r"(website|web site|site|web design|designed|built|developed|powered|hosted)"
                  r"\s*(by|:)[^.\n|]{0,80}", " ", blob, flags=re.I)
    out["producer_hints"] = sorted({m.group(0).strip()[:120]
                                    for m in PRODUCER_HINT.finditer(feed["notes"])})[:3]
    out["agency_hints"] = sorted({m.group(0).lower()
                                  for m in AGENCY_HINT.finditer(blob)})

    # one-line status
    if out["active"] is False:
        out["status"] = "Skip: inactive"
    elif not out["best_email"]:
        out["status"] = "No email found"
    elif country == "us" or out["pecr"].startswith("OK"):
        out["status"] = "Ready to review"
    else:
        out["status"] = "Check company"
    return out


def to_row(r):
    co = r.get("company") or {}
    return {
        "show": r["show"],
        "status": r["status"],
        "best_email": r.get("best_email") or "",
        "email_source": r["emails"][0]["source"] if r.get("best_email") else "",
        "email_note": r["emails"][0].get("note", "") if r.get("best_email") else "",
        "other_emails": "; ".join(e["email"] for e in r["emails"][1:4]),
        "latest_episode": r.get("latest_episode", ""),
        "latest_date": r.get("latest_episode", ""),
        "days_since": r.get("days_since", ""),
        "latest_title": r.get("latest_title", ""),
        "host": r.get("host", ""),
        "host_first_name": host_first_name(r.get("host") or ""),
        "contact_first_name": r.get("contact_first_name", ""),
        "freemail": "yes" if r.get("freemail") else "",
        "short_show": r.get("short_show", ""),
        "state": r.get("state", ""),
        "time_zone": r.get("time_zone", ""),
        "company": f"{co.get('name')}, {co.get('number')}, {co.get('status')}" if co else "",
        "company_match": r.get("company_match", "") or r.get("us_entity", ""),
        "host_is_director": r.get("host_is_director") or "",
        "pecr": r["pecr"],
        "agency_hints": "; ".join(r["agency_hints"]),
        "producer_hints": "; ".join(r["producer_hints"]),
        "issues": "; ".join(r["issues"]),
        "feed": r.get("feed") or "",
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("input")
    ap.add_argument("-o", "--out", default="results")
    ap.add_argument("-j", "--jobs", type=int, default=6)
    ap.add_argument("--country", choices=["uk", "us"], default="uk",
                    help="uk: Companies House and PECR checks; us: no registry, CAN-SPAM note")
    a = ap.parse_args()
    if os.path.abspath(a.out + ".csv") == os.path.abspath(a.input):
        a.out += "_results"
        print(f"output would overwrite the input list; writing {a.out}.csv and {a.out}.json instead",
              file=sys.stderr)
    with open(a.input, newline="", encoding="utf-8") as f:
        rows = [r for r in csv.DictReader(f) if r.get("show")]

    def safe(row):
        try:
            return process(row, a.country)
        except Exception as e:  # keep the batch going
            return {"show": row["show"], "status": "Error", "issues": [repr(e)],
                    "emails": [], "pecr": "", "agency_hints": [], "producer_hints": []}

    with ThreadPoolExecutor(a.jobs) as pool:
        results = list(pool.map(safe, rows))

    with open(a.out + ".json", "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2, default=str)
    table = [to_row(r) for r in results]
    with open(a.out + ".csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(table[0].keys()))
        w.writeheader()
        w.writerows(table)
    for t in table:
        print(f"{t['status']:<16} {t['show'][:40]:<40} {t['best_email'] or '-':<40} {t['pecr'][:45]}")


if __name__ == "__main__":
    sys.exit(main())
