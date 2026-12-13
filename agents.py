"""Real estate agent finder for the US agent lead task.

Commands
  brokerages  List brokerages from state license data with their active agent counts.
              python agents.py brokerages --state fl --county Orange --min 5 --max 80
              python agents.py brokerages --state tx --county Harris --min 5 --max 80
  roster      List the licensed agents of one brokerage from state license data.
              python agents.py roster --state fl --broker 1060181
  crawl       Read a brokerage's "our agents" page, follow the agent profiles, check each
              agent's own website, and score how under-set-up they look.
              python agents.py crawl https://example-realty.com/agents --state fl --broker 1060181 -o out
  site        Check one website: platform, newsletter, forms, copyright year, social links.
              python agents.py site https://janedoerealtor.com

License data (no emails; names, brokerage, first license date):
  Florida  DBPR public record extracts (regional CSV files, downloaded and cached in data/fl).
  Texas    TREC "Broker and Sales Agent License Holder Information" on data.texas.gov.
Other states: use crawl without --state.

The tool only reads public pages, waits between requests to the same site, and reports
sites that refuse access instead of trying to get round them.
"""

import argparse
import csv
import json
import os
import re
import subprocess
import sys
import time
import copy
import unicodedata
from datetime import date, datetime
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from finder import (FREEMAIL, decode_cfemail, domain_of, emails_from_html,
                    extract_emails, has_mx)

HERE = os.path.dirname(os.path.abspath(__file__))
UA = "Mozilla/5.0 (compatible; AgentContactFinder/1.0)"
TIMEOUT = 20
PER_HOST_DELAY = 1.5        # seconds between requests to the same site
MAX_PROFILES = 60           # agent profile pages followed per brokerage
THIS_YEAR = date.today().year

session = requests.Session()
session.headers["User-Agent"] = UA
_last_hit = {}


def fetch(url):
    """Polite GET: one honest identity, a pause per host, https first."""
    tries = [url]
    if url.startswith("http://"):
        tries.insert(0, "https://" + url[7:])
    for u in tries:
        host = urlparse(u).netloc
        wait = PER_HOST_DELAY - (time.time() - _last_hit.get(host, 0))
        if wait > 0:
            time.sleep(wait)
        _last_hit[host] = time.time()
        try:
            r = session.get(u, timeout=TIMEOUT, allow_redirects=True)
        except requests.RequestException:
            continue
        _last_status[url] = r.status_code
        if r.status_code == 200:
            return r
        if r.status_code in (401, 403, 404, 410, 429):
            return None
    return None


_last_status = {}
REFUSED = (401, 403, 429, 503)


def render(url):
    """Page HTML after JavaScript runs (needs Node Playwright). None on failure."""
    try:
        out = subprocess.run(["node", os.path.join(HERE, "render.js"), url],
                             capture_output=True, text=True, timeout=90)
        return out.stdout if out.returncode == 0 and out.stdout else None
    except (OSError, subprocess.TimeoutExpired):
        return None


# ------------------------------------------------------------------ names

def _ascii(s):
    """'Peña' -> 'pena', 'José' -> 'jose'."""
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()


def norm_name(name):
    """'SMITH, JANE ANN' or 'Jane A. Smith' -> ('jane', 'smith'). Accents are dropped and
    hyphens and apostrophes removed the same way on both sides ('Garcia-Lopez' -> 'garcialopez')."""
    name = re.sub(r"\b(jr|sr|ii|iii|iv|pa|p\.a\.|llc|realtor|broker|cips|gri|abr|crs)\b\.?",
                  " ", _ascii(name).lower())
    if "," in name:
        last, first = name.split(",", 1)
        parts = first.split()
        return (parts[0] if parts else "", re.sub(r"[^a-z]", "", last.split()[-1] if last.split() else ""))
    parts = [re.sub(r"[^a-z\-']", "", p) for p in name.split()]
    parts = [p for p in parts if p]
    if len(parts) < 2:
        return ("", "")
    return (parts[0], re.sub(r"[^a-z]", "", parts[-1]))


# Common English nicknames -> one canonical first name, so "Bill Doe" matches "DOE, WILLIAM".
_NICK_GROUPS = [
    "william bill billy will willie liam", "robert bob bobby rob robbie bert", "richard rick ricky rich dick",
    "james jim jimmy jamie", "john jack johnny jon", "joseph joe joey", "thomas tom tommy",
    "michael mike mikey mick miguel", "christopher chris kit topher", "nicholas nick nicky",
    "anthony tony", "daniel dan danny", "david dave davey", "edward ed eddie ted ned",
    "charles charlie chuck chas", "steven stephen steve stevie", "matthew matt matty",
    "andrew andy drew", "benjamin ben benny", "jonathan jon jonny", "gregory greg",
    "jeffrey jeff geoffrey", "timothy tim timmy", "kenneth ken kenny", "ronald ron ronnie",
    "donald don donnie", "lawrence larry laurence", "gerald gerry jerry", "patrick pat paddy",
    "samuel sam sammy", "alexander alex al xander", "zachary zach zack", "jacob jake",
    "frederick fred freddie", "raymond ray", "douglas doug", "phillip philip phil",
    "katherine kathy kate katie kat katy kathryn catherine cathy kathleen kitty",
    "elizabeth liz lizzie beth betty betsy eliza libby lisa", "margaret maggie meg peggy marge",
    "jennifer jen jenny jenn", "rebecca becky becca", "susan sue susie susi suzanne",
    "patricia pat patty trish tricia", "deborah debbie deb debra", "christine chris chrissy christina tina",
    "victoria vicky tori", "alexandra alex alexis lexi", "samantha sam", "jessica jess jessie",
    "kimberly kim", "cynthia cindy", "pamela pam", "barbara barb barbie", "theresa terry tess teresa",
    "abigail abby", "dorothy dot dottie", "judith judy", "melissa missy mel", "stephanie steph",
    "angela angie", "carolyn carol carrie caroline", "valerie val", "jacqueline jackie",
    "josephine jo josie", "joann jo joanne joanna", "frances fran frannie", "virginia ginny",
    "nicole nikki nicki", "jose pepe", "nathaniel nate nat", "nathan nate", "laura laurie lori", "francisco frank paco", "guillermo memo", "eduardo eddie lalo",
]
NICKNAMES = {}
for _grp in _NICK_GROUPS:
    _words = _grp.split()
    for _w in _words:
        NICKNAMES.setdefault(_w, set()).update(_words)


def name_keys(name):
    """Every (first, last) a person may be filed under: the first name or its nicknames, a
    two-word first name joined ('Jo Ann' -> 'joann'), and each part of a double or hyphenated
    surname ('Perez Ruiz', 'Garcia-Lopez')."""
    raw = re.sub(r"\b(jr|sr|ii|iii|iv|pa|p\.a\.|llc|realtor|broker|cips|gri|abr|crs)\b\.?", " ",
                 _ascii(name).lower())
    if "," in raw:
        last_part, first_part = raw.split(",", 1)
    else:
        words = raw.split()
        if len(words) < 2:
            return set()
        # 'Ana Perez Ruiz': the surname may be one or two words
        first_part, last_part = " ".join(words[:-1]), words[-1]
        if len(words) >= 3:
            first_part, last_part = words[0] + " " + " ".join(words[1:-2]), " ".join(words[-2:])
    fw = [re.sub(r"[^a-z]", "", w) for w in first_part.split()]
    fw = [w for w in fw if w]
    lw = [re.sub(r"[^a-z]", "", w) for w in re.split(r"[\s\-]+", last_part)]
    lw = [w for w in lw if len(w) > 1]
    if not fw or not lw:
        return set()
    firsts = {fw[0]} | ({fw[0] + fw[1]} if len(fw) > 1 else set())
    if "," in raw:
        # an official record ('DOE, JANE ANN'): the person may go by a middle name
        firsts |= {w for w in fw[1:] if len(w) > 2}
    for f in list(firsts):
        firsts |= NICKNAMES.get(f, set())
    lasts = {"".join(lw)} | set(lw)
    return {(f, l) for f in firsts for l in lasts}


def narrow_hits(name, hits):
    """Several people share a name key: prefer the same full surname, then the same first name."""
    if len(hits) <= 1:
        return hits
    f0, l0 = norm_name(name)
    for test in (lambda h: norm_name(h["name"]) == (f0, l0),
                 lambda h: norm_name(h["name"])[1] == l0,
                 lambda h: norm_name(h["name"])[0] == f0):
        narrowed = [h for h in hits if test(h)]
        if len(narrowed) == 1:
            return narrowed
        if narrowed:
            hits = narrowed
    return hits


def match_by_keys(name, records):
    """The one record (dicts with a 'name') that shares a name key with `name`; None if none
    or several match."""
    keys = name_keys(name)
    if not keys:
        return None
    hits = narrow_hits(name, [r for r in records if keys & name_keys(r["name"])])
    return hits[0] if len(hits) == 1 else None


def looks_like_name(text):
    text = (text or "").strip()
    if not (4 <= len(text) <= 40) or any(ch.isdigit() for ch in text):
        return False
    words = text.split()
    if not (2 <= len(words) <= 4):
        return False
    # each word must look like part of a name: "Mary", "O'Neil", "Smith-Jones", "J."
    if not all(re.fullmatch(r"[A-Z][a-zA-Z\-]*(?:'[A-Za-z]{2,}[a-zA-Z\-]*)?\.?|[A-Z]\.?", w) for w in words):
        return False
    bad = {"our", "agents", "agent", "team", "contact", "view", "profile", "about",
           "search", "home", "homes", "listings", "more", "read", "meet", "the",
           "realty", "properties", "sell", "buy", "us", "join", "property", "real",
           "estate", "office", "careers", "blog", "sold", "for", "sale", "all",
           "portal", "online", "your", "owner", "owners", "referral", "referrals",
           "espanol", "español", "en", "login", "log", "sign", "in", "rentals", "rental",
           "management", "services", "service", "apply", "tenant", "tenants", "reviews",
           "testimonials", "faq", "resources", "new", "featured", "communities", "market",
           "report", "privacy", "policy", "terms", "accessibility", "sitemap", "pay", "rent",
           "request", "maintenance", "investors", "commercial", "residential", "luxury",
           "relocation", "mortgage", "calculator", "valuation", "what", "is", "my", "worth",
           "open", "house", "houses", "news", "events", "guide", "buyers", "sellers", "of",
           "toll", "free", "included", "call", "today", "now", "email", "phone", "fax",
           "click", "here", "learn", "get", "started", "welcome", "hours", "location",
           "directions", "map", "follow", "connect", "with", "and", "or", "to", "by", "at",
           "main", "content", "skip", "navigation", "menu", "header", "footer", "plantation",
           "village", "lake", "lakes", "park", "beach", "county", "city", "downtown", "north",
           "south", "east", "west", "island", "springs", "estates", "ranch", "point", "harbor",
           "photo", "photos", "gallery", "tips", "explore", "buying", "selling", "home", "video",
           "videos", "testimonial", "story", "stories", "area", "areas", "neighborhood",
           "neighborhoods", "schools", "school", "living", "relocating", "moving", "featured",
           "properties", "listing", "listings", "recent", "sales", "find", "search", "value",
           "free", "report", "contact", "info", "information", "resources", "links", "partners",
           "lender", "lenders", "vendors", "careers", "join", "team", "agents", "staff", "office",
           "design", "matters", "blog", "insights", "spotlight", "community", "lifestyle"}
    return all(w[0].isupper() for w in words if w[0].isalpha()) and \
        not any(w.lower().strip(".,") in bad for w in words)


# ------------------------------------------------------------------ Florida data

FL_BASE = "https://www2.myfloridalicense.com/sto/file_download/extracts/RE_rgn{}.csv"
FL_DIR = os.path.join(HERE, "data", "fl")


def fl_rows():
    os.makedirs(FL_DIR, exist_ok=True)
    for i in range(1, 15):
        path = os.path.join(FL_DIR, f"RE_rgn{i}.csv")
        fresh = os.path.exists(path) and time.time() - os.path.getmtime(path) < 7 * 86400
        if not fresh:
            r = session.get(FL_BASE.format(i), timeout=120)
            if r.status_code == 200:
                with open(path, "wb") as f:
                    f.write(r.content)
        if not os.path.exists(path):
            continue
        with open(path, newline="", encoding="latin-1") as f:
            for row in csv.reader(f):
                if len(row) >= 23:
                    yield row


def fl_brokerages(county=None, min_agents=1, max_agents=10**6):
    firms, counts = {}, {}
    for r in fl_rows():
        kind, active = r[1], r[15].strip().lower() == "active"
        if kind.startswith("2502") and active:
            firms[r[13]] = {"license": r[13], "name": r[2].strip(), "dba": r[3].strip(),
                            "city": r[8].strip().title(), "county": r[12].strip(),
                            "address": f"{r[5].strip()}, {r[8].strip().title()} FL {r[10].strip()}"}
        elif kind.startswith("2501") and active and r[22].strip():
            counts[r[22].strip()] = counts.get(r[22].strip(), 0) + 1
    out = []
    for lic, f in firms.items():
        n = counts.get(lic, 0)
        if min_agents <= n <= max_agents and (not county or f["county"].lower() == county.lower()):
            out.append({**f, "active_agents": n})
    return sorted(out, key=lambda x: -x["active_agents"])


def fl_roster(broker):
    agents = []
    for r in fl_rows():
        if r[1].startswith("2501") and r[22].strip() == str(broker) and \
                r[15].strip().lower() == "active":
            agents.append({"name": r[2].strip(), "license": r[19].strip() or r[13],
                           "type": r[4].strip(), "first_licensed": r[16].strip(),
                           "city": r[8].strip().title(), "county": r[12].strip(),
                           "brokerage": r[21].strip()})
    return agents


# ------------------------------------------------------------------ Texas data

TX_API = "https://data.texas.gov/resource/s7ft-44qi.json"


def tx_query(**params):
    r = session.get(TX_API, params=params, timeout=60)
    r.raise_for_status()
    return r.json()


def tx_brokerages(county=None, min_agents=1, max_agents=10**6):
    where = "license_type='Sales Agent' AND status='Active' AND related_license_number IS NOT NULL"
    if county:
        where += f" AND upper(county)='{county.upper().replace(chr(39), '')}'"
    rows = tx_query(**{"$select": "related_license_number,related_license_full_name,count(*) AS n",
                       "$where": where, "$group": "related_license_number,related_license_full_name",
                       "$order": "n DESC", "$limit": 5000})
    # A county count hides big firms (a 600-agent brokerage may have 40 agents in one county),
    # so the size filter uses each firm's statewide count.
    statewide = {}
    lics = [r["related_license_number"] for r in rows if int(r["n"]) >= (3 if county else 1)]
    for i in range(0, len(lics), 100):
        chunk = ",".join("'" + l.replace("'", "") + "'" for l in lics[i:i + 100])
        for r in tx_query(**{"$select": "related_license_number,count(*) AS n",
                             "$where": "license_type='Sales Agent' AND status='Active' AND "
                                       f"related_license_number IN ({chunk})",
                             "$group": "related_license_number", "$limit": 5000}):
            statewide[r["related_license_number"]] = int(r["n"])
    out = []
    for r in rows:
        lic = r["related_license_number"]
        n = statewide.get(lic)
        if n is None:
            continue  # fewer than 3 agents in this county: not a local office here
        if min_agents <= n <= max_agents:
            out.append({"license": lic, "name": r.get("related_license_full_name", ""),
                        "county": county or "", "active_agents": n,
                        "active_agents_in_county": int(r["n"])})
    return sorted(out, key=lambda x: -x["active_agents"])


def tx_roster(broker):
    rows = tx_query(**{"$where": f"related_license_number='{broker.replace(chr(39), '')}' "
                                 "AND status='Active' AND license_type='Sales Agent'",
                       "$limit": 5000})
    return [{"name": r.get("full_name", ""), "license": r.get("license_number", ""),
             "type": r.get("license_type", ""),
             "first_licensed": r.get("original_license_date", ""),
             "city": "", "county": r.get("county", ""),
             "brokerage": r.get("related_license_full_name", "")} for r in rows]


def find_brokerage(state, name):
    """Look up brokerage license numbers by (part of) the name or trading name."""
    q = name.upper().strip()
    if state == "fl":
        return [b for b in fl_brokerages() if q in b["name"].upper() or q in b["dba"].upper()][:20]
    rows = tx_query(**{"$where": "license_type='Broker Company' AND status='Active' AND "
                                 f"upper(full_name) like '%{q.replace(chr(39), '')}%'",
                       "$limit": 20})
    return [{"license": r["license_number"], "name": r["full_name"], "county": r.get("county", "")}
            for r in rows]


_fl_index = None


def statewide_lookup(state, name):
    """Find an active licensee by name anywhere in the state; returns the record or None."""
    global _fl_index
    key = norm_name(name)
    if key == ("", ""):
        return None
    if state == "fl":
        if _fl_index is None:
            _fl_index = {}
            for r in fl_rows():
                if r[1].startswith("2501") and r[15].strip().lower() == "active":
                    _fl_index.setdefault(norm_name(r[2]), []).append(
                        {"name": r[2].strip(), "license": r[19].strip() or r[13],
                         "first_licensed": r[16].strip(), "brokerage": r[21].strip()})
        hits = _fl_index.get(key, [])
        if not hits:
            cands = []
            for f, l in name_keys(name):
                for k2 in ((f, l),):
                    cands += _fl_index.get(k2, [])
            uniq = {c["license"]: c for c in cands}
            hits = [c for c in uniq.values() if name_keys(name) & name_keys(c["name"])]
    elif state == "tx":
        first, last = key
        try:
            rows = tx_query(**{"$where": f"upper(first_name)='{first.upper()}' AND "
                                         f"upper(last_name)='{last.upper()}' AND status='Active'",
                               "$limit": 5})
            if not rows:
                # nickname, accent, hyphen or double surname: fetch by each surname, match in Python
                keys = name_keys(name)
                lasts = sorted({l for _, l in keys if len(l) >= 3}, key=len)[:3]
                firsts = ",".join(sorted({f"'{f.upper()}'" for f, _ in keys}))
                for l in lasts:
                    more = tx_query(**{"$where": f"upper(last_name) like '%{l.upper()}%' AND "
                                                 f"upper(first_name) in ({firsts}) AND status='Active'",
                                       "$limit": 50})
                    rows += [r for r in more if name_keys(name) &
                             name_keys(f"{r.get('first_name', '')} {r.get('last_name', '')}")]
                rows = list({r.get("license_number"): r for r in rows}.values())
        except requests.RequestException:
            rows = []
        hits = [{"name": f"{r.get('last_name', '')}, {r.get('first_name', '')}" if r.get("last_name")
                 else r.get("full_name", ""), "license": r.get("license_number", ""),
                 "first_licensed": r.get("original_license_date", ""),
                 "brokerage": r.get("related_license_full_name", "")} for r in rows]
    else:
        return None
    hits = narrow_hits(name, hits)
    if len(hits) > 1:
        # narrow by middle initial when the site shows one ("Jose M. Alonso")
        words = [w.strip(".").lower() for w in name.split()]
        mids = [w for w in words[1:-1] if len(w) == 1]
        if mids:
            def mid_of(n):
                rest = n.split(",", 1)[1].split() if "," in n else n.split()[1:-1]
                return rest[1][0].lower() if len(rest) > 1 else ""
            hits = [h for h in hits if mid_of(h["name"]) == mids[0]]
    return hits[0] if len(hits) == 1 else None  # still ambiguous: do not guess


FIRM_STOP = {"realty", "real", "estate", "group", "inc", "llc", "properties", "homes", "the", "and",
             "of", "corp", "company", "co", "pa", "international", "services", "brokers", "brokerage",
             "llc.", "inc.", "lc", "pllc", "team", "partners", "associates", "referral",
             "referrals", "network"}


def _firm_core(name):
    n = (name or "").lower().replace("&", " and ")
    n = re.sub(r"\b([a-z])\.?\s+(?=[a-z]\b)", r"\1", n)   # "V I P" / "V.I.P." -> "vip"
    n = re.sub(r"\b([a-z])\.(?=[a-z]\.)", r"\1", n).replace(".", " ")
    return " ".join(w for w in re.findall(r"[a-z0-9]+", n) if w not in FIRM_STOP)


def related_licenses(state, broker, brokerage_name=""):
    """Other active brokerage licenses of the same firm: a branch office or second trading name
    whose core name matches (same county in Florida). Agents are often licensed under those."""
    try:
        if state == "fl":
            firms = fl_brokerages()
            main = next((f for f in firms if f["license"] == str(broker)), None)
            if not main:
                return []
            cores = {c for c in (_firm_core(main["name"]), _firm_core(main["dba"]),
                                 _firm_core(brokerage_name)) if c}
            out = [f for f in firms if f["license"] != main["license"] and f["county"] == main["county"]
                   and ({_firm_core(f["name"]), _firm_core(f["dba"])} & cores)]
            return [{"license": f["license"], "name": f["dba"] or f["name"],
                     "agents": f["active_agents"]} for f in out][:5]
        if state == "tx":
            core = _firm_core(brokerage_name)
            if not core:
                return []
            rows = find_brokerage("tx", core)
            out = [r for r in rows if r["license"] != str(broker) and _firm_core(r["name"]) == core]
            return [{"license": r["license"], "name": r["name"],
                     "agents": len(tx_roster(r["license"]))} for r in out][:5]
    except requests.RequestException:
        return []
    return []


def roster_for(state, broker):
    if not (state and broker):
        return []
    return fl_roster(broker) if state == "fl" else tx_roster(broker) if state == "tx" else []


def years_since(datestr):
    for fmt in ("%m/%d/%Y", "%d-%b-%y", "%Y-%m-%d"):
        try:
            d = datetime.strptime(datestr.strip()[:10], fmt).date()
            return max(0, THIS_YEAR - d.year - ((date.today().month, date.today().day) < (d.month, d.day)))
        except ValueError:
            continue
    return ""


# ------------------------------------------------------------------ site checks

PLATFORMS = [  # (label, fingerprints in page HTML): most specific first
    ("kvCORE / BoldTrail", ("kvcore", "boldtrail", "insiderealestate", "kunversion")),
    ("Lofty", ("lofty.com", "chime.me", "chimeinc")),
    ("Sierra Interactive", ("sierrainteractive", "sierra interactive", "siteprotect")),
    ("Follow Up Boss", ("followupboss", "widget.fub")),
    ("BoomTown", ("boomtownroi", "boomtown!")),
    ("CINC", ("cincpro", "cinc.io")),
    ("Real Geeks", ("realgeeks",)),
    ("Ylopo", ("ylopo",)),
    ("Luxury Presence", ("luxurypresence",)),
    ("Agent Image", ("agentimage",)),
    ("Placester", ("placester",)),
    ("Showcase IDX", ("showcaseidx",)),
    ("IDX Broker", ("idxbroker",)),
    ("iHomefinder", ("ihomefinder",)),
    ("IXACT Contact", ("ixactcontact",)),
    ("Brivity", ("brivity",)),
    ("Wix", ("wixstatic.com", "wix.com", "_wixcss")),
    ("Squarespace", ("squarespace",)),
    ("GoDaddy builder", ("godaddy", "img1.wsimg.com")),
    ("Weebly", ("weebly",)),
    ("WordPress", ("wp-content", "wp-json")),
]
CRM_PLATFORMS = {"kvCORE / BoldTrail", "Lofty", "Sierra Interactive", "Follow Up Boss",
                 "BoomTown", "CINC", "Real Geeks", "Ylopo", "Luxury Presence", "Agent Image"}
PORTALS = ("zillow.com", "realtor.com", "homes.com", "redfin.com", "trulia.com",
           "facebook.com", "instagram.com", "linkedin.com", "youtube.com", "tiktok.com",
           "twitter.com", "x.com", "pinterest.com", "google.com", "goo.gl", "apple.com",
           "yelp.com", "bbb.org", "fairhousing", "hud.gov", "nar.realtor", "realtor.org",
           "myfloridalicense.com", "trec.texas.gov", "w3.org", "schema.org", "wordpress.org",
           "calendly.com", "linktr.ee", "matterport.com", "vimeo.com", "issuu.com",
           "exprealty.com", "kw.com", "kwrealty.com", "compass.com", "remax.com",
           "coldwellbanker.com", "century21.com", "bhhs.com", "sothebysrealty.com",
           "era.com", "bhgre.com", "corcoran.com", "realbroker.com", "fathomrealty.com",
           "lpt.com", "lptrealty.com", "unitedrealestate.com", "mls", "flexmls",
           "appfolio", "buildium", "rentmanager", "propertyware", "rentcafe", "showmojo",
           "rently", "doorloop", "tenantcloud", "avail.co", "zumper", "apartments.com",
           "stellarmls", "har.com", "showingtime", "dotloop", "cloudcma")
# Website vendors' own homepages ("Powered by ..." links). A subdomain such as
# jane.realgeeks.com is still the agent's site; only the vendor's main site is skipped.
VENDOR_HOMES = {"luxurypresence.com", "realgeeks.com", "agentimage.com", "placester.com",
                "sierrainteractive.com", "boldtrail.com", "kvcore.com", "insiderealestate.com",
                "lofty.com", "chime.me", "followupboss.com", "boomtownroi.com", "cincpro.com",
                "ylopo.com", "idxbroker.com", "showcaseidx.com", "ihomefinder.com", "wix.com",
                "squarespace.com", "godaddy.com", "weebly.com", "wordpress.com", "wpengine.com",
                "side.com", "moxiworks.com", "propertybase.com", "realtyna.com", "diverse-solutions.com",
                "agentfire.com", "easyagentpro.com", "inside.re", "kunversion.com",
                "brivity.com", "ixactcontact.com", "realestatewebmasters.com", "agentimage.net",
                "homesearch.com", "virtualtourcafe.com", "zoom.us", "docusign.com", "paypal.com",
                "profileyourcity.com", "realtor.com", "homes.com", "userway.org", "accessibe.com",
                "audioeye.com", "termly.io", "cookiebot.com", "recaptcha.net", "gstatic.com"}
# Messaging and maps links are contact routes, not websites.
NOT_SITES = ("wa.me", "whatsapp.com", "t.me", "telegram.me", "m.me", "messenger.com", "maps.app.goo.gl",
             "maps.google", "goo.gl", "bit.ly", "g.page", "waze.com", "apple.co", "sms:", "tel:")
SOCIAL = {"facebook": "facebook.com", "instagram": "instagram.com", "linkedin": "linkedin.com",
          "youtube": "youtube.com", "tiktok": "tiktok.com", "x": "x.com/"}
IDX_RE = re.compile(r"idxbroker|showcaseidx|ihomefinder|diverse-solutions|dsidxpress|realtyna|"
                    r"idx-|/idx/|wolfnet|flexmls\.com/|mlsimport|buying-buddy|optimal ?idx", re.I)
NEWSLETTER_RE = re.compile(r"newsletter|subscribe|sign up for (our|my) (updates|emails|market)|"
                           r"market (report|update)s? (in|to) your inbox|join (our|my) (list|mailing)",
                           re.I)


ROLE_LOCALS = {"info", "sales", "office", "admin", "team", "hello", "contact", "support", "listings",
               "listing", "homes", "home", "realty", "mail", "leads", "agent", "agents", "broker",
               "frontdesk", "reception", "marketing", "rentals", "rent", "manager", "jobs", "careers",
               "billing", "accounting", "closing", "closings", "transactions", "hr", "web", "news"}


def quoted_nicks(name):
    """Kai "TJ" Doe -> {'tj'}: the name a person goes by, shown in quotes or brackets."""
    quoted = {re.sub(r"[^a-z]", "", m.lower()) for m in
              re.findall(r"[\"\u201c\u201d'(]([A-Za-z][A-Za-z .]{0,14})[\"\u201c\u201d')]", name or "")}
    # a short middle word written like a name ('Kai Tj Doe', 'Ana JR Lee'), not an initial
    words = re.sub(r"[\"\u201c\u201d'()]", " ", name or "").split()
    middle = {w.lower() for w in words[1:-1] if 2 <= len(w.rstrip(".")) <= 6 and not w.endswith(".")
              and w.isalpha()} if len(words) >= 3 else set()
    return (quoted | middle) - {""}


def address_is_theirs(local, first, last, nicks=()):
    """'' if the address does not point to this agent; 'name' when it carries their first
    or last name, or the name they go by in quotes (tj@ for Kai "TJ" Doe); 'short' for
    initials (wg@) or a short form of the first name (kat@ for Katherine; a known nickname).
    josh@ is not a short form of Jose."""
    local = local.lower()
    letters = re.sub(r"[^a-z]", "", local)
    if (last and len(last) > 2 and last in local) or (first and len(first) > 2 and first in local):
        return "name"
    if any(n and (letters == n or re.match(re.escape(n) + r"[._-]", local)) for n in nicks):
        return "name"
    if letters in ROLE_LOCALS:
        return ""
    if first and last and letters == first[0] + last[0]:
        return "short"
    if first and len(letters) >= 3 and letters == local and \
            (first.startswith(letters) or letters in NICKNAMES.get(first, ())):
        return "short"
    return ""


# Links that are never an agent's own website: government, schools, code and calendar hosts,
# churches and other organisations.
NOT_OWN_SITE = re.compile(r"\.(gov|edu|mil|org|us)$|(^|\.)(github\.com|github\.io|gitlab\.com|"
                          r"google\.com|calendar\.app\.google|app\.google|calendly\.com|"
                          r"linktr\.ee|youtu\.be)$|school|academy|university|college|church|"
                          r"ministr|chamber|association", re.I)
# Listing media vendors (photos, video, 3D and virtual tours) host one page per listing,
# e.g. view.homeprimemedia.com/...: never the agent's own website.
MEDIA_VENDOR = re.compile(r"(^|\.)(homeprimemedia|matterport|aryeo|hdphotohub|cloudpano|kuula|"
                          r"youriguide|iguide|tourfactory|virtualtourcafe|spotlighthometours|"
                          r"vht|showingtime|listingvideos?|photography|realtourvision|"
                          r"tourbuzz|zillow3d|my\.matterport|fotello|boxbrownie|"
                          r"rela|relahq|snapshotmedia|vpix|pixvid)\.|"
                          r"^(view|tour|tours|vt|unbranded|listing|listings|media|photos?)\.|"
                          r"(media|tours?|photography|photos|visuals|imaging|3d)\.(com|net|co|io|us)$", re.I)
# Profile pages of people who are not sales agents (title, mortgage, office staff).
NON_AGENT_ROLE = re.compile(
    r"\b(loan officer|mortgage (advisor|adviser|banker|broker|consultant|specialist|loan originator)|"
    r"nmls\s*#?\s*\d|title (agent|officer|company|insurance|services|closer)|escrow (officer|agent)|"
    r"closing (agent|coordinator|specialist)|settlement agent|transaction coordinator|"
    r"office manager|operations manager|administrative assistant|executive assistant|"
    r"marketing (director|coordinator|manager)|receptionist|bookkeeper|property manager|"
    r"leasing (agent|consultant)|insurance agent)\b", re.I)
DESIGNER_TEXT = re.compile(r"(website|site|web design|designed|developed|built|powered|hosted|"
                           r"marketing|seo)\s*(by|:)|design by|web design", re.I)


def detect_platform(html_lower):
    for label, marks in PLATFORMS:
        if any(m in html_lower for m in marks):
            return label
    return ""


def check_site(url):
    """Look at one agent website and describe how set-up it is."""
    out = {"url": url, "reachable": False, "platform": "", "newsletter": False,
           "lead_forms": 0, "copyright_year": None, "social": [], "emails": [],
           "https": url.startswith("https://")}
    r = fetch(url)
    if r:
        html, final_url = r.text, r.url
    else:
        if _last_status.get(url) in REFUSED:
            out["refused"] = True  # the site refused the tool: respected, not retried in a browser
            return out
        html, final_url = render(url), url  # not reached by a plain request (network, redirects)
        if not html or len(html) < 500 or is_challenge(html):
            return out
        out["rendered"] = True
    if is_parked(html):
        out["parked"] = True
        return out
    out["reachable"] = True
    out["url"] = final_url
    out["https"] = final_url.startswith("https://")
    low = html.lower()
    out["platform"] = detect_platform(low)
    soup = BeautifulSoup(html, "lxml")
    text = soup.get_text(" ")
    years = [int(y) for y in re.findall(r"(?:©|&copy;|copyright)\s*(?:\d{4}\s*[-–]\s*)?(20\d{2})", html, re.I)]
    out["copyright_year"] = max(years) if years else None
    forms = soup.find_all("form")
    out["lead_forms"] = sum(1 for f in forms if f.find("input", {"type": ["email", "tel"]}) or
                            re.search(r"email|phone", str(f)[:3000], re.I))
    if out["lead_forms"] == 0 and not out.get("rendered"):
        # many agent sites build their forms with JavaScript; look again after it runs
        rendered = render(final_url)
        if rendered:
            out["rendered"] = True
            soup = BeautifulSoup(rendered, "lxml")
            text = soup.get_text(" ")
            out["lead_forms"] = sum(1 for f in soup.find_all("form")
                                    if f.find("input", {"type": ["email", "tel"]}) or
                                    re.search(r"email|phone", str(f)[:3000], re.I))
    out["newsletter"] = bool(NEWSLETTER_RE.search(text)) and out["lead_forms"] > 0
    # IDX: live MLS property search on the site itself
    out["idx"] = bool(out["platform"] in CRM_PLATFORMS or out["platform"] in
                      ("Showcase IDX", "IDX Broker", "iHomefinder", "Placester") or
                      IDX_RE.search(low) or
                      re.search(r"search (all )?(homes|properties|listings|the mls)|mls search|"
                                r"property search|home search|advanced search", text, re.I))
    hrefs = [a.get("href", "").lower() for a in soup.find_all("a", href=True)]
    out["social"] = sorted({k for k, dom in SOCIAL.items() if any(dom in h for h in hrefs)})
    found, _ = emails_from_html(html)
    out["emails"] = sorted(found)
    # evidence of selling: property prices and "sold" / "just listed" wording on the site
    out["listing_prices"] = len(set(re.findall(r"\$\s?\d{2,3},\d{3}(?:,\d{3})?", text)))
    out["sold_mentions"] = len(re.findall(r"\b(just sold|recently sold|sold|under contract|"
                                          r"pending|just listed|new listing)\b", text, re.I))
    return out


# ------------------------------------------------------------------ brokerage crawl

PROFILE_QUERY = re.compile(r"[?&](aios_agent|agent|agentid|agent_id|member|realtor|profile)=[^&#]+", re.I)
PROFILE_HINT = re.compile(r"/(agents?|team|our-team|roster|realtors?|members?|staff|people|"
                          r"associates|meet-the-team|profile|bio)s?/[^/?#]+", re.I)


PARKED_RE = re.compile(r'location\.href\s*=\s*"/lander"|domainparking|sedoparking|'
                       r"parkingcrew|this domain (is|may be) for sale|buy this domain|afternic|"
                       r"hugedomains|dan\.com/|domain (name )?is for sale|forsale\.godaddy|"
                       r"godaddy\.com/domainsearch|is for sale[^<]{0,40}</title>|"
                       r"this (web )?page is parked|domain has expired", re.I)


def is_denied(html):
    head = (html or "")[:3000].lower()
    return "access denied" in head and len(html) < 20000


def is_parked(html):
    return bool(html) and (len(html) < 400 and "lander" in html or bool(PARKED_RE.search(html[:20000])))


def page_html(url, use_render):
    r = fetch(url)
    html = r.text if r else None
    if not html and _last_status.get(url) in REFUSED:
        return None  # the site refused the tool: respect it, never retry with a browser
    if use_render and (not html or len(re.findall(r"mailto:|/agents?/", html, re.I)) < 3):
        html = render(url) or html
    if html and is_challenge(html):
        _last_status[url] = 403
        return None
    return html


def is_challenge(html):
    """A bot check (Cloudflare 'Just a moment...', captcha) instead of the page."""
    head = (html or "")[:6000].lower()
    return len(html) < 60000 and bool(re.search(
        r"just a moment\.\.\.|attention required! \| cloudflare|cf-chl-|challenge-platform|"
        r"verify you are human|checking your browser|captcha-delivery|px-captcha", head))


def card_name(el):
    """Find a person's name near an element (the agent card around a mailto link)."""
    node = el
    for _ in range(5):
        node = node.parent
        if node is None:
            break
        for tag in node.find_all(["h1", "h2", "h3", "h4", "h5", "strong", "b", "a", "span", "p"]):
            t = tag.get_text(" ", strip=True)
            if looks_like_name(t):
                return t
    return ""


def crawl_brokerage(url, use_render=True, roster_keys=None):
    """Return (agents dict keyed by profile or email, issues list)."""
    issues = []
    html = page_html(url, use_render)
    if not html:
        code = _last_status.get(url)
        return {}, [f"roster page refused the tool (HTTP {code} or a bot check): {url}"
                    if code in REFUSED else f"roster page refused or down: {url}"], ""
    if is_parked(html):
        return {}, [f"parked domain, not the brokerage's site: {url}"], ""
    if is_denied(html):
        return {}, [f"roster page refused or down (access denied, often a parked GoDaddy page): {url}"], ""
    base_dom = domain_of(url)
    soup = BeautifulSoup(html, "lxml")
    agents = {}

    def add(key, **kw):
        a = agents.setdefault(key, {"name": "", "emails": set(), "profile": "",
                                    "sites": set(), "social": set(), "phones": set()})
        for k, v in kw.items():
            if isinstance(a.get(k), set):
                a[k] |= set(v) if isinstance(v, (set, list)) else {v}
            elif v and not a.get(k):
                a[k] = v

    # 1. emails on the roster page with the name on the same card
    for a in soup.select("a[href^=mailto]"):
        for e in extract_emails(a["href"][7:].split("?")[0]):
            add(e, name=card_name(a), emails={e}, profile=url)
    for el in soup.select("[data-cfemail]"):
        for e in extract_emails(decode_cfemail(el["data-cfemail"])):
            add(e, name=card_name(el), emails={e}, profile=url)

    # 2. profile links (and the name shown on each link, as a fallback)
    profiles = []
    link_names = {}
    for a in soup.find_all("a", href=True):
        href = urljoin(url, a["href"].split("#")[0])
        if not PROFILE_QUERY.search(href):
            href = href.split("?")[0] if PROFILE_HINT.search(urlparse(href).path) else href
        if domain_of(href) != base_dom or href.rstrip("/") == url.rstrip("/"):
            continue
        text = a.get_text(" ", strip=True)
        if base_dom.endswith("har.com") and "/agent_" not in urlparse(href).path:
            continue  # HAR menu links are not agents
        if looks_like_name(text):
            link_names.setdefault(href, text)
        if PROFILE_HINT.search(urlparse(href).path) or PROFILE_QUERY.search(href) or looks_like_name(text):
            if href not in profiles:
                profiles.append(href)
    def slug_is_name(p):
        slug = [w for w in re.split(r"[-_/]+", urlparse(p).path.lower()) if w][-1:] or [""]
        words = re.findall(r"[a-z]+", slug[0])
        if len(words) < 2 or len(words) > 4:
            return False
        if roster_keys and norm_name(" ".join(words)) in roster_keys:
            return True
        txt = link_names.get(p, "").lower()
        return bool(txt) and words[0] in txt and words[-1] in txt
    profiles = [p for p in profiles
                if PROFILE_HINT.search(urlparse(p).path) or PROFILE_QUERY.search(p)
                or slug_is_name(p)] or profiles
    if len(profiles) > MAX_PROFILES:
        issues.append(f"{len(profiles)} profile links, only the first {MAX_PROFILES} followed")

    # 3. each profile: name, email, own website, social links
    for p in profiles[:MAX_PROFILES]:
        r = fetch(p)
        if not r:
            continue
        ps = BeautifulSoup(r.text, "lxml")
        h = ps.find(["h1", "h2"])
        if link_names.get(p) and PROFILE_QUERY.search(p):
            h = None  # query-style profiles share the homepage's heading
        name = h.get_text(" ", strip=True) if h and looks_like_name(h.get_text(" ", strip=True)) else ""
        if not name and link_names.get(p):
            name = link_names[p]  # the page heading is the site's, not the agent's
        if not name:
            title = (ps.title.string or "") if ps.title else ""
            cand = re.split(r"[|\-–—:]", title)[0].strip()
            name = cand if looks_like_name(cand) else ""
        if not name:
            continue
        found, _ = emails_from_html(r.text)
        # the role line under the name: title, mortgage and office staff are not sales agents
        # (menus, header and footer removed: a "Title Services" menu link is not their role)
        pc = copy.copy(ps)
        for t in pc.find_all(["nav", "header", "footer", "script", "style"]):
            t.decompose()
        for t in pc.find_all(attrs={"class": re.compile(r"(^|[-_])(menu|nav|navbar|navigation|footer)([-_]|$)",
                                                        re.I)}):
            t.decompose()
        body = pc.get_text(" ", strip=True)
        at = body.find(name)
        near = body[at:at + 400] if at >= 0 else ""
        role = NON_AGENT_ROLE.search(near)
        if role and not re.search(r"\b(realtor|sales associate|real estate (agent|advisor|professional)|"
                                  r"broker associate|listing agent|buyer'?s agent)\b", near, re.I):
            role = role.group(0)
        else:
            role = ""
        sites, social, social_urls = set(), set(), set()
        for a in ps.find_all("a", href=True):
            href = a["href"].strip()
            if not href.startswith("http"):
                continue
            d = domain_of(href)
            if "." not in d or d in ("http", "https", "www"):
                continue  # malformed link such as "https://http"
            if d == base_dom or d.endswith("." + base_dom):
                continue
            for k, dom in SOCIAL.items():
                if dom in href.lower():
                    social.add(k)
                    social_urls.add((k, href.lower().split("?")[0].rstrip("/")))
            if d in VENDOR_HOMES or any(x in href.lower() for x in NOT_SITES) or NOT_OWN_SITE.search(d) \
                    or MEDIA_VENDOR.search(d):
                continue
            ctx = a.get_text(" ", strip=True) + " " + (a.parent.get_text(" ", strip=True)[:120]
                                                         if a.parent else "")
            if DESIGNER_TEXT.search(ctx):
                continue  # "Website by ..." credit in the footer
            if not any(x in d for x in PORTALS) and not re.search(r"\.(pdf|jpg|png)$", href, re.I):
                sites.add(f"https://{d}")
        key = p
        add(key, name=name, profile=p, emails=found, sites=sites, social=social)
        if role:
            agents[key]["non_agent_role"] = role
        agents[key].setdefault("social_urls", set()).update(social_urls)

    # A role line found on most profiles is the site's (a menu or banner), not each person's
    roles = [a.get("non_agent_role") for a in agents.values() if a.get("non_agent_role")]
    if len(roles) >= 3 and len(roles) * 2 > len(agents):
        common = max(set(roles), key=roles.count)
        if roles.count(common) * 2 > len(agents):
            for a in agents.values():
                if a.get("non_agent_role") == common:
                    a.pop("non_agent_role")
    # 4. a team page that lists names with no links: keep names that match licensed agents
    def credible(a_):
        # a real agent entry: an email, an /agents/-style profile, or a licensed name;
        # not a page whose link text only looked like a name ("San Marco")
        return looks_like_name(a_["name"]) and (
            a_["emails"] or PROFILE_HINT.search(urlparse(a_.get("profile") or "").path or "")
            or PROFILE_QUERY.search(a_.get("profile") or "")
            or (roster_keys and norm_name(a_["name"]) in roster_keys))
    if sum(1 for a_ in agents.values() if credible(a_)) < 2:
        surnames = {k[1] for k in (roster_keys or ()) if len(k[1]) > 2}
        listed = []
        for tag in soup.find_all(["h2", "h3", "h4", "h5", "h6", "strong", "b", "p", "span", "li", "div"]):
            if tag.find(["h2", "h3", "h4", "p", "li", "div"]):
                continue  # only innermost text blocks
            t = tag.get_text(" ", strip=True)
            if looks_like_name(t) and t not in listed:
                listed.append(t)
        matched = [t for t in listed if roster_keys and
                   (norm_name(t) in roster_keys or norm_name(t)[1] in surnames)]
        # With no license matches, a page of 4+ names is still a team list; license data is
        # checked per name later and names licensed nowhere are dropped.
        for t in (matched or (listed if len(listed) >= 4 else [])):
            add("name:" + t.lower(), name=t, profile=url)
        if listed and not matched and len(listed) >= 4:
            issues.append(f"team page lists {len(listed)} names with no profile links or emails; "
                          "kept only names found in license data")

    # an external link on 3+ profiles is the site's footer (a vendor or partner), not an agent's site
    site_counts = {}
    for a_ in agents.values():
        for st in a_["sites"]:
            site_counts[st] = site_counts.get(st, 0) + 1
    for a_ in agents.values():
        a_["sites"] = {st for st in a_["sites"] if site_counts[st] < 3}

    # the same social account on 3+ profiles is the brokerage's own, not the agent's
    url_counts = {}
    for a_ in agents.values():
        for su in a_.get("social_urls", ()):
            url_counts[su] = url_counts.get(su, 0) + 1
    for a_ in agents.values():
        if a_.get("social_urls"):
            mine = {k for (k, u) in a_["social_urls"] if url_counts[(k, u)] < 3}
            a_["social"] = mine

    # The homepage often shows agent cards with their own addresses (the roster page may
    # not). An address goes to the one agent whose name it carries, if they have none yet.
    home = f"{urlparse(url).scheme}://{urlparse(url).netloc}/"
    if home.rstrip("/") != url.rstrip("/") and agents:
        home_html = page_html(home, use_render) or ""
        home_emails, _ = emails_from_html(home_html) if home_html else (set(), None)
        seen_on = {}
        for a_ in agents.values():
            for e in a_["emails"]:
                seen_on[e] = seen_on.get(e, 0) + 1
        for e in home_emails:
            if any(e in a_["emails"] for a_ in agents.values()):
                continue
            owners = [a_ for a_ in agents.values()
                      if address_is_theirs(e.split("@")[0], *norm_name(a_["name"]),
                                           quoted_nicks(a_["name"])) == "name"]
            # (an address on 3 or more profiles is the office's, not theirs)
            o = owners[0] if len(owners) == 1 else None
            if o and not any(seen_on.get(x, 0) < 3 and address_is_theirs(
                    x.split("@")[0], *norm_name(o["name"]), quoted_nicks(o["name"])) == "name"
                    for x in o["emails"]):
                o["emails"].add(e)
    # merge mailto-only cards into profiles with the same name
    by_name = {}
    for k, a in list(agents.items()):
        n = norm_name(a["name"])
        if n == ("", ""):
            continue
        if n in by_name and by_name[n] != k:
            keep = agents[by_name[n]]
            keep["emails"] |= a["emails"]
            keep["sites"] |= a["sites"]
            keep["social"] |= a["social"]
            keep["profile"] = keep["profile"] or a["profile"]
            del agents[k]
        else:
            by_name[n] = k
    counts = {}
    for a_ in agents.values():
        for e in a_["emails"]:
            counts[e] = counts.get(e, 0) + 1
    shared = {e for e, n in counts.items() if n >= 3}
    named = {}  # shared address -> does any agent's name appear in it?
    for a_ in agents.values():
        f_, l_ = norm_name(a_["name"])
        for e in a_["emails"] & shared:
            if address_is_theirs(e.split("@")[0], f_, l_, quoted_nicks(a_["name"])) == "name":
                named[e] = True
    for a_ in agents.values():
        first, last = norm_name(a_["name"])
        for e in list(a_["emails"] & shared):
            how = address_is_theirs(e.split("@")[0], first, last, quoted_nicks(a_["name"]))
            if not how or (how == "short" and named.get(e)):
                a_["emails"].discard(e)
    if shared:
        issues.append("site-wide address(es) on most profiles kept only for the agent they name: "
                      + ", ".join(sorted(shared)))
    if not agents:
        issues.append("no agents found on the roster page (may need a different page URL)")
    return agents, issues, soup.get_text(" ").lower()


# ------------------------------------------------------------------ scoring

def assess(agent, roster_idx, brokerage_dom, state=""):
    """Combine profile, own site and license data into sheet-ready fields."""
    first, last = norm_name(agent["name"])

    def personal(e):
        local, dom = e.split("@")
        if dom != brokerage_dom:
            return True  # own domain or free-mail address
        # at the brokerage's domain, only count an address that carries the agent's name
        # (or their initials or a short form of the first name, such as kat@ for Katherine)
        return bool(address_is_theirs(local, first, last, quoted_nicks(agent["name"])))
    emails = sorted(e for e in agent["emails"]
                    if personal(e) and has_mx(e.split("@")[1]))
    dead = sorted(set(agent["emails"]) - set(emails))
    # Prefer an address with the agent's name in it, then their own domain.
    own_doms = {domain_of(s) for s in agent["sites"]}

    def email_rank(e):
        local, dom = e.split("@")
        has_name = bool((last and last in local) or (first and first in local))
        return (not has_name, dom not in own_doms, dom == brokerage_dom, e)
    emails.sort(key=email_rank)
    best = emails[0] if emails else ""

    site_checks = ([agent["site_check"]] if agent.get("site_check") else
                   [check_site(s) for s in sorted(agent["sites"])[:2]])
    live = [s for s in site_checks if s["reachable"]]
    signals, situation = [], ""
    platform = ""
    if not agent["sites"]:
        situation = "only a brokerage profile page, no own domain"
        signals.append("no personal website, only the brokerage profile")
        platform = "brokerage template"
    elif not live:
        situation = "own site listed but it does not load"
        signals.append("personal site broken or down: " + ", ".join(sorted(agent["sites"])))
    else:
        s = live[0]
        platform = s["platform"] or "unknown"
        situation = f"own site {domain_of(s['url'])}" + (f" on {s['platform']}" if s["platform"] else "")
        if s["copyright_year"] and s["copyright_year"] <= THIS_YEAR - 2:
            signals.append(f"site copyright still {s['copyright_year']}")
        crm = s["platform"] in CRM_PLATFORMS  # lead capture is built in, often hidden from us
        if not s["newsletter"] and not crm:
            signals.append("no newsletter or email sign-up on site")
        if s["lead_forms"] == 0 and not crm:
            signals.append("no lead capture form on site")
        if not s["https"]:
            signals.append("site not on https")
        if s["platform"] in ("Wix", "Squarespace", "GoDaddy builder", "Weebly"):
            signals.append(f"DIY site builder ({s['platform']})")
    if best and best.split("@")[1] in FREEMAIL:
        signals.append(f"free-mail address published ({best.split('@')[1]})")
    social = set(agent["social"]) | {x for s in live for x in s["social"]}
    if not social:
        signals.append("no social profiles linked")

    professional = bool(live) and live[0]["platform"] in CRM_PLATFORMS and \
        live[0]["newsletter"] and len(social) >= 2

    # ---- website facts and the services that would help this agent
    s0 = live[0] if live else None
    own_site = "No" if not agent["sites"] else ("Yes" if s0 else "Broken")
    if own_site == "Yes" and s0.get("parked"):
        own_site = "Broken"
    if own_site == "Broken" and any(c.get("refused") for c in site_checks):
        # the site refused the tool; it may well work for people, so do not call it broken
        own_site = "Not checked"
        signals.append("own website refused the tool, check it by hand")
    idx = ("Yes" if s0["idx"] else "No") if s0 else \
        ("Not checked" if own_site in ("Yes", "Not checked") else "No")
    newsletter = ("Yes" if s0["newsletter"] else "No") if s0 else "No"
    lead_form = ("Yes" if (s0["lead_forms"] or (s0["platform"] in CRM_PLATFORMS)) else "No") if s0 else "No"
    site_dom = domain_of(s0["url"]) if s0 else ""
    crm = bool(s0 and s0["platform"] in CRM_PLATFORMS)
    social_set = set(agent["social"]) | {x for s in live for x in s["social"]}
    # Marketing offers (our team, top priority)
    marketing = []
    if newsletter == "No":
        marketing.append("Email newsletter")
    if not crm:
        marketing.append("Follow-up and nurture emails")
    if lead_form == "No":
        marketing.append("Lead capture and lead magnets")
    if not social_set:
        marketing.append("Social media")
    # Website and technical setup (sister company)
    tech = []
    if own_site in ("No", "Broken"):
        tech.append("Website build + IDX")
    else:
        if idx == "No":
            tech.append("IDX integration")
        if s0["platform"] in ("Wix", "Squarespace", "GoDaddy builder", "Weebly") or \
                (s0["copyright_year"] and s0["copyright_year"] <= THIS_YEAR - 2):
            tech.append("Website refresh")
    if not crm:
        tech.append("CRM setup")
    if best and best.split("@")[1] in FREEMAIL:
        tech.append("Professional email on own domain")
    lead_for = ("Both" if marketing and tech else "Marketing" if marketing
                else "Sister company" if tech else "")
    fit = marketing + tech  # kept for the website line below
    brokerage_name = agent.get("brokerage", "") or "your brokerage"
    if own_site == "No":
        web_line = f"I noticed your main page online is your profile on {brokerage_name}'s website."
    elif own_site == "Broken":
        web_line = f"I noticed {', '.join(sorted(domain_of(x) for x in agent['sites']))} is not loading at the moment."
    elif idx == "No":
        web_line = f"I noticed visitors to {site_dom} cannot search current listings on the site itself."
    elif "Website refresh" in tech:
        web_line = f"I noticed {site_dom} is built on {s0['platform'] or 'a site builder'}" + \
            (f" and still shows {s0['copyright_year']}." if s0["copyright_year"] and
             s0["copyright_year"] <= THIS_YEAR - 2 else ".")
    else:
        web_line = ""

    lic = roster_idx.get(norm_name(agent["name"]))
    nickname_match = False
    variant_match = False
    if not lic and roster_idx:
        lic = match_by_keys(agent["name"], list(roster_idx.values()))
        variant_match = bool(lic)
    if not lic and roster_idx:
        first, last = norm_name(agent["name"])
        same_last = [v for (f, l), v in roster_idx.items() if l == last and last]
        initial = [v for v in same_last if norm_name(v["name"])[0][:1] == first[:1]]
        pick = initial if len(initial) == 1 else (same_last if len(same_last) == 1 else [])
        if pick:
            lic, nickname_match = pick[0], True
    elsewhere = None
    if not lic and state in ("fl", "tx"):
        elsewhere = statewide_lookup(state, agent["name"])
    # Not licensed anywhere and writing from a mortgage, title or insurance firm: office partner
    # staff listed on the site. (A licensed agent with a side business stays an agent.)
    if not agent.get("non_agent_role") and best and not (lic or elsewhere) and \
            re.search(r"mortgage|lending|loans?\b|title|escrow|closing|insurance", best.split("@")[1]):
        agent["non_agent_role"] = (f"email at {best.split('@')[1]}, a mortgage, title or insurance "
                                   "firm, and not in license data")
    licence_ok = bool(lic) and not nickname_match
    # not found: one licence on the roster with the same first name may be a surname change
    possible = ""
    if not lic and not elsewhere and roster_idx:
        f0 = norm_name(agent["name"])[0]
        same_first = [v for (f, l), v in roster_idx.items() if f == f0 and len(f0) > 2]
        if len(same_first) == 1:
            possible = f" (possible: {same_first[0]['name']}, same first name, other surname)"
    if agent.get("non_agent_role"):
        status = "Skip"
        signals.insert(0, f"not a sales agent: profile says {agent['non_agent_role'].lower()}")
    elif best and signals and not professional and roster_idx and not licence_ok:
        # an email, but the licence is not confirmed (not found, surname only, or another firm)
        status = "Find licence"
    elif best and signals and not professional:
        status = "Ready after checks"
    elif professional:
        status = "Skip"
        signals.append("looks professionally set up (CRM site, newsletter, active social)")
    elif not best:
        status = "Find email"
    else:
        status = "Skip"
    return {
        "Agent": agent["name"].title() if agent["name"].isupper() else agent["name"],
        "Status": status,
        "Email": best,
        "Other emails": "; ".join(emails[1:3]),
        "Years licensed": years_since((lic or elsewhere)["first_licensed"]) if (lic or elsewhere) else "",
        "Website situation": situation,
        "Platform seen": platform,
        "Signals": "; ".join(signals),
        "Signal count": len(signals),
        "Source": agent["profile"] or "",
        "Own website": own_site,
        "Website URL": (s0["url"] if s0 else ", ".join(sorted(agent["sites"]))),
        "IDX search on site": idx,
        "Newsletter sign-up": newsletter,
        "Lead capture form": lead_form,
        "Social profiles": ", ".join(sorted(social)) or "None found",
        "Selling evidence on site": (f"{s0['listing_prices']} prices, "
                                     f"{s0['sold_mentions']} sold/listed mentions") if s0 else "",
        "License number": (lic or elsewhere)["license"] if (lic or elsewhere) else "",
        "Marketing fit": "; ".join(marketing),
        "Marketing fit count": len(marketing),
        "Website & tech fit": "; ".join(tech),
        "Lead for": lead_for,
        "Website opening line": web_line,
        "License match": ("yes (same surname, confirm first name: " + lic["name"] + ")"
                          if lic and nickname_match else
                          "yes (name variant: " + lic["name"] + ")" if lic and variant_match else
                          "yes" if lic else
                          f"licensed with {elsewhere['brokerage'] or 'no current brokerage'}" if elsewhere else
                          "no roster given" if not roster_idx else "not found in license data" + possible),
        "Dead emails": "; ".join(dead),
    }


# ------------------------------------------------------------------ selling activity

# Portals that allow their public agent pages to be read. Zillow, Realtor.com,
# Homes.com and RateMyAgent refuse automated visits: use search result snippets for those.
OPEN_PORTALS = {"homelight.com": "HomeLight", "redfin.com": "Redfin", "har.com": "HAR"}
ACTIVITY_RE = re.compile(
    r"(?:(\d[\d,]*)\s+(?:total\s+)?(homes?\s+sold|transactions?|closed\s+sales?|sales|deals|"
    r"active\s+listings?|listings?\s+sold|homes?\s+for\s+sale|sold\s+listings?)"
    r"(?:\s+(?:in\s+the\s+)?(?:last|past)\s+(\d+)\s+(months?|years?))?)|"
    r"(?:(transactions|homes sold|closed sales|total deals|active listings)\s*:?\s*(\d[\d,]*))",
    re.I)
DATE_RE = re.compile(r"\b(?:sold|closed|listed)\s+(?:on\s+)?((?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)"
                     r"[a-z]*\.?\s+\d{1,2},?\s+20\d{2}|\d{1,2}/\d{1,2}/20\d{2})", re.I)
_robots = {}


def robots_allows(url):
    from urllib.robotparser import RobotFileParser
    root = f"{urlparse(url).scheme}://{urlparse(url).netloc}"
    if root not in _robots:
        rp = RobotFileParser()
        try:
            r = session.get(root + "/robots.txt", timeout=TIMEOUT)
            rp.parse(r.text.splitlines() if r.status_code == 200 else [])
        except requests.RequestException:
            rp.parse([])
        _robots[root] = rp
    return _robots[root].can_fetch(UA, url)


def portal_activity(url):
    """Read one public agent profile on an open portal and pull out sales evidence."""
    d = domain_of(url)
    portal = next((v for k, v in OPEN_PORTALS.items() if d.endswith(k)), None)
    out = {"url": url, "portal": portal or d, "read": False, "figures": [], "recent_dates": [],
           "note": ""}
    if not portal:
        out["note"] = "not an open portal; use search result snippets for this one"
        return out
    if not robots_allows(url):
        out["note"] = "robots.txt does not allow this page"
        return out
    r = fetch(url)
    html = r.text if r else None
    if html and len(BeautifulSoup(html, "lxml").get_text(" ").split()) < 300:
        html = render(url) or html  # some portals (HAR) fill the page with JavaScript
    if not html:
        out["note"] = "refused or down"
        return out
    out["read"] = True
    text = re.sub(r"\s+", " ", BeautifulSoup(html, "lxml").get_text(" "))
    figs = []
    per_portal = {  # exact labels as each portal prints them
        "HomeLight": [r"Transactions\s+(\d[\d,]*)", r"Years of Experience\s+(\d+)",
                      r"Average Price Point\s+(\$[\d.,]+[kKmM]?)"],
        "Redfin": [r"(\d[\d,]*)\s+Total Deals", r"(\$[\d.,]+[KMB]?)\s+Sales volume",
                   r"(\d[\d,]*)\s+(?:homes?\s+)?sold\s+in\s+the\s+last\s+12\s+months"],
        "HAR": [r"(\d[\d,]*)\s+(?:Listings? Sold|Homes Sold|Closed)", r"(\d[\d,]*)\s+Active Listings?"],
    }.get(portal, [])
    for pat in per_portal:
        m = re.search(pat, text, re.I)
        if m:
            figs.append(re.sub(r"\s+", " ", m.group(0)))
    if not figs:
        figs = [m.group(0).strip() for m in ACTIVITY_RE.finditer(text)]
    out["figures"] = list(dict.fromkeys(figs))[:8]
    dates = []
    for m in DATE_RE.finditer(text):
        for fmt in ("%b %d, %Y", "%b %d %Y", "%B %d, %Y", "%B %d %Y", "%m/%d/%Y"):
            try:
                dates.append(datetime.strptime(m.group(1).replace(".", ""), fmt).date())
                break
            except ValueError:
                continue
    recent = sorted({x for x in dates if (date.today() - x).days <= 365}, reverse=True)
    out["recent_dates"] = [x.isoformat() for x in recent[:5]]
    # True with a dated sale or listing in the last 12 months; None when the page shows no dates
    out["active_last_12_months"] = True if recent else None
    return out


# ------------------------------------------------------------------ recheck profiles

def recheck_profile(arg):
    """Emails and own-site links on one agent profile page (for rows left as Find email).
    arg is the profile URL, optionally prefixed with the agent's name: "Jane Doe=https://...".
    Only addresses that carry the agent's name count as theirs; others are listed separately."""
    name, url = (arg.split("=", 1) if "=" in arg and not arg.startswith("http") else ("", arg))
    if not name:  # take the name from the page address: /team/jane-doe or /agent/12/Jane_Doe
        slug = re.split(r"[/?#]", urlparse(url).path.rstrip("/"))[-1]
        name = re.sub(r"[-_]+", " ", re.sub(r"\b(pa|p a|realtor|broker)\b", "", slug, flags=re.I)).strip()
    first, last = norm_name(name)
    out = {"url": url, "agent": name, "read": False, "emails": [], "other_emails": [],
           "own_sites": [], "note": ""}
    r = fetch(url)
    html = r.text if r else (None if _last_status.get(url) in REFUSED else render(url))
    if html and is_challenge(html):
        html = None
    if not html:
        out["note"] = "refused or down"
        return out
    if r and not re.search(r"mailto:|@", html):
        html = render(url) or html  # emails added by JavaScript
    out["read"] = True
    found, soup = emails_from_html(html)
    base = domain_of(url)
    live = sorted(e for e in found if has_mx(e.split("@")[1]))

    def theirs(e):
        return bool(address_is_theirs(e.split("@")[0], first, last, quoted_nicks(name)))
    out["emails"] = [e for e in live if theirs(e)]
    out["other_emails"] = [e for e in live if not theirs(e)]
    shorts = [e for e in out["emails"]
              if address_is_theirs(e.split("@")[0], first, last, quoted_nicks(name)) == "short"]
    if shorts:
        out["note"] = ("short address matched by initials or first-name form, confirm it is theirs: "
                       + ", ".join(shorts))
    sites = set()
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        d = domain_of(href) if href.startswith("http") else ""
        if not d or "." not in d or d == base or d.endswith("." + base) or d in VENDOR_HOMES:
            continue
        if any(x in d for x in PORTALS) or any(x in href.lower() for x in NOT_SITES) \
                or NOT_OWN_SITE.search(d):
            continue
        ctx = a.get_text(" ", strip=True) + " " + (a.parent.get_text(" ", strip=True)[:120]
                                                     if a.parent else "")
        if DESIGNER_TEXT.search(ctx):
            continue  # the web designer's credit, not the agent's site
        sites.add(f"https://{d}")
    out["own_sites"] = sorted(sites)[:3]
    for st in out["own_sites"]:
        # Count a linked site as the agent's own only if it names them (in its address or text);
        # then its addresses at its own domain (or free mail) are theirs.
        d = domain_of(st)
        page = fetch(st)
        txt = (page.text if page else "").lower()
        if not ((last and len(last) > 2 and (last in d or re.search(r"\b" + re.escape(last) + r"\b", txt)))
                or (first and len(first) > 3 and first in d)):
            out.setdefault("skipped_sites", []).append(st)
            continue
        chk = check_site(st)
        out["emails"] = sorted(set(out["emails"]) | {
            e for e in chk.get("emails", [])
            if has_mx(e.split("@")[1]) and (e.split("@")[1] == d or e.split("@")[1] in FREEMAIL
                                           or theirs(e))})
    if not out["emails"] and out["other_emails"]:
        out["note"] = "only addresses that do not carry the agent's name (office or another agent)"
    return out


# ------------------------------------------------------------------ CLI

def write(rows, out):
    if not rows:
        print("nothing found")
        return
    with open(out + ".csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    with open(out + ".json", "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=2, default=str)
    print(f"wrote {len(rows)} rows to {out}.csv and {out}.json")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("brokerages")
    b.add_argument("--state", choices=["fl", "tx"], required=True)
    b.add_argument("--county")
    b.add_argument("--min", type=int, default=1)
    b.add_argument("--max", type=int, default=80)
    b.add_argument("-o", "--out", default="brokerages")
    r = sub.add_parser("roster")
    r.add_argument("--state", choices=["fl", "tx"], required=True)
    r.add_argument("--broker", required=True)
    r.add_argument("-o", "--out", default="roster")
    c = sub.add_parser("crawl")
    c.add_argument("url")
    c.add_argument("--state", choices=["fl", "tx", "other"], default="other")
    c.add_argument("--broker", help="brokerage license number, to match agents to license data")
    c.add_argument("--brokerage-name", default="")
    c.add_argument("--no-render", action="store_true", help="do not run JavaScript pages")
    c.add_argument("-o", "--out", default="agents")
    fd = sub.add_parser("find")
    fd.add_argument("--state", choices=["fl", "tx"], required=True)
    fd.add_argument("name")
    rc = sub.add_parser("recheck")
    rc.add_argument("urls", nargs="+", help="agent profile pages (Source column) of Find email rows")
    ac = sub.add_parser("activity")
    ac.add_argument("urls", nargs="+", help="agent profile URLs on HomeLight, Redfin or HAR")
    s = sub.add_parser("site")
    s.add_argument("url")
    a = ap.parse_args()

    if a.cmd == "brokerages":
        rows = (fl_brokerages if a.state == "fl" else tx_brokerages)(a.county, a.min, a.max)
        write(rows, a.out)
    elif a.cmd == "roster":
        write(roster_for(a.state, a.broker), a.out)
    elif a.cmd == "find":
        print(json.dumps(find_brokerage(a.state, a.name), indent=2))
    elif a.cmd == "recheck":
        print(json.dumps([recheck_profile(u) for u in a.urls], indent=2))
    elif a.cmd == "activity":
        print(json.dumps([portal_activity(u) for u in a.urls], indent=2))
    elif a.cmd == "site":
        print(json.dumps(check_site(a.url), indent=2))
    elif a.cmd == "crawl":
        roster = roster_for(a.state, a.broker) if a.broker else []
        related = related_licenses(a.state, a.broker, a.brokerage_name) if a.broker else []
        for rl in related:
            roster += roster_for(a.state, rl["license"])
        idx = {norm_name(x["name"]): x for x in roster}
        agents, issues, page_text = crawl_brokerage(a.url, not a.no_render, set(idx) or None)
        # Does this site belong to the brokerage? Look for its name or its agents' surnames.
        if roster or a.brokerage_name:
            stop = {"realty", "real", "estate", "group", "inc", "llc", "properties", "homes", "the",
                    "and", "of", "corp", "company", "co", "pa", "international", "services", "brokers"}
            name_words = [w for w in re.findall(r"[a-z]{3,}", (a.brokerage_name or roster[0]["brokerage"]).lower())
                          if w not in stop]
            surnames = {norm_name(x["name"])[1] for x in roster} - {""}
            surname_hits = sum(1 for sname in surnames if len(sname) > 2 and
                               re.search(r"\b" + re.escape(sname) + r"\b", page_text))
            found_names = {norm_name(ag["name"])[1] for ag in agents.values()}
            listed_hits = len(found_names & surnames)
            # only count people the crawl really found as agents (with an email or a profile page)
            named = [ag for ag in agents.values() if looks_like_name(ag["name"]) and
                     (ag["emails"] or PROFILE_HINT.search(urlparse(ag.get("profile") or "").path or "")
                      or PROFILE_QUERY.search(ag.get("profile") or ""))]
            name_hits = sum(1 for w in name_words if w in page_text)
            if len(surnames) >= 3 and len(named) >= 3:
                hits = listed_hits  # agents on the site vs agents licensed with this brokerage
                # Several agents on the site and none licensed with this brokerage: a different
                # firm, even when the name matches (two firms can share a name).
            else:
                hits = name_hits + (1 if surname_hits >= 1 else 0)
            if page_text and hits == 0 and a.state and named:
                # Before warning, ask the license data where the site's agents are licensed.
                # The same firm often holds a second license (another office or trading name).
                firms = {}
                for ag in named[:6]:
                    rec = statewide_lookup(a.state, ag["name"])
                    if rec and rec.get("brokerage"):
                        firms[rec["brokerage"]] = firms.get(rec["brokerage"], 0) + 1
                top = max(firms, key=firms.get) if firms else ""
                if top and firms[top] >= 2 and any(w in top.lower() for w in name_words):
                    hits = 1
                    issues.append(f"site's agents are licensed under '{top}', a related license of "
                                  "this brokerage; agents matched statewide")
                elif top and firms[top] >= 2:
                    issues.append(f"site's agents are licensed with '{top}'")
            if page_text and hits == 0:
                issues.append("WARNING: this site shows neither the brokerage's name nor any of its "
                              "licensed agents' surnames; it may belong to a different firm")
        if not any(looks_like_name(ag["name"]) for ag in agents.values()) and \
                0 < len(roster) <= 5 and not any("parked" in i or "refused" in i for i in issues):
            # Small firm (up to 5 licensees): no roster page; the firm's own site is theirs,
            # and the firm's general email goes to the broker who runs it.
            site = check_site(a.url)
            issues.append("small firm: the brokerage website is treated as the agents' own site")
            agents = {}
            for lic in roster:
                first, last = norm_name(lic["name"])
                mine = [e for e in site["emails"]
                        if (last and last in e.split("@")[0]) or (first and first in e.split("@")[0])]
                is_broker = "broker" in lic.get("type", "").lower() and "sales" not in lic.get("type", "").lower()
                emails = mine or (site["emails"][:1] if (len(roster) == 1 or is_broker) else [])
                agents[lic["name"]] = {"name": f"{first.title()} {last.title()}", "emails": set(emails),
                                       "profile": a.url, "sites": {a.url}, "social": set(site["social"]),
                                       "phones": set(), "site_check": site}
        bdom = "" if any(ag.get("site_check") for ag in agents.values()) else domain_of(a.url)
        bname = a.brokerage_name or (roster[0]["brokerage"].title() if roster else "")
        for ag in agents.values():
            ag["brokerage"] = bname
        rows = [assess(ag, idx, bdom, a.state) for ag in agents.values()
                if looks_like_name(ag["name"])]
        for row in rows:
            row["Brokerage"] = a.brokerage_name or (roster[0]["brokerage"] if roster else "")
            row["State"] = a.state.upper() if a.state != "other" else ""
        if a.state in ("fl", "tx"):
            rows = [r_ for r_ in rows if not (r_["License match"] == "not found in license data"
                                              and not r_["Email"])]
            rows = [r_ for r_ in rows if not (r_["License match"] == "not found in license data"
                                              and r_["Source"] in ("", a.url))]
            # A page reached only because its link text or slug looked like a name (area guides,
            # "Design Matters" blog pages) counts only when license data knows the person.
            dropped = [r_["Agent"] for r_ in rows
                       if r_["License match"] == "not found in license data"
                       and not PROFILE_HINT.search(urlparse(r_["Source"]).path or "")
                       and not PROFILE_QUERY.search(r_["Source"])]
            rows = [r_ for r_ in rows if r_["Agent"] not in dropped]
            if dropped:
                issues.append("pages dropped as not agents (name-like title, not in license data, "
                              "not under an agents path): " + ", ".join(dropped[:10]))
        rows.sort(key=lambda x: (x["Status"] != "Ready after checks", -x["Marketing fit count"],
                                 -x["Signal count"]))
        found = {norm_name(r_["Agent"]) for r_ in rows}
        summary = {"roster_page": a.url, "agents_on_site": len(rows),
                   "with_email": sum(1 for r_ in rows if r_["Email"]),
                   "ready": sum(1 for r_ in rows if r_["Status"] == "Ready after checks"),
                   "licensed_agents": len(roster),
                   "related_licenses": [f"{rl['name']} ({rl['license']}, {rl['agents']} agents)"
                                        for rl in related],
                   "licensed_not_on_site": sorted(x["name"] for k, x in idx.items() if k not in found)[:50],
                   "issues": issues}
        write(rows, a.out)
        with open(a.out + "_summary.json", "w") as f:
            json.dump(summary, f, indent=2)
        print(json.dumps({k: v for k, v in summary.items() if k != "licensed_not_on_site"}, indent=2))


if __name__ == "__main__":
    sys.exit(main())
