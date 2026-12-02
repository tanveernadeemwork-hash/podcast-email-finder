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
proxy. Anywhere else, set `COMPANIES_HOUSE_API_KEY`.

## Limits

- Some sites refuse automated visits. They are listed under `issues` for a manual check;
  the tool does not try to get around them.
- The email check only confirms that the domain accepts mail, not that the mailbox exists.
- A company matched only from the website's domain name is marked `CHECK`, unless
  the host turns out to be a director.
- This is not legal advice. Confirm the PECR rules with your own adviser.
