# Instructions for the daily scheduled task

1. Build today's list of 20–30 UK business podcasts as you do now. Skip any show
   already in the "UK podcast outreach list" Sheet.
2. Write them to `today.csv` with columns `show,url,host`.
3. Run: `python finder.py today.csv -o today`
4. For each row in `today.json`:
   - `Skip: inactive` or a `SKIP` verdict: add the row with status Skip and the reason.
   - Read `agency_hints`, `producer_hints` and the website. If the show is run by
     a marketing, PR or SEO agency, or already has a producer, mark it "Marketing agency" or Skip.
   - Otherwise write the opening line from `latest_title`, in the house style:
     "I noticed your recent episode <topic>. Do you need an extra hand with editing or distribution?"
5. Add the rows to the Sheet. Status: "Ready after checks" for `OK` rows with
   an email, "Find email" for no email, and "Check still active" for `CHECK` and `HOLD`.
   Put the email source, the company line and any `issues` in "What I saw".
6. Never mark a `HOLD` row (possible sole trader) as Scheduled. A person decides.
