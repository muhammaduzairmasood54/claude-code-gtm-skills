---
name: target-list-builder
description: Builds a list of exactly N ICP-fit companies (for example "find me 500 companies like these") and stops as soon as the target plus a buffer is reached, instead of mapping the whole market. Starts from seed companies and an ICP. Pulls in steps from GetLeads or Prospeo filters, Prospeo lookalikes, Exa company search and web lookalike scouting (good for niche, hard-to-find companies). Checks every website live, scores each company with Claude icp-qualifier sub-agents, never rescores a company it has already seen, and lets a script decide when to pull more, change source or stop. Use when the user asks to build, find, expand or source a target account list, prospect list or lookalike list of a given size, or "more companies like these".
---

# Target List Builder

Delivers **N companies that fit the ICP**, verified live and scored by Claude, using as few pulls as possible.

The script `scripts/tlb.py` keeps all state in a run folder and **makes every loop decision**. Every state-changing command ends with a line like this:

```
DECISION: <ACTION> <details>
```

**Follow the DECISION line exactly.** Don't decide on your own to pull more, change source or stop. The thresholds live in `run.json` (see "Tuning" at the end).

```
TLB = python "<skill-dir>/scripts/tlb.py"     # <skill-dir> = folder of this SKILL.md
RUN = <working dir>/lists/<short-name>       # one folder per list
```

Requirements: Python 3 with `requests` (`pip install requests`). Sub-agents: `icp-qualifier` (Haiku, scoring) and `company-scout` (web lookalikes), both in `~/.claude/agents/`.

API keys are optional and are read from environment variables (on Windows the script also checks the user registry, so a key set with `setx` works without restarting Claude Code): `PROSPEO_API_KEY` turns on the Prospeo rungs and `EXA_API_KEY` turns on the Exa rung. A rung whose key is missing is skipped. Never ask the user to paste a key into the chat.

## 1. Inputs (one message, ask only for what's missing)
- **Target N.** The buffer defaults to 15%.
- **5–15 seed companies** (domains are best), as a file or pasted.
- **The ICP in a sentence or two**, plus hard rules: geography, headcount, must-have / must-not-have.
- **Exclusions:** customers, earlier lists, do-not-contact. Use files where possible.
- Optional limits: maximum companies pulled (default 4,000) and maximum rounds (default 12).
- **Filter source** for the `filter_tight` and `filter_broad` rungs:
  - **Prospeo** (`--filter-source prospeo`): the default when `PROSPEO_API_KEY` is set. It costs 1 credit per 25 companies, pages properly and never pays twice for the same rows.
  - **GetLeads** (default): 1 credit per company, and later pulls re-export earlier rows.

```
$TLB init "$RUN" --target 500 --icp "<one-line ICP>" --seeds seeds.csv --exclude customers.csv old_list.csv
```
Seeds can also be given inline with `--seed acme.com beta.io`.

## 2. Fingerprint the seeds
1. Run `lookup_company` (GetLeads MCP) for each seed domain. That's 1 credit per company found.
2. Note what the seeds share: industries (exact GetLeads values, checked with `get_available_values field=industries`), size bands, countries, description keywords and technologies.
3. Record coverage, meaning the share of seeds that GetLeads found: `$TLB config "$RUN" seed_coverage 0.7`
4. Write two filter sets. Check each with `count_companies`, which is free:
   - **filter_tight:** industry + size + geography + 1–3 description keywords. Aim for a count of about 2–10 × N.
   - **filter_broad:** industry + size + geography only.
   ```
   $TLB config "$RUN" filters.filter_tight '{"industries":["..."],"company_size":["11 to 50","51 to 200"],"headquarters_countries":["United Kingdom"],"company_description":"kw1,kw2"}'
   $TLB config "$RUN" filters.filter_broad '{...}'
   ```
   If the seeds span 4 or more unrelated industries with no shared keywords, skip the tight filters: `$TLB config "$RUN" seed_coverage 0`

   **Prospeo filters** (with `--filter-source prospeo`): use Prospeo's filter JSON instead. Get exact location, industry and technology values with the free `$TLB prospeo-suggest location_search "united kingdom"` (also `industry_search` and `technology_search`). To size a filter, run a 1-page pull (`prospeo --max-pages 1`); its `total_count` is saved in `run.json` under `state.prospeo_cursor`.
   ```
   $TLB config "$RUN" filters.filter_tight '{"company_industry":{"include":["Software Development"]},"company_keywords":{"include":["kw1","kw2"]},"company_location_search":{"include":["United Kingdom"]},"company_headcount_custom":{"min":10,"max":500}}'
   ```
   To limit **Prospeo lookalikes** to a geography or size, save the same kind of JSON (without keywords) as `filters.prospeo_base`. Prospeo lookalike search needs the Starter plan or higher. On a lower plan, the script detects that on the first call and skips both Prospeo lookalike rungs by itself.

## 3. Write and tune the ICP prompt (with the user, once)
1. Write `$RUN/icp-prompt.txt`. Cover what the company does, who it sells to, include signals, exclude rules (competitors, agencies, resellers, wrong segments), hard size and geography limits, and 3–5 fit and non-fit examples taken from the seeds. Write for **recall**: anything that plausibly fits qualifies.
2. Tune it on the **first probe round** (step 4). Before merging round 1, show the user a table of its verdicts (company, verdict, confidence, reason) and ask them to flag mistakes.
3. If they correct anything: update the prompt, delete `$RUN/results/r01-*.jsonl`, rescore those batches and show the table again. Stop after a round with no corrections, or after 3 rounds. Then run `merge`.
4. After round 1, show the user nothing more until the end, unless a DECISION says `ASK_USER`.

## 4. The loop: run `$TLB status "$RUN"`, then follow the DECISION

| DECISION | What you do |
|---|---|
| `SET_FILTERS rung=X` | Save the filters for that rung (step 2), then run `status`. |
| `PULL rung=X source=getleads rows=R export_max_rows=M` | Call `export_companies` with `confirmed: true`, `max_rows: M`, the saved `filters.X` for that rung, and `columns` set to company name, domain, LinkedIn URL, industry, size, HQ country and description. Poll `check_company_export` until it finishes, then run `$TLB ingest "$RUN" --rung X --url "<export_url>" --requested M`. Add `--total-available <count>` if you ran `count_companies`. |
| `PULL rung=X source=web rows=R` | Run `$TLB seeds "$RUN" --rung X` to get example companies (JSON). Launch **3–5 `company-scout` sub-agents in parallel, in one message**. Give each a different subset of examples and a different `ANGLE` (directories and associations / "alternatives to" and review sites / events and exhibitors / niche-keyword and geography searches), with `COUNT` = ⌈R ÷ agents × 1.2⌉ and `OUT` = `$RUN/incoming/X-<round>-<k>.csv`. Then run `$TLB ingest "$RUN" --rung X --file <csv>` on each file. |
| `PULL rung=X source=prospeo rows=R` | Run `$TLB prospeo "$RUN" --rung X --rows R`. It pages through the results (filters, or `company_lookalike` per seed in round-robin), waits at least 450 ms between requests, ingests the rows and prints the next DECISION. Each page of 25 costs 1 credit, and a repeat of the same request within 30 days is free. |
| `PULL rung=X source=exa rows=R` | Run `$TLB exa "$RUN" --rows R`. It runs an Exa company search per seed (high-confidence qualified companies first), costs about $0.02 per search, excludes companies already seen, ingests the results and prints the next DECISION. For niche markets, add 2–4 sharp `--query "<what these companies do, for whom, where>"` lines; these run first. |
| `PROCESS rows=R` | Run `$TLB process "$RUN" --rows R`. It checks websites live (dead and parked sites are dropped, redirects to companies already seen are marked as duplicates) and writes batch files of 20 to score. |
| `SCORE ... files` | Launch **one `icp-qualifier` sub-agent per batch file, all in one message** (up to about 10 at a time; send the rest in the next message). For each, pass `ICP_PROMPT=$RUN/icp-prompt.txt`, `BATCH=$RUN/batches/<file>` and `RESULTS=$RUN/results/<file>` (same file name). Then run `$TLB merge "$RUN"`. |
| `MERGE` | Run `$TLB merge "$RUN"`. |
| `STOP` | Go to step 5. |
| `ASK_USER ...` | Use AskUserQuestion with the options the line gives (raise the limit, accept the current count, loosen the ICP, add seeds or filters, set `EXA_API_KEY`). Apply the answer with `config`, then run `status`. |

Rules:
- Run commands one after another, never at the same time. They share `seen.csv`.
- If a sub-agent fails or skips companies, `merge` puts those companies back in the queue. Don't fix result files by hand. If a batch keeps failing, rerun it once, then use `merge --allow-missing`.
- GetLeads exports always start from the top of the results, so a follow-up export on the same rung re-exports earlier rows. `ingest` drops the overlap, but those rows still cost credits. That's why the first pull on each rung is a 100-row probe and later pulls are sized to finish the job.
- Keep the user posted with one short line per round (round, rung, qualified/target).

## 5. QA and deliver
1. Run `$TLB report "$RUN"`. It writes `qualified.csv` (sorted by confidence), `rejected.csv` and `summary.md`.
2. Run the `/lead-list-qa` skill on `$RUN/qualified.csv`, with the user's exclusion files as `--blocklist`. It catches same-group companies, careers-site domains and anything the live check missed.
3. Mark the companies QA removed: `$TLB drop "$RUN" --file <csv or txt of removed domains> --reason "QA: <why>"`. That command prints a DECISION. If the list is now below target + buffer, the loop carries on from where it stopped. Go back to step 4, then rerun steps 5.1–5.2.
4. Report back: the qualified count and the confidence split, the summary table (pulls per rung and hit rates), the file paths, and what QA removed. Offer next steps: GetLeads contacts for these accounts (`search_contacts` with `domains`), or a Google Sheet.

## Run folder
```
run.json        settings, thresholds, rungs, filters, state
seen.csv        every company ever seen: seed / excluded / pending / scraped / batched / dead / duplicate / qualified / rejected
icp-prompt.txt  the ICP prompt
incoming/       raw pulls (GetLeads exports, scout CSVs, Exa)
pages/          scraped website text per round
batches/        rNN-bKK.jsonl for scoring (+ .merged markers)
results/        icp-qualifier verdicts, same file names
log.txt         every pull, round and rung change
```

A later run for "500 more" should pass the earlier `qualified.csv` (and `rejected.csv`, to avoid rescoring) as `--exclude`.

## Tuning (`config "$RUN" thresholds.<key> <value>`)
| key | default | meaning |
|---|---|---|
| `min_hit_rate` | 0.20 | Leave a rung if the last round on it qualified less than this |
| `max_dup_rate` | 0.40 | Leave a rung if the last pull was more duplicates than this |
| `probe_size` | 100 | Size of the first round on a new rung |
| `min_round` / `max_round` | 50 / 500 | Limits on each round's size: ⌈needed ÷ hit rate × `overshoot` (1.3)⌉ |
| `seed_coverage_min` | 0.60 | Skip the tight filters if fewer seeds than this are found in GetLeads |
| `lookalike_seed_conf` | 0.80 | Lowest confidence for a qualified company to be used as a lookalike seed |
| `batch_size` | 20 | Companies per scoring sub-agent |
| `prospeo_min_tier` | T2 | Prospeo lookalike similarity floor: T1 is the closest, T3 the broadest |

The default rung order is `filter_tight → prospeo_seed_lookalikes → seed_lookalikes → prospeo_qualified_lookalikes → qualified_lookalikes → exa_similar → filter_broad`. Rungs whose key or plan is missing are skipped automatically. To change it, edit `rungs` in `run.json` (for example, put `seed_lookalikes` first for very niche markets). A rung is left when it's out of results, its hit rate is too low, its duplicate rate is too high, or reaching the target at its hit rate would break the pull limit.
