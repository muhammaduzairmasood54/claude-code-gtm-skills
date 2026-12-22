---
name: lead-list-qa
description: Run QA on a company list or contact (decision-maker) lead list before outreach. Flags bad names (titles, credentials, initials), invalid, dead, parked, hijacked or redirecting domains, careers-site domains, duplicates (within and across lists), companies in the same group or parent, block/inactive list matches, bad emails, LinkedIn and title issues, over-contacted accounts and broken personalization. Applies the user's keep/drop/edit decisions from a decisions file and reruns in seconds. Use whenever the user asks to QA, check, clean, audit, validate or dedupe a lead list, prospect list, Clay export, account list or contact list.
---

# Lead List QA

QA one or more company or contact lists and hand back a flagged workbook, a clean list, a decisions file and a short summary. `scripts/qa_check.py` does the checks and applies standing rules on its own. Your job: run it, make the judgment calls a script can't (parent companies, rebrands, defunct companies), get the user's answers **in one pass**, and rerun.

Target: about 3 turns. Run, then one decision table for the user, then one rerun and report.

## Rules

- Never edit or overwrite the user's original file. All output goes to new files.
- **Never hand-edit the outputs** (workbook, clean CSV). Every change goes into the decisions file or the parent map, then rerun. A rerun rebuilds every output from scratch, so there are no stale flags or mismatched counts, and domain checks are cached so it takes seconds.
- Never drop or keep a `review` row yourself. Propose an answer and let the user approve it.
- Domain checks hit the live internet. Run them unless the user says to skip them.

## Workflow

### 1. Find the inputs
- The lead list or lists: `.csv`, `.tsv`, `.xlsx`. For Google Sheets, ask for a CSV export. Pass related lists (for example Tier 1 and Tier 2) in **one run**, so rows already in an earlier list are flagged `DUP_OTHER_LIST`.
- Block / inactive / do-not-contact lists (CSV, XLSX, or `.txt` with one email, domain, LinkedIn URL or company name per line). If the user mentions one you can't find, ask before running.

### 2. Install dependencies (first run only)
```bash
pip install pandas openpyxl dnspython rapidfuzz
```
`dnspython` matters here: the bot-blocked rule needs the mail server (MX) check. Without it, sites that block bots stay in `review`.

### 3. Run
```bash
python <skill-dir>/scripts/qa_check.py "<list1>" "<list2>" --blocklist "<block>" --profile "<dir>/qa_profile.json"
```
- Column detection handles company lists automatically: a lone `Name` column becomes the company, and a LinkedIn column of `/company/` URLs becomes the company LinkedIn. Use `--dry-run` only if the JSON's `detected_columns` looks wrong. Then fix it with `--map field="Column"` (or `--map field=` to unmap). `--profile` saves the mapping so the next export from the same Clay table needs no fixing.
- Fields: `first_name, last_name, full_name, email, email_status, title, linkedin, company, domain, website, company_linkedin, personalization`.
- Other options: `--no-domains`, `--sheet`, `--out` (single input only), `--type`, `--max-per-account N`, `--parent-map`, `--decisions`.
- Expect 1 to 3 minutes per 1,000 new domains. Results are cached for a week in `.domain_cache.json` beside the output. If the script warns it can't reach the internet, tell the user domain checks were skipped.

The JSON (a list when there are several inputs) gives counts, `open_questions`, `groups_preview` and output paths.

### 4. Judgment pass (yours, before asking the user anything)
Work from `<list>_decisions.csv`: one line per open `review` row, with `issue` and a default `suggestion`. Also:

1. **Groups and parents.** Check `groups_preview` and drop false positives. Scan the company names for parent/subsidiary links you know. Put confirmed groups in a `parent_map.csv` (`domain,parent`, optional `keep=yes` to pick the row to keep). With the parent map, the script keeps the parent and drops the subsidiaries by itself.
2. **Redirects** (`DOMAIN_REDIRECT`). Decide between a rebrand (propose `edit` with the new name and domain) and an acquisition by a different company (propose `drop`).
3. **Careers-site domains** (`DOMAIN_CAREERS_SITE`). Find the main domain and propose `edit`.
4. **Bot-blocked rows** (`DOMAIN_BOT_BLOCKED`, kept automatically). Scan the names for companies you know are defunct, in administration or merged, and propose `drop` for those.
5. Use web search only to confirm specific uncertain cases. Live-check any new domain you propose.

### 5. One decision table for the user
Show every open question in **one** message, as a table with these columns: row, company, issue and your proposed action (keep / drop / edit + new values), with a one-line reason. Ask the user to approve all or to change specific lines. Don't ask questions one at a time.

### 6. Apply and rerun
Write the approved answers into the decisions file (`action`, plus `company` / `domain` / `website` / `linkedin` for edits, and a short `note`). Then rerun the same command with `--parent-map` if you made one. The default decisions file `<list>_decisions.csv` is picked up automatically. Use `--decisions FILE` to share one file across several lists (its `list` column scopes each line). Repeat steps 5 and 6 only if new questions appear (for example, a newly proposed domain that doesn't respond).

### 7. Report
Keep it short:
- Totals per list: rows, removed, clean list size, open questions (should be 0).
- Main removals and fixes in plain words, from `<list>_QA_summary.md`.
- Paths to the workbook, the clean CSV and the decisions file.
- If the summary is for other people, publish `<list>_QA_summary.md` as a page or doc instead of rewriting it by hand.

## Decisions file

`<list>_decisions.csv` (UTF-8 CSV, or `.xlsx`). The script keeps every existing line and only appends new open questions.

| Column | Meaning |
|---|---|
| `list` | Input file name this line applies to (blank = any list) |
| `match` | Original domain (`acme.com`), `row:12`, or company name. Always matched against the **original** file, so lines keep working on every rerun |
| `action` | `keep` (clears every review/remove flag on that row), `drop` (removes it), `edit` (applies the values below). Blank = still open |
| `company`, `domain`, `website`, `linkedin` | New values. They work with any action, and an edited domain is re-checked live |
| `note` | Reason, shown in the flags |
| `row`, `current_company`, `current_domain`, `issue`, `suggestion` | Context written by the script; ignored on input |

## Standing rules (automatic, no question asked)

Set in `RULES` at the top of the script:
- `keep_parent_drop_subsidiary`: in a `--parent-map` group, the row matching the parent (by name, domain brand, or `keep=yes`) is kept and the others are marked `SUBSIDIARY` (remove).
- `keep_bot_blocked`: a site that times out, errors or returns 401/403/429, but has DNS and a mail server, is kept with an info note (`DOMAIN_BOT_BLOCKED`).
- `drop_hijacked_domains`: a domain whose page or redirect shows gambling or spam content is marked `DOMAIN_HIJACKED` (remove).
- `fix_careers_domains`: `jobs.` / `careers.` subdomains become the main domain. Careers pages and tracking parameters (`utm_*`, `gclid`, `scid`, ...) are removed from the website. When a domain changes, the website follows it.

## What the output contains

`<list>_QA.xlsx`
- **Summary**: overall counts, decisions applied, open questions, rows flagged per check.
- **QA Results**: every original row plus `QA Severity`, `Suggested Action`, `QA Flags`, `Group ID` and cleaned name, company, domain and website columns. Red = remove, yellow = review, blue = auto-fix.
- **Groups**: each group, why it was grouped, and its outcome (parent kept, or needs a decision).
- **Clean List**: rows not marked `remove`, with auto-fixes and decision edits applied.
- **Decisions**: the decisions lines for this list.

Also: `<list>_QA_clean.csv` (ready for Clay or a sequencer), `<list>_decisions.csv`, `<list>_QA_summary.md`.

## Severity

- **remove**: duplicates, block list matches, invalid or verifier-invalid emails, dead, parked, invalid or hijacked domains, free-email company domains, no mail server, subsidiaries of a kept parent, rows dropped by decision.
- **review**: needs a human call. Examples: catch-all, role-based or free emails; possible duplicates; rows also in an earlier list; unresolved groups; redirects; careers-site domains; sites that are down with no mail server; over the per-account cap; name, title, LinkedIn or personalization problems.
- **auto-fix**: safe cleanups already applied in the clean list: names, casing, company suffixes and taglines, domain and website cleanup, careers subdomains, whitespace, encoding, decision edits.
- **info**: noted, but the row stays clean. Examples: bot-blocked sites, a parent kept from its group, review flags cleared by a `keep` decision.

## Checks performed

| Area | Checks |
|---|---|
| Names | missing, prefixes, credentials, nicknames, emojis/special characters, casing, initials only, digits, identical first and last, first name looks like full name, swapped first/last, "Last, First", email doesn't match name |
| Email | missing, bad syntax, role-based, free provider, email domain differs from company domain, verifier invalid or risky, no MX record |
| LinkedIn | malformed, company URL in person column, Sales Navigator URL |
| Title | missing, junk, non-decision-maker keywords |
| Account | more contacts per company than the cap |
| Company / domain | missing, legal suffix and tagline cleanup, same domain under different names, invalid or free domain, dead, not responding, server error, bot-blocked, parked, hijacked (spam / gambling), careers subdomain or careers site, redirects to a different company |
| Website | careers pages, tracking parameters, out of step with a changed domain |
| Duplicates | same email, LinkedIn, or name at the same company, and possible duplicates; for company lists same domain, same company LinkedIn, same name with different domain; rows already in an earlier list in the same run |
| Groups | same brand on different domain endings, shared redirect target, shared company LinkedIn, shared name stem, parent map (keeps the parent automatically) |
| Block list | email, LinkedIn, domain, person + domain, company name, company names that look like a blocked domain |
| Structure | extra spaces, broken characters |
| Personalization | empty, placeholders, AI artifacts, mentions a different company, very long |

## Customising

Edit the settings block at the top of `scripts/qa_check.py`:
- `RULES`: turn standing rules on or off.
- `MAX_PER_ACCOUNT_DEFAULT`, `TITLE_EXCLUDE`, `ROLE_PREFIXES`, `FREE_EMAIL_DOMAINS`, `CREDENTIALS`, `NAME_PREFIXES`, `LEGAL_SUFFIXES`.
- `CAREERS_SUBDOMAINS`, `SPAM_MARKERS`, `BOT_CHALLENGE_HOSTS`, `PARKED_MARKERS`.
- `FLAG_INFO`: change any check's severity.
