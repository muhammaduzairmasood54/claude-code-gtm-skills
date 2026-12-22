# Claude Code GTM skills

Two [Claude Code](https://docs.claude.com/en/docs/claude-code) skills and two subagents for the list work that comes up on every outbound job:

| | What you say | What you get |
|---|---|---|
| **target-list-builder** | "Find me 500 companies like these 10" | Exactly N companies that fit your ICP, each one checked live and scored, with a log of which source produced what |
| **lead-list-qa** | "QA this Clay export before it goes to the sequencer" | A flagged workbook, a clean CSV and **one** table of questions for you; your answers go into a decisions file and a rerun rebuilds everything in seconds |

The two are built to work together: target-list-builder runs lead-list-qa on its own output before it hands the list back.

The idea behind both: **the script makes the decisions, the model makes the judgement calls.** A Python script owns the state, the counting and the "what next" logic. Claude does what a script can't: reading websites, deciding if a company fits, spotting that two companies are one group.

## Why

Doing this in plain chat goes wrong in predictable ways. The model rescores companies it has already seen, pulls far more data than the target needs (and pays for it), stops early, or "fixes" a list by hand so the counts no longer add up. Each skill moves those decisions into code:

- **target-list-builder** prints a `DECISION:` line after every step (pull more, switch source, score, stop) and the skill tells Claude to follow it exactly.
- **lead-list-qa** never lets the model edit an output. Every keep / drop / edit goes into a decisions file and the script rebuilds every output from the original list.

## Install

```bash
git clone https://github.com/muhammaduzairmasood54/claude-code-gtm-skills
cd claude-code-gtm-skills
pip install -r requirements.txt

cp -r skills/* ~/.claude/skills/
cp agents/*.md ~/.claude/agents/
```

Restart Claude Code. Then, in any folder:

```
QA examples/sample_leads.csv, block list examples/do_not_contact.txt
Find me 50 companies like the ones in examples/seeds.csv
```

### What target-list-builder needs

- The **GetLeads MCP server** for database filters and seed lookups. Or set `PROSPEO_API_KEY` and use `--filter-source prospeo` instead.
- Optional: `PROSPEO_API_KEY` (filters and lookalikes) and `EXA_API_KEY` (semantic company search). Any source whose key is missing is skipped automatically.
- Web lookalike scouting (`company-scout`) needs nothing extra. It uses Claude's own WebSearch and WebFetch.

Keys are read from environment variables only. The skill tells Claude never to ask for a key in the chat.

lead-list-qa needs no keys. It runs offline with `--no-domains`, or against the live web (plain HTTP and DNS, no paid services).

---

## lead-list-qa

### The 3-turn loop

1. **Run.** `qa_check.py` reads one or more lists (CSV, TSV or XLSX), detects the columns, and runs 60+ checks. Domain checks are live: DNS, HTTP status, parked and spam pages, redirects, careers sites, and an MX check for sites that block bots.
2. **One question table.** Claude makes the calls a script can't (parent companies, rebrands, defunct firms) and shows every open question in **one** table with a proposed answer. You approve it or change some lines.
3. **Rerun.** Answers go into `<list>_decisions.csv` (and `parent_map.csv` for groups). The rerun rebuilds the workbook, clean CSV and summary from the original file. Domain checks are cached, so this takes seconds.

### Worked example (in this repo)

`examples/sample_leads.csv` is 15 made-up contacts at real public companies, with problems planted on purpose. This is the real output of running it with live domain checks:

**Run 1:** 3 rows removed straight away, 8 questions for the user.

| Row | Planted problem | What the script did |
|---|---|---|
| 9 | Exact copy of row 2 | `DUPLICATE`: removed |
| 16 | `freshworks.com` is on the do-not-contact list | `BLOCKLIST`: removed |
| 8 | Domain that doesn't exist | `DOMAIN_DEAD`: removed |
| 3 | "Dr. Ben" / "Carter PhD" | `NAME_PREFIX`: cleaned automatically |
| 3 | `Hi {{first_name}}` in the opener | `P_PLACEHOLDER`: question |
| 4 | `info@` address | `EMAIL_ROLE`: question |
| 5 | twitter.com now redirects to x.com | `DOMAIN_REDIRECT`: question (rebrand or acquisition?) |
| 10 | Gmail address and "As an AI language model…" in the opener | `EMAIL_FREE` and `P_AI_ARTIFACT`: question |
| 12–15 | 4 contacts at Salesforce, cap is 3 | `OVER_CAP`: question |

Instagram and Meta are both on the list. The script can't know one owns the other, so this is Claude's job in the judgement pass: it proposes a parent map (`examples/parent_map.csv`).

**Run 2**, with the answers in `examples/decisions.example.csv` and the parent map: **0 open questions, 7 of 15 rows in the clean list**. 4 dropped by decision, 1 edited (Twitter → X, x.com), Instagram dropped as a subsidiary of Meta. One row stays flagged for review: after the rebrand edit, the contact's email is still `@twitter.com`, so `EMAIL_DOMAIN_MISMATCH` fires. That's the kind of knock-on problem a hand-edit would miss.

To reproduce it:

```bash
cd examples
python ../skills/lead-list-qa/scripts/qa_check.py sample_leads.csv --blocklist do_not_contact.txt
cp decisions.example.csv sample_leads_decisions.csv
python ../skills/lead-list-qa/scripts/qa_check.py sample_leads.csv --blocklist do_not_contact.txt --parent-map parent_map.csv
```

### On client lists

Numbers from real runs (client and company names withheld):

- **A Tier 1 account list, 66 → 58 clean.** 5 dropped by decision, 3 subsidiaries of companies already on the list dropped through the parent map, and 12 sites that block bots kept after the DNS + MX check, instead of being sent to review.
- **100 rows of domain-finder output → 97 clean.** 40 company names cleaned, and 2 rebrands caught because the old domain now redirects to a new one.
- The domain checker is also built into [company-domain-resolver](https://github.com/muhammaduzairmasood54/company-domain-resolver), as a copied module.

### What it checks

| Area | Checks |
|---|---|
| Names | prefixes, credentials, nicknames, emojis, casing, initials only, digits, swapped or reversed first/last, name doesn't match email |
| Email | syntax, role inboxes, free providers, email domain ≠ company domain, verifier invalid/risky, no MX record |
| LinkedIn & title | malformed URLs, company URL in the person column, Sales Navigator URLs, missing/junk/non-decision-maker titles |
| Domains | dead, not responding, server error, parked, hijacked (spam or gambling), redirects to a different company, careers subdomains and careers sites, bot-blocked (kept if DNS and MX are fine) |
| Duplicates & groups | exact and possible duplicates, rows already in an earlier list in the same run, same brand on different TLDs, shared redirect target, shared company LinkedIn, parent maps |
| Block lists | email, LinkedIn, domain, person + domain, company name |
| Personalisation | empty, leftover placeholders, AI artefacts, mentions a different company, too long |
| Account | more contacts per company than the cap |

Each check has a severity (`remove`, `review`, `auto-fix`, `info`) that you can change in `FLAG_INFO` at the top of the script. The full list is in [skills/lead-list-qa/SKILL.md](skills/lead-list-qa/SKILL.md).

---

## target-list-builder

### How the loop works

You give it a target N, 5–15 seed companies, an ICP in a sentence or two, and exclusion files. Then:

1. **Fingerprint the seeds** (industries, size, geography, keywords) and write two filter sets, tight and broad. Their counts are checked for free first.
2. **Write the ICP prompt once, with you.** The first round of verdicts is shown to you as a table. Corrections go into the prompt and that round is rescored. After that you see nothing until the end.
3. **Loop.** Run `tlb.py status` and do what the `DECISION` line says:

```
DECISION: PULL rung=filter_tight source=getleads rows=100 export_max_rows=100
DECISION: PROCESS rows=100
DECISION: SCORE launch icp-qualifier sub-agents on 5 batch file(s): ...
DECISION: MERGE
DECISION: STOP 58 qualified >= target 50 + buffer (58) -> run report
```

4. **QA** the result with lead-list-qa, mark what QA removed with `tlb.py drop`, and if that takes the list below target the loop carries on where it stopped.

### Sources ("rungs"), cheapest and closest first

| # | Rung | Source |
|---|---|---|
| 1 | `filter_tight` | GetLeads or Prospeo: industry + size + geography + 1–3 keywords |
| 2 | `prospeo_seed_lookalikes` | Prospeo lookalikes of the seeds |
| 3 | `seed_lookalikes` | `company-scout` subagents searching the web: directories, association member lists, "alternatives to" pages, exhibitor lists |
| 4 | `prospeo_qualified_lookalikes` | Prospeo lookalikes of companies already qualified with high confidence |
| 5 | `qualified_lookalikes` | Web scouting from those companies |
| 6 | `exa_similar` | Exa semantic company search |
| 7 | `filter_broad` | Industry + size + geography only |

The script leaves a rung when it runs out of results, its last round qualified under 20%, its last pull was over 40% companies already seen, or reaching the target at its hit rate would break the pull limit. A rung whose API key is missing is skipped.

### The rules the script enforces

- **Probe, then size.** The first round on a new rung is 100 companies. Later rounds are sized from that rung's hit rate: ⌈still needed ÷ hit rate × 1.3⌉, between 50 and 500.
- **Never score a company twice.** `seen.csv` holds every company ever seen (seed, excluded, dead, duplicate, qualified, rejected), matched on domain and name. A redirect to a company already seen counts as a duplicate.
- **Nothing gets lost.** If a scoring subagent skips a company, `merge` puts it back in the queue instead of marking it rejected.
- **Stop at target + buffer** (15% by default), not when the market runs out.

### Two subagents, two models

| Agent | Model | Tools | Job |
|---|---|---|---|
| `icp-qualifier` | Haiku | Read, Write only | Scores a batch of 20 companies from evidence already scraped (homepage text, database fields). It can't browse, so it can't make facts up. It is told to favour recall and to give a low confidence when evidence is thin. |
| `company-scout` | Sonnet | WebSearch, WebFetch | Finds real companies similar to a set of examples, each one with an evidence URL. 3–5 run in parallel, each with a different search angle. |

Scoring is the high-volume step, so it runs on the cheapest model. That works because the hard part (getting the evidence) is done by the script first.

### Costs

These are the per-unit prices the script plans around. No full end-to-end cost per 500 companies has been measured yet.

| Source | Unit cost |
|---|---|
| GetLeads export | 1 credit per company; a later pull on the same rung re-exports earlier rows |
| Prospeo | 1 credit per page of 25; a repeat of the same request within 30 days is free |
| Exa | about $0.02 per search |
| Web scouting and scoring | Claude usage only |

### Run folder

```
run.json        settings, thresholds, rungs, filters, state
seen.csv        every company ever seen and its status
icp-prompt.txt  the ICP prompt
incoming/       raw pulls
pages/          scraped website text
batches/        files for scoring
results/        icp-qualifier verdicts
log.txt         every pull, round and rung change
qualified.csv, rejected.csv, summary.md   after report
```

Thresholds can be changed per run: `tlb.py config <run> thresholds.min_hit_rate 0.3`. They're all listed in [skills/target-list-builder/SKILL.md](skills/target-list-builder/SKILL.md).

---

## Tests

```bash
pytest -q
```

17 offline tests, no API keys and no network:
- **target-list-builder:** seed loading, de-duplication on ingest, leaving a rung on a high duplicate rate or a low hit rate, round sizing, stopping at target + buffer, and re-queuing companies that a scoring agent skipped.
- **lead-list-qa:** every planted problem in the example list is flagged, and the example decisions plus the parent map close every open question.

## How it evolved

- **Both started as chat prompts.** The same two jobs came up on every client job, and in chat they drifted: rescoring, over-pulling, hand-edited lists whose counts didn't match.
- **lead-list-qa came first**, and got the decisions file once it was clear that reruns were the normal case, not the exception.
- **Bot-blocked sites flooded the review queue** on real lists. The DNS + MX check now keeps them automatically when the company clearly still exists.
- **target-list-builder was built script-first** for the same reason: every "pull more, switch source or stop" call is made in code, so the model can't drift.

## Limitations

- target-list-builder relies on GetLeads (an MCP server) or Prospeo for its filter rungs. With neither, it runs on web scouting and Exa only, which is slower.
- Website checks get blocked by some sites. Those companies are still scored, from database fields only, with a low confidence.
- lead-list-qa's group detection finds shared brands, redirects and LinkedIn pages. Ownership it can't see (Instagram → Meta) needs Claude or you to add a parent map line.
- The checks are tuned for B2B lists in English-speaking and European markets.

## Repo layout

```
skills/target-list-builder/   SKILL.md + scripts/tlb.py
skills/lead-list-qa/          SKILL.md + scripts/qa_check.py
agents/                       icp-qualifier.md, company-scout.md
examples/                     seeds, a sample lead list, block list, parent map, decisions
tests/                        offline pytest suite
```

## Related

- [company-domain-resolver](https://github.com/muhammaduzairmasood54/company-domain-resolver): turns a names-only company list into verified domains. It includes a copy of lead-list-qa's domain checker.

## Licence

MIT. See [LICENSE](LICENSE).
