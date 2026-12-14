# Podcast email finder

Finds a contact email for UK business podcasts and checks whether you can
cold-email them, so a daily list of 20–30 shows takes minutes to review
instead of an hour to research.

For each show it:

1. Finds the RSS feed (Apple Podcasts search, or a feed/Buzzsprout URL you give).
2. Reads the latest episode date and title. Shows older than 45 days are marked `Skip: inactive`.
3. Collects emails from the feed owner field, the show notes and the show's website
   (home, contact, about, privacy and terms pages).
4. Drops addresses whose domain cannot receive mail, and guest or sponsor
   addresses found in show notes.
5. Matches the company on Companies House using the company number or name on
   the website, and checks its status, type and whether the host is a director.
6. Gives a UK email-rules (PECR) verdict:
   - `OK`: active limited company or LLP.
   - `CHECK`: the company was matched by name only, or it is an unusual type.
   - `HOLD`: no company found, so it may be a sole trader and need consent.
   - `SKIP`: the company is dissolved or in liquidation.
7. Lists hints for a human or Claude to judge: agency wording, "produced by" credits.

It does not decide whether a show is a marketing agency or write the opening
line. The scheduled task's Claude does that from the output (see `TASK.md`).

## Run

```bash
pip install -r requirements.txt
python finder.py samples/no_email_18.csv -o results
```

Input CSV columns: `show` (required), `url`, `host`.

US shows: add `--country us`. This searches the US Apple Podcasts store, skips
Companies House, records any LLC, Inc or similar name seen on the site
(`company_match`), and replaces the UK verdict with a CAN-SPAM reminder.
Output: `results.csv` (one row per show) and `results.json` (all evidence).

Companies House key: in a Claude cloud session it is added by the network
proxy. Anywhere else, set `COMPANIES_HOUSE_API_KEY`. With no key available, the
finder reads the same facts (name, status, type, active officers, search) from the
public Companies House website instead, and says so once on stderr.

Email ranking: the host's own address first, then a named address at the show's own
domain, then hello@ / info@. Support, legal, privacy, billing and careers addresses rank
last and get an `email_note`, as do addresses that look like a podcast producer, studio or
network (for example a "...productions" domain). A feed owner's domain is crawled but not
treated as the show's own. Link-in-bio, newsletter and show-page platforms (Linktree,
flow.page, Substack, Podpage and similar) are never treated as the show's website, and
hosting platforms (Audioboom, Acast...) are never matched as the show's company.
If an Apple link points to a feed that stopped publishing, the finder follows the feed's
`itunes:new-feed-url` or a newer feed with the same name, and says so in `issues`.
Companies House rate limits (429, or 403 from the public website) are retried with pauses.

Placeholder addresses left in website templates (`filler@godaddy.com`, `yourname@...`,
`user@...`) are dropped. The `host` column holds a person's name only: when the feed's
author and owner fields hold a company or show name, `host` is left blank and `issues` says
"host not named in the feed". For US shows, `company_match` lists only LLC / Inc names that
share a word with the show's domain, title, feed author or host, so vendors, clients and big
firms named in privacy policies and footers are left out (blank means none matched).
When a show's feed refuses the tool (HTTP 403, 401, 429 or 503), `issues` says so and the
latest episode date comes from Apple Podcasts instead; the tool does not get round the refusal.

A named address that is not the host's (for example sam@ when the host is Alex) gets the
`email_note` "may belong to a colleague": address the email to its owner or find the host's
own. This is only checked when the host is a known person, and never for role addresses
(info@, ops@, bookings@...) or addresses built from the show's or firm's name
(theshowname@, show.name.here@, ...enterprises@).

When a feed links only to its hosting platform (Acast, Captivate, Transistor...), the website
is taken from the episode notes: the domain they link to most (subdomains counted together),
if it shares a word with the show, author or owner, or no other site is linked even half as
often. `issues` says so. The host must be a person: a name that is part of the show title
("Acme Training" of "Acme Training Podcast") counts only when the feed owner's address uses
it or the title says "Name's ..." or "with Name". The feed owner's address is not treated as
another firm's when it carries the host's name. finance@, payroll@ and orders@ rank with
other back-office addresses.

Link shorteners, QR-code and link-in-bio services (bit.ly, cutt.ly, linktr.ee, ...) and
social sites are never taken as the show's website. When a site's mailto link and the
address shown in its text differ (a typo such as `mailto:nfo@` under the text `info@`), the
shown address is kept. Regulator and government addresses (`.gov`, `.gov.uk`, the ICO and
similar, often named in privacy policies) are dropped. Feed author and owner fields made of
business words ("Acme Retirement Planning", "Policy Nerds", "Lease Manager") are not taken
as the host. When the feed owner's address is at another firm (a producer, network or
marketing partner) and the show has its own site, addresses found only on that firm's site
get the `email_note` "found on another firm's site (the feed owner's) ... confirm", rank
below the show's own, and its LLC / Inc names are left out of `company_match`. LLC / Inc
names are cleaned of page words that run into them ("2026 Acme, LLC", "is copyrighted by
Acme, Inc.", "Conditions for Acme LLC" all give the Acme name).

Extra columns for writing the email:
- `host_first_name`: the host's first name, titles removed. Blank when the host is not a
  person or only an initial is known ("J. Doe").
- `contact_first_name`: the first name of whoever the best address belongs to: the host's
  (also for initial + surname, jdoe@ for Jane Doe) or one shown in the address
  (sam.lee@ -> Sam). Blank for shared inboxes and for addresses that do not show a name.
- `freemail`: "yes" when the best address is Gmail, Outlook, Yahoo or similar.
- `short_show`: the show name without taglines, brackets or ®, for use in a subject line.
- `state` and `time_zone` (US): from postal addresses on the show's site (state plus a ZIP that
  belongs to it). Blank when no address was found.

Company evidence is tracked by the website it was found on. A company number or name found
only on another firm's site (often the producer's or network's, reached through the feed
owner's domain) makes `pecr` a `CHECK`, unless the host is a director. Evidence found on the
show's own site counts whatever the company is called.

## Limits

- Some sites refuse automated visits. They are listed under `issues` for a manual check;
  the tool does not try to get around them.
- The email check only confirms that the domain accepts mail, not that the mailbox exists.
- A company matched only from the website's domain name is marked `CHECK`, unless
  the host turns out to be a director.
- This is not legal advice. Confirm the PECR rules with your own adviser.

# Real estate agent finder (`agents.py`)

Used by the "US agent tech setup lead finder" task. It reads public pages only,
waits between requests to the same site, and reports sites that refuse access.

```bash
python agents.py brokerages --state fl --county Orange --min 1 --max 80   # brokerages + active agent counts
python agents.py find --state tx "SPROUT REALTY"                           # license number by name
python agents.py roster --state fl --broker 1046733                        # licensed agents of one brokerage
python agents.py crawl https://brokerage.com/our-team --state fl --broker 1046733 -o out
python agents.py site https://janedoerealtor.com                           # one site's platform and signals
```

License data (names, brokerage, first license date; no emails):
- Florida: DBPR public record extracts, downloaded to `data/fl` and refreshed weekly.
- Texas: TREC license holder data on data.texas.gov (live queries).
- Other states: crawl without `--state`.

`crawl` reads the roster page, renders it with JavaScript if needed (`render.js`,
Node Playwright), follows up to 60 agent profiles, and checks each agent's own
website for its platform (kvCORE/BoldTrail, Lofty, Sierra, Follow Up Boss, Real Geeks,
Luxury Presence, Wix, Squarespace, WordPress and others), newsletter sign-up, lead forms,
copyright year and social links. It matches each agent to the license data, including
agents licensed with a different brokerage. It writes `out.csv` and `out.json`, one row
per agent with a status, the signals found and a signal count, plus `out_summary.json`
with licensed agents not found on the site. It flags parked domains, and never counts
the brokerage's general inbox as an agent's email.

More `crawl` rules:
- Related licenses: in Florida and Texas, other active brokerage licenses of the same firm
  (a branch office or second trading name with the same core name; same county in Florida)
  are added to the license roster. `licensed_agents` in the summary is the total across them,
  and `related_licenses` lists them.
- Listing media vendors (view.homeprimemedia.com, Matterport, Aryeo, virtual tour and
  photography sites) are never an agent's own website.
- Profiles whose role line says loan officer, NMLS number, title, escrow, closing, office or
  property management staff are logged as `Skip` with "not a sales agent" in Signals. So are
  people not in license data whose email is at a mortgage, title, escrow or insurance firm
  (a licensed agent with a side business stays an agent).
- Pages reached only because their title or link looked like a name (area guides, blog pages
  such as "Design Matters") are dropped unless the license data knows the person; the
  summary's issues list what was dropped.
- Team pages that list names with no links or emails: names are matched to the license data
  by full name or surname; with no matches, a list of 4 or more names is checked name by name
  against statewide license data, and names licensed nowhere are dropped.
- Name matching against license data ignores accents (Peña = PENA) and hyphens, tries each
  part of a double or hyphenated surname (Garcia-Lopez, Perez Ruiz), two-word first names
  (Jo Ann = JOANN), common nicknames (Bill = WILLIAM, Nate = NATHANIEL, Mike = MICHAEL) and middle
  names on the license record (Ann Doe = DOE, JANE ANN). License match then says
  "yes (name variant: ...)". In Texas, a name not found as typed is searched by each surname part.
- Role lines ("title services", "loan officer") are read only from the person's own profile
  text, with menus, header and footer removed; a role found on most profiles is the site's,
  not each person's.
- The homepage is read too: agent cards there often carry the agents' own addresses. An
  address goes to the one agent whose name it carries, if they have none yet.
- A shared address goes only to the agent it names. A short form must be the start of the
  first name or a known nickname (kat@ for Katherine; josh@ is not Jose). A name in quotes
  or brackets counts as the name the agent goes by (tj@ for Kai "TJ" Doe).
- A page that refuses the tool (HTTP 401, 403, 429, 503) or shows a bot check is reported
  as refused. It is never retried in a browser. An agent's website that refuses the tool is
  "Not checked", not "Broken".
- Status "Find licence": the agent has an email and fits, but the license is not confirmed
  (not found, surname only, or licensed with another firm). License match says which. When
  one license on the roster shares an unusual first name, it is named as "possible: ..."
  (often a surname change).

Small firms (up to 5 licensees, including one- and two-person brokerages): when the
site has no agent roster, `crawl` treats the firm's own website as the agents' site,
gives the firm's general email to the broker who runs it, and lists the other
licensees from the license data. Each row also reports "Selling evidence on site"
(property prices and sold or listed wording), to check the firm is actually selling.

## Selling activity (`activity`)

```bash
python agents.py activity https://www.homelight.com/agents/... https://www.redfin.com/real-estate-agents/...
```

Reads public agent profiles on portals that allow it (HomeLight, Redfin, HAR), after
checking each site's robots.txt, and returns their sales figures (for example
"Transactions 67", "144 Total Deals") plus any sale dates in the last 12 months.
`active_last_12_months` is true with a dated recent sale and null when the page shows
no dates (lifetime totals only). Zillow, Realtor.com, Homes.com and RateMyAgent refuse
automated visits, so use their search result snippets instead
(e.g. `site:zillow.com/profile "Jane Smith" Orlando`); the tool does not try to get round them.

## Output columns (match the Agents sheet)

Each `crawl` row has: Agent, Status, Email, Years licensed, Website situation, Platform seen,
Signals, Source, Own website (Yes / No / Broken), Website URL, IDX search on site
(Yes / No / Not checked), Newsletter sign-up (Yes / No), Lead capture form (Yes / No),
Social profiles, Selling evidence on site, License number, Marketing fit, Website & tech fit,
Lead for and Website opening line, plus helper fields (Other emails, Signal count, Marketing
fit count, License match, Dead emails).

Marketing comes first (our team): Marketing fit lists Email newsletter, Follow-up and
nurture emails, Lead capture and lead magnets, Social media. Website & tech fit lists the
work for the sister company: Website build + IDX (no site or broken site), IDX integration
(site without listing search), Website refresh (DIY builder or out-of-date copyright),
CRM setup, Professional email on own domain. Lead for is Marketing, Sister company or Both.
Rows are ranked by number of marketing gaps.

## Completing "Find email" rows (`recheck`)

```bash
python agents.py recheck "Jane Doe=https://brokerage.com/team/jane-doe" https://brokerage.com/agent/12/John_Smith
```

Reads each agent's profile page again (running its JavaScript if needed) and the agent's own
site if one is linked. Only addresses that carry the agent's name, or come from the agent's
own site, count as theirs (`emails`); office inboxes and other agents' addresses are listed
in `other_emails` and must not be used for that agent. Initials (`wg@` for William Grant) and
short first-name forms (`kat@` for Katherine) also count; `note` then asks you to confirm them.
A linked site counts as the agent's own only when its address or text names the agent, and
only its own-domain or free-mail addresses are used. Government, school, church and other
.org sites, GitHub, calendar links and "Website by ..." designer credits are never an agent's
own site.

Brokerage size: `brokerages --state tx --county X` lists firms with at least 3 agents in that
county, filtered and sorted by their STATEWIDE active agent count (`active_agents`;
`active_agents_in_county` is also given). If a crawl's `licensed_agents` is over 80, the firm
is too big for the 6 to 80 target. Agent profile links that are just a name
(`/beth-shaw/`) are followed. Before giving a wrong-firm WARNING, the crawl looks up where
the site's agents are licensed; when most hold a license whose name shares the brokerage's
name (a second office or trading name), it does not warn.

## Podcast rows that need completing

Run `finder.py` on a CSV of the rows marked "Find email", "Check still active" or with no
status (show, the Apple Podcasts or show URL from Source, host). Apple Podcasts links are
looked up by ID, so pass them when you have them. The output never overwrites the input
CSV (it writes `<name>_results.csv` if the names clash). `email_note` warns when the feed
owner's address belongs to another firm (often a producer or network).
