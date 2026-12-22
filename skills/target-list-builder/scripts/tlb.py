#!/usr/bin/env python3
"""Target List Builder engine.

Builds a list of N ICP-fit companies, stopping as soon as the target (+ buffer) is reached.
Claude does the parts a script can't (GetLeads MCP exports, web scouting, scoring with
icp-qualifier sub-agents). This script keeps the state and makes every loop decision.

Every command that changes state ends by printing one line:
    DECISION: <ACTION> ...
Claude follows that line exactly.

Commands:
    init     create a run folder (run.json, seen.csv) with seeds and exclusions
    config   set a value in run.json (dotted key, JSON value)
    status   print progress and the next DECISION
    ingest   add pulled companies (CSV file or URL) to the queue, de-duplicated
    seeds    pick seed companies for a lookalike pull (marks them used)
    exa      pull Exa company-search results (needs EXA_API_KEY)
    prospeo  pull Prospeo filter or lookalike results (needs PROSPEO_API_KEY)
    prospeo-suggest  free lookup of exact Prospeo filter values
    process  scrape the next N queued companies live and write scoring batches
    merge    read qualifier results, update verdicts, print DECISION
    drop     mark companies removed by QA and re-open the loop if below target
    report   write qualified.csv, rejected.csv and summary.md
"""
import argparse
import concurrent.futures as cf
import csv
import datetime as dt
import glob
import html
import json
import math
import os
import re
import sys
import urllib.parse

try:
    import requests
except ImportError:  # pragma: no cover
    sys.exit("Missing dependency: pip install requests")

csv.field_size_limit(10_000_000)

SEEN_FIELDS = [
    "key", "domain", "name", "linkedin_url", "industry", "headcount", "country",
    "description", "source", "rung", "round_added", "status", "round_processed",
    "site_status", "final_url", "confidence", "reason",
]
# status values: seed, excluded, pending, scraped, batched, dead, duplicate, qualified, rejected

DEFAULT_RUNGS = [
    {"name": "filter_tight", "source": "getleads",
     "about": "Tight GetLeads filters from the seed fingerprint"},
    {"name": "prospeo_seed_lookalikes", "source": "prospeo", "mode": "lookalike_seeds",
     "about": "Prospeo company_lookalike on each seed domain (only if PROSPEO_API_KEY is set)"},
    {"name": "seed_lookalikes", "source": "web",
     "about": "company-scout sub-agents find companies similar to the seeds"},
    {"name": "prospeo_qualified_lookalikes", "source": "prospeo", "mode": "lookalike_qualified",
     "about": "Prospeo company_lookalike on high-confidence qualified companies"},
    {"name": "qualified_lookalikes", "source": "web",
     "about": "company-scout sub-agents find companies similar to high-confidence qualified ones"},
    {"name": "exa_similar", "source": "exa",
     "about": "Exa findSimilar on seeds + qualified companies (only if EXA_API_KEY is set)"},
    {"name": "filter_broad", "source": "getleads",
     "about": "Broad GetLeads filters (industry + headcount + location only)"},
]

DEFAULT_THRESHOLDS = {
    "min_hit_rate": 0.20,       # move rung when the last round on it qualified less than this
    "max_dup_rate": 0.40,       # move rung when the last pull was more duplicates than this
    "probe_size": 100,          # first round on a new rung
    "min_round": 50,
    "max_round": 500,
    "overshoot": 1.3,
    "seed_coverage_min": 0.60,  # below this, skip filter_tight
    "lookalike_seed_conf": 0.80,
    "lookalike_seeds_per_round": 10,
    "batch_size": 20,
    "evidence_chars": 3500,
    "prospeo_min_tier": "T2",   # company_lookalike similarity floor: T1 closest .. T3 broadest
}

PARKED_PATTERNS = [
    "domain is for sale", "this domain may be for sale", "buy this domain", "domain for sale",
    "this domain is parked", "parked free", "parkingcrew", "sedoparking", "sedo.com",
    "hugedomains", "dan.com", "afternic", "godaddy.com/domainsearch", "domain has expired",
    "this domain has been registered", "is available for purchase", "bodis.com",
    "website coming soon", "under construction",
]
BLOCK_CODES = {401, 403, 406, 429, 503}
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


# ----------------------------------------------------------------- helpers
def get_key(name):
    """API key from the environment, falling back to the Windows user environment in the
    registry (so a key set with SetEnvironmentVariable works before Claude Code restarts)."""
    v = os.environ.get(name)
    if v:
        return v
    if os.name == "nt" and not os.environ.get("TLB_NO_REGISTRY"):
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
                return winreg.QueryValueEx(k, name)[0] or ""
        except OSError:
            return ""
    return ""


def now():
    return dt.datetime.now().isoformat(timespec="seconds")


def norm_domain(v):
    if not v:
        return ""
    v = str(v).strip().lower()
    if not v or v in {"nan", "none", "null", "-"}:
        return ""
    if "linkedin.com" in v:
        return ""
    if "://" not in v:
        v = "http://" + v
    try:
        host = urllib.parse.urlparse(v).hostname or ""
    except ValueError:
        return ""
    host = host.strip(".")
    if host.startswith("www."):
        host = host[4:]
    return host if "." in host else ""


def root_domain(host):
    """Cheap registrable-domain guess, good enough to spot cross-company redirects."""
    parts = host.split(".")
    if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in {
            "co", "com", "org", "net", "ac", "gov", "ltd", "plc", "edu"}:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def norm_linkedin(v):
    if not v:
        return ""
    m = re.search(r"linkedin\.com/(company|school|showcase)/([^/?#]+)", str(v).lower())
    return f"https://www.linkedin.com/company/{m.group(2)}" if m else ""


def norm_name(v):
    v = re.sub(r"[^a-z0-9 ]", " ", str(v or "").lower())
    v = re.sub(r"\b(inc|llc|ltd|limited|corp|corporation|co|company|gmbh|plc|group|the)\b", " ", v)
    return re.sub(r"\s+", " ", v).strip()


def make_key(domain, linkedin, name):
    if domain:
        return domain
    if linkedin:
        return "li:" + linkedin.rsplit("/", 1)[-1]
    n = norm_name(name)
    return "name:" + n if n else ""


def load_run(d):
    p = os.path.join(d, "run.json")
    if not os.path.exists(p):
        sys.exit(f"No run.json in {d}. Run init first.")
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def save_run(d, run):
    tmp = os.path.join(d, "run.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(run, f, indent=2)
    os.replace(tmp, os.path.join(d, "run.json"))


def load_seen(d):
    p = os.path.join(d, "seen.csv")
    if not os.path.exists(p):
        return []
    with open(p, encoding="utf-8", newline="") as f:
        return [dict(r) for r in csv.DictReader(f)]


def save_seen(d, rows):
    tmp = os.path.join(d, "seen.csv.tmp")
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=SEEN_FIELDS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in SEEN_FIELDS})
    os.replace(tmp, os.path.join(d, "seen.csv"))


class Index:
    """Lookup of everything already seen, by domain, LinkedIn URL and name key."""

    def __init__(self, rows):
        self.by = {}
        for r in rows:
            self.add(r)

    def keys_for(self, r):
        ks = []
        if r.get("domain"):
            ks.append("d:" + r["domain"])
        if r.get("final_url"):
            fd = norm_domain(r["final_url"])
            if fd:
                ks.append("d:" + fd)
        if r.get("linkedin_url"):
            ks.append("l:" + r["linkedin_url"])
        if not r.get("domain") and not r.get("linkedin_url") and r.get("name"):
            ks.append("n:" + norm_name(r["name"]))
        return ks

    def find(self, r):
        for k in self.keys_for(r):
            if k in self.by:
                return self.by[k]
        return None

    def add(self, r):
        for k in self.keys_for(r):
            self.by.setdefault(k, r)


def read_table(path):
    """Read CSV/TSV/TXT into a list of dicts with lower-cased headers."""
    with open(path, encoding="utf-8-sig", newline="") as f:
        sample = f.read(4096)
        f.seek(0)
        if path.lower().endswith(".txt") or ("," not in sample and "\t" not in sample):
            return [{"value": line.strip()} for line in f if line.strip()]
        delim = "\t" if sample.count("\t") > sample.count(",") else ","
        out = []
        for r in csv.DictReader(f, delimiter=delim):
            # rows with extra cells put them under key None as a list: ignore those cells
            out.append({k.strip().lower(): (v if isinstance(v, str) else "").strip()
                        for k, v in r.items() if k is not None})
        return out


COLS = {
    "domain": ["company domain", "domain", "company website", "website", "org domain",
               "org_domain", "url", "homepage", "company url", "website url", "value"],
    "name": ["company name", "company", "name", "co_name", "organization name", "org name"],
    "linkedin_url": ["company linkedin url", "company linkedin", "linkedin url", "linkedin",
                     "org_linkedin_url", "linkedin company url"],
    "industry": ["industry", "company industry", "industries"],
    "headcount": ["company size", "employees", "employee count", "headcount", "size",
                  "employee_profiles_on_linkedin", "number of employees"],
    "country": ["headquarters country", "hq country", "country", "company country", "location"],
    "description": ["company description", "description", "about", "short description", "why"],
}


def pick(r, field):
    for c in COLS[field]:
        if r.get(c):
            return r[c]
    for k, v in r.items():  # loose fallback: header contains the word
        if v and any(c in k for c in COLS[field][:2]):
            return v
    return ""


def to_row(r, source, rung, rnd, status):
    domain = norm_domain(pick(r, "domain"))
    linkedin = norm_linkedin(pick(r, "linkedin_url")) or norm_linkedin(r.get("value", ""))
    name = pick(r, "name")
    return {
        "key": make_key(domain, linkedin, name), "domain": domain, "name": name,
        "linkedin_url": linkedin, "industry": pick(r, "industry"),
        "headcount": pick(r, "headcount"), "country": pick(r, "country"),
        "description": pick(r, "description")[:1500], "source": source, "rung": rung,
        "round_added": str(rnd), "status": status,
    }


def rung_by_name(run, name):
    for i, r in enumerate(run["rungs"]):
        if r["name"] == name:
            return i, r
    sys.exit(f"Unknown rung '{name}'. Rungs: {[r['name'] for r in run['rungs']]}")


def rstate(run, name):
    return run["state"]["rungs"].setdefault(name, {
        "pulls": 0, "requested": 0, "ingested": 0, "new": 0, "exported": 0,
        "exhausted": False, "last_dup_rate": None, "processed": 0, "qualified": 0,
        "last_round_processed": 0, "last_round_qualified": 0, "skipped_reason": "",
    })


def log(d, msg):
    with open(os.path.join(d, "log.txt"), "a", encoding="utf-8") as f:
        f.write(f"{now()}  {msg}\n")


# ----------------------------------------------------------------- decision engine
def target_with_buffer(run):
    return math.ceil(run["target"] * (1 + run["buffer"]))


def counts(rows):
    c = {}
    for r in rows:
        c[r["status"]] = c.get(r["status"], 0) + 1
    return c


def open_batches(d):
    out = []
    for b in sorted(glob.glob(os.path.join(d, "batches", "*.jsonl"))):
        name = os.path.basename(b)
        if os.path.exists(os.path.join(d, "batches", name + ".merged")):
            continue
        out.append(name)
    return out


def rung_available(run, rung, rows):
    """Return '' if the rung can be used, else the reason it is skipped."""
    t = run["thresholds"]
    st = rstate(run, rung["name"])
    if rung["source"] == "exa" and not get_key("EXA_API_KEY"):
        return "EXA_API_KEY not set"
    if rung["source"] == "prospeo" and not get_key("PROSPEO_API_KEY"):
        return "PROSPEO_API_KEY not set"
    if rung["source"] == "prospeo" and rung.get("mode", "filters") != "filters"             and run["state"].get("prospeo_lookalike_blocked"):
        return "Prospeo plan has no lookalike search (needs Starter+)"
    if rung["name"] == "filter_tight" and st["processed"] == 0:
        cov = run["state"].get("seed_coverage")
        if cov is not None and cov < t["seed_coverage_min"]:
            return f"seed coverage {cov:.0%} < {t['seed_coverage_min']:.0%}"
    if rung["name"] == "qualified_lookalikes" or rung.get("mode") == "lookalike_qualified":
        active = [c for c in run["state"].get("prospeo_cursor", {}).get(rung["name"], {}).values()
                  if not c.get("done")]
        if not active and not unused_qualified_seeds(run, rows, rung["name"]):
            return "no unused qualified companies with high confidence yet"
    if rung.get("mode") == "lookalike_seeds" and not any(
            r["status"] == "seed" and r["domain"] for r in rows):
        return "no seed domains"
    return ""


def advance_reason(run, rung, rows, need):
    """Why the current rung should be left (empty string = keep going)."""
    t = run["thresholds"]
    st = rstate(run, rung["name"])
    skip = rung_available(run, rung, rows)
    if skip:
        return "skipped: " + skip
    if st["exhausted"]:
        return "no more results on this rung"
    if st["last_round_processed"] >= 25:
        hr = st["last_round_qualified"] / st["last_round_processed"]
        if hr < t["min_hit_rate"]:
            return f"last round hit rate {hr:.0%} < {t['min_hit_rate']:.0%}"
    if st["last_dup_rate"] is not None and st["last_dup_rate"] > t["max_dup_rate"]:
        return f"last pull {st['last_dup_rate']:.0%} duplicates > {t['max_dup_rate']:.0%}"
    if st["processed"] >= 25 and st["qualified"] > 0:
        hr = st["qualified"] / st["processed"]
        total = run["state"]["ingested_total"]
        if total + need / hr > run["limits"]["max_pulled"]:
            return (f"reaching the target at {hr:.0%} would need ~{int(need / hr)} more pulls,"
                    f" over the {run['limits']['max_pulled']} limit")
    return ""


def round_size(run, rung_name, need):
    t = run["thresholds"]
    st = rstate(run, rung_name)
    if st["processed"] == 0:
        return t["probe_size"]
    hr = st["qualified"] / st["processed"] if st["processed"] else 0
    if hr <= 0:
        return t["probe_size"]
    size = math.ceil(need / hr * t["overshoot"])
    return max(t["min_round"], min(t["max_round"], size))


def decide(d, run, rows, persist=True):
    t = run["thresholds"]
    c = counts(rows)
    tb = target_with_buffer(run)
    q = c.get("qualified", 0)
    need = tb - q

    ob = open_batches(d)
    if ob:
        missing = [b for b in ob if not os.path.exists(os.path.join(d, "results", b))]
        if missing:
            return ("SCORE", f"launch icp-qualifier sub-agents on {len(missing)} batch file(s): "
                    + " ".join(missing) + " -> then run merge")
        return ("MERGE", "results exist for all open batches -> run merge")

    if need <= 0:
        return ("STOP", f"{q} qualified >= target {run['target']} + buffer ({tb}) -> run report")

    if run["state"]["round"] >= run["limits"]["max_rounds"]:
        return ("ASK_USER", f"round limit {run['limits']['max_rounds']} reached with {q}/{tb} "
                "qualified. Ask: raise max_rounds, accept {q}, or add seeds/rungs.".replace("{q}", str(q)))

    queue = c.get("pending", 0) + c.get("scraped", 0)
    idx = run["state"]["rung_index"]
    changed = False

    # find a usable rung, advancing past exhausted / weak / unavailable ones
    while idx < len(run["rungs"]):
        rung = run["rungs"][idx]
        why = advance_reason(run, rung, rows, need)
        if not why:
            break
        st = rstate(run, rung["name"])
        if not st.get("left_reason"):
            st["left_reason"] = why
            log(d, f"leave rung {rung['name']}: {why}")
        idx += 1
        changed = True

    if changed and persist:
        run["state"]["rung_index"] = idx
        save_run(d, run)

    if idx >= len(run["rungs"]):
        if queue:
            return ("PROCESS", f"rows={queue} (every rung is used up; score what is left in the queue)")
        return ("ASK_USER", f"every rung is used up with {q}/{tb} qualified. Ask: accept {q}, "
                "loosen the ICP, add seeds/filters, or add a rung (e.g. set EXA_API_KEY).")

    rung = run["rungs"][idx]
    size = round_size(run, rung["name"], need)
    if queue >= size or (queue and queue >= t["min_round"]):
        return ("PROCESS", f"rows={min(queue, size)}")

    pull = max(t["min_round"], size - queue)
    left = run["limits"]["max_pulled"] - run["state"]["ingested_total"]
    if left <= 0:
        if queue:
            return ("PROCESS", f"rows={queue} (pull limit reached; score what is left)")
        return ("ASK_USER", f"pull limit {run['limits']['max_pulled']} reached with {q}/{tb} "
                "qualified. Ask: raise max_pulled or accept the list.")
    pull = min(pull, left)
    st = rstate(run, rung["name"])
    if rung["source"] == "getleads":
        f = run.get("filters", {}).get(rung["name"])
        if not f:
            return ("SET_FILTERS", f"rung={rung['name']} -> save GetLeads filters with: "
                    f"config <run> filters.{rung['name']} '<json>' then run status")
        return ("PULL", f"rung={rung['name']} source=getleads rows={pull} "
                f"export_max_rows={st['exported'] + pull} (already exported on this rung: "
                f"{st['exported']}; overlap is dropped by ingest)")
    if rung["source"] == "web":
        return ("PULL", f"rung={rung['name']} source=web rows={pull} -> run seeds, then "
                "company-scout sub-agents, then ingest their CSVs")
    if rung["source"] == "exa":
        return ("PULL", f"rung={rung['name']} source=exa rows={pull} -> run exa --rows {pull} "
                "(optionally --query \"<niche description>\" ...)")
    if rung["source"] == "prospeo":
        if rung.get("mode", "filters") == "filters" and not run.get("filters", {}).get(rung["name"]):
            return ("SET_FILTERS", f"rung={rung['name']} -> save Prospeo filters with: "
                    f"config <run> filters.{rung['name']} '<json>' then run status")
        return ("PULL", f"rung={rung['name']} source=prospeo rows={pull} -> run "
                f"prospeo --rung {rung['name']} --rows {pull}")
    return ("ASK_USER", f"unknown source {rung['source']}")


def print_status(d, run, rows, decision=True):
    c = counts(rows)
    tb = target_with_buffer(run)
    q = c.get("qualified", 0)
    print(f"Run: {run['name']}   target {run['target']} (+{run['buffer']:.0%} buffer = {tb})")
    print(f"Qualified {q}/{tb} | rejected {c.get('rejected', 0)} | dead/parked {c.get('dead', 0)}"
          f" | duplicate-redirect {c.get('duplicate', 0)} | queue {c.get('pending', 0) + c.get('scraped', 0)}"
          f" | in batches {c.get('batched', 0)}")
    print(f"Pulled {run['state']['ingested_total']}/{run['limits']['max_pulled']} | round "
          f"{run['state']['round']}/{run['limits']['max_rounds']}")
    idx = run["state"]["rung_index"]
    for i, r in enumerate(run["rungs"]):
        st = rstate(run, r["name"])
        hr = f"{st['qualified'] / st['processed']:.0%}" if st["processed"] else "-"
        mark = ">>" if i == idx else "  "
        extra = f"  [left: {st['left_reason']}]" if st.get("left_reason") else ""
        print(f" {mark} {i + 1}. {r['name']:<22} pulled {st['ingested']:>5} new {st['new']:>5}"
              f" processed {st['processed']:>5} qualified {st['qualified']:>4} hit {hr:>4}{extra}")
    if decision:
        act, detail = decide(d, run, rows)
        print(f"DECISION: {act} {detail}")


# ----------------------------------------------------------------- commands
def cmd_init(a):
    d = os.path.abspath(a.run)
    os.makedirs(d, exist_ok=True)
    for sub in ("incoming", "batches", "results", "pages"):
        os.makedirs(os.path.join(d, sub), exist_ok=True)
    if os.path.exists(os.path.join(d, "run.json")) and not a.force:
        sys.exit(f"{d} already has a run. Use --force to overwrite, or pick a new folder.")
    run = {
        "name": os.path.basename(d), "created": now(), "target": a.target,
        "buffer": a.buffer, "icp": a.icp or "",
        "limits": {"max_pulled": a.max_pulled, "max_rounds": a.max_rounds},
        "thresholds": dict(DEFAULT_THRESHOLDS), "rungs": [dict(r) for r in DEFAULT_RUNGS],
        "filters": {},
        "state": {"rung_index": 0, "round": 0, "ingested_total": 0, "seed_coverage": None,
                  "used_seeds": {}, "rungs": {}, "rounds": []},
    }
    if a.filter_source == "prospeo":
        for r in run["rungs"]:
            if r["source"] == "getleads":
                r["source"], r["mode"] = "prospeo", "filters"
                r["about"] = r["about"].replace("GetLeads", "Prospeo")
    rows, idx = [], Index([])
    n_seed = n_ex = 0
    for path in a.seeds or []:
        for r in read_table(path):
            row = to_row(r, "seed", "", 0, "seed")
            if row["key"] and not idx.find(row):
                rows.append(row); idx.add(row); n_seed += 1
    for v in a.seed or []:
        row = to_row({"value": v, "domain": v if "." in v and " " not in v else "",
                      "company name": v if " " in v or "." not in v else ""}, "seed", "", 0, "seed")
        if row["key"] and not idx.find(row):
            rows.append(row); idx.add(row); n_seed += 1
    for path in a.exclude or []:
        for r in read_table(path):
            row = to_row(r, "exclude:" + os.path.basename(path), "", 0, "excluded")
            if row["key"] and not idx.find(row):
                rows.append(row); idx.add(row); n_ex += 1
    for r in run["rungs"]:
        rstate(run, r["name"])
    save_run(d, run)
    save_seen(d, rows)
    if not os.path.exists(os.path.join(d, "icp-prompt.txt")):
        with open(os.path.join(d, "icp-prompt.txt"), "w", encoding="utf-8") as f:
            f.write("# ICP prompt (draft in step 3 of SKILL.md)\n" + (a.icp or "") + "\n")
    log(d, f"init target={a.target} seeds={n_seed} excluded={n_ex}")
    print(json.dumps({"run_dir": d, "seeds": n_seed, "excluded": n_ex,
                      "target_with_buffer": target_with_buffer(run)}, indent=2))


def cmd_config(a):
    d = os.path.abspath(a.run)
    run = load_run(d)
    try:
        val = json.loads(a.value)
    except json.JSONDecodeError:
        val = a.value
    parts = a.key.split(".")
    if parts[0] == "seed_coverage":
        parts = ["state", "seed_coverage"]
    obj = run
    for p in parts[:-1]:
        obj = obj.setdefault(p, {})
    obj[parts[-1]] = val
    save_run(d, run)
    log(d, f"config {a.key} = {json.dumps(val)[:300]}")
    print(f"set {'.'.join(parts)} = {json.dumps(val)}")


def cmd_status(a):
    d = os.path.abspath(a.run)
    run = load_run(d)
    print_status(d, run, load_seen(d))


def download(url, dest):
    r = requests.get(url, timeout=120, headers={"User-Agent": UA})
    r.raise_for_status()
    with open(dest, "wb") as f:
        f.write(r.content)
    return dest


def cmd_ingest(a):
    d = os.path.abspath(a.run)
    run = load_run(d)
    _, rung = rung_by_name(run, a.rung)
    rows = load_seen(d)
    idx = Index(rows)
    src = a.file
    if a.url:
        src = os.path.join(d, "incoming", f"{a.rung}-{dt.datetime.now():%Y%m%d-%H%M%S}.csv")
        download(a.url, src)
    if not src:
        sys.exit("Give --file or --url")
    incoming = read_table(src)
    new, dup, bad = ingest_rows(d, run, rows, idx, rung, incoming)
    st = rstate(run, a.rung)
    st["requested"] += a.requested or len(incoming)
    if rung["source"] == "getleads":
        st["exported"] = max(st["exported"], len(incoming))
        if a.requested and len(incoming) < a.requested:
            st["exhausted"] = True
    elif new == 0:
        st["exhausted"] = True
    if a.total_available is not None:
        st["total_available"] = a.total_available
        if st["exported"] >= a.total_available:
            st["exhausted"] = True
    save_seen(d, rows)
    save_run(d, run)
    print(f"Ingested {len(incoming)} rows from {os.path.basename(src)}: {new} new, {dup} already seen,"
          f" {bad} without domain/LinkedIn/name.")
    print_status(d, run, rows)


def ingest_rows(d, run, rows, idx, rung, incoming):
    """Add incoming rows (dicts with lower-case headers) to seen as pending, de-duplicated.
    Updates rung counters; the caller saves and decides exhaustion."""
    rnd = run["state"]["round"] + 1
    new = dup = bad = 0
    for r in incoming:
        row = to_row(r, rung["source"], rung["name"], rnd, "pending")
        if not row["key"]:
            bad += 1
            continue
        if idx.find(row):
            dup += 1
            continue
        rows.append(row); idx.add(row); new += 1
    st = rstate(run, rung["name"])
    st["pulls"] += 1
    st["ingested"] += len(incoming)
    st["new"] += new
    st["last_dup_rate"] = round(dup / len(incoming), 3) if incoming else None
    run["state"]["ingested_total"] += len(incoming)
    log(d, f"ingest rung={rung['name']} rows={len(incoming)} new={new} dup={dup} unusable={bad}")
    return new, dup, bad


# ----------------------------------------------------------------- prospeo
PROSPEO_URL = "https://api.prospeo.io"
PROSPEO_FATAL = {"INSUFFICIENT_CREDITS", "INVALID_API_KEY", "PLAN_REQUIRED", "INVALID_FILTERS",
                 "INVALID_REQUEST", "INTERNAL_ERROR"}
_last_call = [0.0]


def prospeo_post(path, body, key):
    """POST with >=450 ms pacing (account-wide limit), 45 s back-off on 429, retry on
    temporary errors. Returns (json, error_code)."""
    import time
    for attempt in range(4):
        wait = 0.45 - (time.time() - _last_call[0])
        if wait > 0:
            time.sleep(wait)
        _last_call[0] = time.time()
        try:
            r = requests.post(PROSPEO_URL + path, json=body, timeout=60,
                              headers={"X-KEY": key, "Content-Type": "application/json"})
        except requests.RequestException as e:
            if attempt == 3:
                return None, f"NETWORK: {e}"
            time.sleep(5)
            continue
        try:
            j = r.json()
        except ValueError:
            j = {}
        if r.status_code == 429:
            print("  Prospeo rate limit: waiting 45 s", file=sys.stderr, flush=True)
            time.sleep(45)
            continue
        if j.get("error"):
            code = j.get("error_code") or f"HTTP {r.status_code}"
            if code == "SERVICE_TEMPORARILY_UNAVAILABLE" and attempt < 3:
                time.sleep(5)
                continue
            fe = j.get("filter_error")
            return j, code + (f" ({fe})" if fe else "")
        if r.status_code >= 400:
            return j, f"HTTP {r.status_code}"
        return j, ""
    return None, "RATE_LIMIT (gave up after retries)"


def prospeo_company_row(c):
    loc = c.get("location") or {}
    return {
        "company name": c.get("name") or "",
        "domain": c.get("domain") or c.get("website") or "",
        "company linkedin url": c.get("linkedin_url") or "",
        "industry": c.get("industry") or "",
        "employees": str(c.get("employee_count") or c.get("employee_range") or ""),
        "country": loc.get("country") or "",
        "description": (c.get("description_ai") or c.get("description")
                        or c.get("description_seo") or "")[:1500],
    }


def cmd_prospeo(a):
    key = get_key("PROSPEO_API_KEY")
    if not key:
        sys.exit("PROSPEO_API_KEY is not set.")
    d = os.path.abspath(a.run)
    run = load_run(d)
    _, rung = rung_by_name(run, a.rung)
    if rung["source"] != "prospeo":
        sys.exit(f"Rung {a.rung} is not a Prospeo rung.")
    mode = rung.get("mode", "filters")
    t = run["thresholds"]
    rows = load_seen(d)
    idx = Index(rows)
    filters_all = run.get("filters", {})
    base = filters_all.get(a.rung) or (filters_all.get("prospeo_base") if mode != "filters" else None) or {}
    if mode == "filters" and not base:
        sys.exit(f"No Prospeo filters saved for {a.rung}. Use: config <run> filters.{a.rung} '<json>'")
    cursors = run["state"].setdefault("prospeo_cursor", {}).setdefault(a.rung, {})
    used = run["state"]["used_seeds"].setdefault(a.rung, [])

    def add_seeds(n):
        if mode == "lookalike_seeds":
            pool = [r for r in rows if r["status"] == "seed" and r["domain"]]
        else:
            pool = unused_qualified_seeds(run, rows, a.rung)
            pool = [r for r in pool if r["domain"]]
        added = 0
        for r in pool:
            if r["domain"] in cursors or added >= n:
                continue
            cursors[r["domain"]] = {"next": 1, "total_page": None, "done": False}
            if r["key"] not in used:
                used.append(r["key"])
            added += 1
        return added

    if mode == "filters":
        cursors.setdefault("_filters", {"next": 1, "total_page": None, "done": False})
    elif not [c for c in cursors.values() if not c["done"]]:
        add_seeds(t["lookalike_seeds_per_round"])

    max_pages = a.max_pages or max(4, math.ceil(a.rows / 25) * 3)
    fetched, new_seen, pages, credits = [], set(), 0, 0
    fatal = ""
    while len(new_seen) < a.rows and pages < max_pages and not fatal:
        active = [(k, c) for k, c in cursors.items() if not c["done"]]
        if not active:
            if mode == "filters" or not add_seeds(t["lookalike_seeds_per_round"]):
                break
            continue
        for seed, c in active:  # round-robin: page 1 of every seed before page 2 of any
            if len(new_seen) >= a.rows or pages >= max_pages:
                break
            filters = dict(base)
            if mode != "filters":
                filters["company_lookalike"] = {"domain": seed, "minimum_tier": t.get("prospeo_min_tier", "T2")}
            j, err = prospeo_post("/search-company", {"page": c["next"], "filters": filters}, key)
            pages += 1
            if err:
                if err.startswith("NO_RESULTS"):
                    c["done"] = True
                    continue
                if err.split(" ")[0] in PROSPEO_FATAL or err.startswith("HTTP 4"):
                    fatal = err
                    break
                print(f"  Prospeo error on {seed} page {c['next']}: {err}", file=sys.stderr)
                c["done"] = True
                continue
            res = j.get("results") or []
            if res and not j.get("free"):
                credits += 1
            pg = j.get("pagination") or {}
            c["total_page"] = pg.get("total_page")
            if c["next"] == 1:
                c["total_count"] = pg.get("total_count")
            c["next"] += 1
            if not res or (c["total_page"] and c["next"] > c["total_page"]):
                c["done"] = True
            for item in res:
                row = prospeo_company_row(item.get("company") or {})
                fetched.append(row)
                probe = to_row(row, "", "", 0, "")
                if probe["key"] and not idx.find(probe):
                    new_seen.add(probe["key"])

    run["state"]["prospeo_credits"] = run["state"].get("prospeo_credits", 0) + credits
    st = rstate(run, a.rung)
    st["requested"] += a.rows
    if fetched:
        path = os.path.join(d, "incoming", f"{a.rung}-{dt.datetime.now():%Y%m%d-%H%M%S}.csv")
        with open(path, "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(fetched[0].keys()))
            w.writeheader(); w.writerows(fetched)
        new, dup, bad = ingest_rows(d, run, rows, idx, rung, fetched)
    else:
        new = dup = bad = 0
    no_more = not [c for c in cursors.values() if not c["done"]]
    if no_more and (mode == "filters" or not add_seeds(1)):
        st["exhausted"] = True
    if not fetched and not fatal:
        st["exhausted"] = True
    save_seen(d, rows)
    save_run(d, run)
    print(f"Prospeo {a.rung}: {pages} page request(s), {credits} credit(s) spent, {len(fetched)} rows: "
          f"{new} new, {dup} already seen, {bad} unusable. Credits this run: {run['state']['prospeo_credits']}")
    if fatal.startswith("PLAN_REQUIRED") and mode != "filters":
        # lookalike search isn't on this Prospeo plan: skip every Prospeo lookalike rung
        run["state"]["prospeo_lookalike_blocked"] = fatal
        save_run(d, run)
        log(d, f"prospeo lookalikes unavailable: {fatal}")
        print(f"Prospeo lookalikes are not on this plan ({fatal}). Skipping Prospeo lookalike rungs.")
        print_status(d, run, rows)
        return
    if fatal:
        log(d, f"prospeo error {fatal}")
        print(f"DECISION: ASK_USER Prospeo returned {fatal}. Fix it (credits, plan, key or filters), "
              "or skip this rung with: config <run> state.rungs." + a.rung + ".exhausted true")
        return
    print_status(d, run, rows)


def cmd_prospeo_suggest(a):
    key = get_key("PROSPEO_API_KEY")
    if not key:
        sys.exit("PROSPEO_API_KEY is not set.")
    j, err = prospeo_post("/search-suggestions", {a.field: a.query}, key)
    if err:
        sys.exit(f"Prospeo error: {err}")
    for k, v in j.items():
        if k.endswith("_suggestions") and v:
            print(json.dumps({k: v}, indent=2))


def unused_qualified_seeds(run, rows, rung_name):
    t = run["thresholds"]
    used = set(run["state"]["used_seeds"].get(rung_name, []))
    out = []
    for r in rows:
        if r["status"] != "qualified" or r["key"] in used:
            continue
        try:
            conf = float(r.get("confidence") or 0)
        except ValueError:
            conf = 0
        if conf >= t["lookalike_seed_conf"]:
            out.append((conf, r))
    out.sort(key=lambda x: -x[0])
    return [r for _, r in out]


def cmd_seeds(a):
    d = os.path.abspath(a.run)
    run = load_run(d)
    rows = load_seen(d)
    n = a.n or run["thresholds"]["lookalike_seeds_per_round"]
    used = run["state"]["used_seeds"].setdefault(a.rung, [])
    if a.rung == "seed_lookalikes" or a.from_seeds:
        pool = [r for r in rows if r["status"] == "seed"]
        fresh = [r for r in pool if r["key"] not in used]
        pick_ = fresh[:n] if fresh else pool[:n]  # seeds may be reused with new angles
    else:
        cands = unused_qualified_seeds(run, rows, a.rung)
        # vary by source rung and industry so lookalikes don't all point the same way
        pick_, seen_mix = [], {}
        for r in cands:
            mix = (r.get("rung"), (r.get("industry") or "").lower())
            if seen_mix.get(mix, 0) >= max(2, n // 4):
                continue
            seen_mix[mix] = seen_mix.get(mix, 0) + 1
            pick_.append(r)
            if len(pick_) >= n:
                break
        if len(pick_) < n:
            pick_ += [r for r in cands if r not in pick_][: n - len(pick_)]
    for r in pick_:
        if r["key"] not in used:
            used.append(r["key"])
    save_run(d, run)
    out = [{"name": r["name"], "domain": r["domain"], "linkedin_url": r["linkedin_url"],
            "industry": r["industry"], "why_it_fits": r.get("reason", "")} for r in pick_]
    print(json.dumps(out, indent=2))


def cmd_exa(a):
    """Exa /search with category=company, one query per seed (qualified companies first).
    findSimilar is NOT used: on company homepages it returns review/data sites about the
    company, or (with category=company) unrelated organisations. Tested 2026-11-16."""
    key = get_key("EXA_API_KEY")
    if not key:
        sys.exit("EXA_API_KEY is not set.")
    d = os.path.abspath(a.run)
    run = load_run(d)
    _, rung = rung_by_name(run, a.rung or "exa_similar")
    rows = load_seen(d)
    idx = Index(rows)
    used = run["state"]["used_seeds"].setdefault(rung["name"], [])
    queries = []
    for q in a.query or []:  # Claude-written queries, used first
        if q not in used:
            queries.append((q, q, "query"))
    pool = unused_qualified_seeds(run, rows, rung["name"]) + [
        r for r in rows if r["status"] == "seed" and r["key"] not in used]
    icp = (run.get("icp") or "").strip()
    for r in pool:
        if not r["domain"]:
            continue
        label = r["name"] or r["domain"]
        desc = (r.get("description") or r.get("reason") or icp)[:300]
        queries.append((r["key"], f"Companies similar to {label} ({r['domain']}). {desc}".strip(), r["domain"]))
    exclude = [x["domain"] for x in rows if x["domain"]][-1200:]
    found, out_rows, cost, calls = set(), [], 0.0, 0
    for used_key, q, src in queries:
        if len(out_rows) >= a.rows:
            break
        body = {"query": q, "numResults": a.per_query, "category": "company"}
        if exclude:
            body["excludeDomains"] = exclude
        try:
            resp = requests.post("https://api.exa.ai/search", timeout=60, json=body,
                                 headers={"x-api-key": key, "Content-Type": "application/json"})
            j = resp.json()
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code}: {str(j)[:200]}")
        except Exception as e:  # keep going on one bad query
            print(f"  exa error for {src}: {e}", file=sys.stderr)
            continue
        calls += 1
        cost += float((j.get("costDollars") or {}).get("total") or 0)
        used.append(used_key)
        for res in j.get("results", []):
            host = norm_domain(res.get("url"))
            dom = root_domain(host) if host else ""
            if not dom or dom in found or dom == "exa.ai":
                continue
            found.add(dom)
            if idx.find({"domain": dom}):
                continue
            out_rows.append({"company name": (res.get("title") or dom)[:120], "domain": dom,
                             "description": f"Exa company search from {src}"})
    run["state"]["exa_cost_usd"] = round(run["state"].get("exa_cost_usd", 0) + cost, 4)
    st = rstate(run, rung["name"])
    st["requested"] += a.rows
    if out_rows:
        path = os.path.join(d, "incoming", f"{rung['name']}-{dt.datetime.now():%Y%m%d-%H%M%S}.csv")
        with open(path, "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["company name", "domain", "description"])
            w.writeheader(); w.writerows(out_rows)
        new, dup, bad = ingest_rows(d, run, rows, idx, rung, out_rows)
    else:
        new = dup = bad = 0
    if new == 0:
        st["exhausted"] = True
    save_seen(d, rows)
    save_run(d, run)
    print(f"Exa {rung['name']}: {calls} search(es), ${cost:.3f} (run total ${run['state']['exa_cost_usd']:.3f}),"
          f" {new} new companies.")
    print_status(d, run, rows)


# ----------------------------------------------------------------- scraping
TAG_RE = re.compile(r"<[^>]+>")
DROP_RE = re.compile(r"<(script|style|noscript|svg|template|iframe)[^>]*>.*?</\1>", re.S | re.I)


def html_to_text(raw):
    title = re.search(r"<title[^>]*>(.*?)</title>", raw, re.S | re.I)
    meta = re.search(r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']*)', raw, re.I) or \
        re.search(r'<meta[^>]+content=["\']([^"\']*)["\'][^>]+name=["\']description', raw, re.I)
    body = DROP_RE.sub(" ", raw)
    body = re.sub(r"<(br|p|div|li|h[1-6]|tr|section|article)[^>]*>", "\n", body, flags=re.I)
    body = html.unescape(TAG_RE.sub(" ", body))
    body = re.sub(r"[ \t\r\f\v]+", " ", body)
    body = re.sub(r"\n\s*\n+", "\n", body).strip()
    head = []
    if title:
        head.append("TITLE: " + html.unescape(title.group(1)).strip())
    if meta:
        head.append("META: " + html.unescape(meta.group(1)).strip())
    return "\n".join(head + [body])


def fetch(url):
    return requests.get(url, timeout=12, allow_redirects=True,
                        headers={"User-Agent": UA, "Accept-Language": "en;q=0.9,*;q=0.5"})


def scrape_one(row, max_chars):
    dom = row["domain"]
    res = {"key": row["key"], "site_status": "", "final_url": "", "text": ""}
    if not dom:
        res["site_status"] = "no_domain"
        return res
    resp = None
    for url in (f"https://{dom}", f"https://www.{dom}", f"http://{dom}"):
        try:
            resp = fetch(url)
            break
        except requests.RequestException:
            continue
    if resp is None:
        res["site_status"] = "dead"
        return res
    res["final_url"] = resp.url
    final = norm_domain(resp.url)
    if resp.status_code in BLOCK_CODES:
        res["site_status"] = "blocked"
        return res
    if resp.status_code >= 400:
        res["site_status"] = "dead"
        return res
    ctype = resp.headers.get("content-type", "")
    raw = resp.text if "html" in ctype or not ctype else ""
    text = html_to_text(raw) if raw else ""
    low = text.lower()[:4000]
    if any(p in low for p in PARKED_PATTERNS) and len(text) < 3000:
        res["site_status"] = "parked"
        res["text"] = text[:500]
        return res
    if final and root_domain(final) != root_domain(dom):
        res["site_status"] = "redirect"
    else:
        res["site_status"] = "live"
    if len(text) < 800:  # thin homepage (JS app): try /about
        base = resp.url.rstrip("/")
        for path in ("/about", "/about-us", "/company"):
            try:
                r2 = fetch(base + path)
                if r2.status_code < 400:
                    t2 = html_to_text(r2.text)
                    if len(t2) > len(text):
                        text = text + "\n[ABOUT PAGE]\n" + t2
                        break
            except requests.RequestException:
                continue
    res["text"] = text[:max_chars]
    return res


def cmd_process(a):
    d = os.path.abspath(a.run)
    run = load_run(d)
    t = run["thresholds"]
    rows = load_seen(d)
    if open_batches(d):
        sys.exit("There are open batches. Score and merge them first (run status).")
    queue = [r for r in rows if r["status"] in ("pending", "scraped")]
    # oldest first so leftovers from a previous rung are used before new pulls
    queue.sort(key=lambda r: int(r.get("round_added") or 0))
    take = queue[: a.rows]
    if not take:
        print("Queue is empty.")
        print_status(d, run, rows)
        return
    run["state"]["round"] += 1
    rnd = run["state"]["round"]
    pages_path = os.path.join(d, "pages", f"round-{rnd}.jsonl")
    to_scrape = [r for r in take if r["status"] == "pending"]
    results = {}
    if to_scrape and not a.no_scrape:
        print(f"Scraping {len(to_scrape)} websites live ({a.workers} at a time)...", flush=True)
        with cf.ThreadPoolExecutor(max_workers=a.workers) as ex:
            futs = {ex.submit(scrape_one, r, t["evidence_chars"]): r for r in to_scrape}
            for i, fu in enumerate(cf.as_completed(futs), 1):
                try:
                    res = fu.result()
                except Exception as e:  # never let one site stop the round
                    r = futs[fu]
                    res = {"key": r["key"], "site_status": "error", "final_url": "", "text": str(e)[:200]}
                results[res["key"]] = res
                if i % 50 == 0:
                    print(f"  {i}/{len(to_scrape)}", flush=True)
        with open(pages_path, "a", encoding="utf-8") as f:
            for res in results.values():
                f.write(json.dumps(res) + "\n")

    take_ids = {id(r) for r in take}
    idx_other = Index([r for r in rows if id(r) not in take_ids])
    batch_rows, stats = [], {"live": 0, "blocked": 0, "dead": 0, "parked": 0, "redirect": 0,
                             "duplicate": 0, "no_domain": 0, "error": 0}
    for r in take:
        res = results.get(r["key"], {"site_status": "skipped" if a.no_scrape else r.get("site_status", ""),
                                     "final_url": r.get("final_url", ""), "text": ""})
        r["site_status"] = res["site_status"]
        r["final_url"] = res.get("final_url", "")
        r["round_processed"] = str(rnd)
        stats[res["site_status"]] = stats.get(res["site_status"], 0) + 1
        if res["site_status"] in ("dead", "parked"):
            r["status"] = "dead"
            r["reason"] = f"website {res['site_status']}"
            continue
        if res["site_status"] == "redirect":
            other = idx_other.find({"domain": norm_domain(res["final_url"])})
            if other:
                r["status"] = "duplicate"
                r["reason"] = f"redirects to {norm_domain(res['final_url'])} (already {other['status']})"
                stats["duplicate"] += 1
                continue
        idx_other.add(r)
        r["status"] = "batched"
        batch_rows.append({
            "key": r["key"], "name": r["name"], "domain": r["domain"],
            "final_url": r["final_url"], "site_status": r["site_status"],
            "industry": r["industry"], "headcount": r["headcount"], "country": r["country"],
            "database_description": (r["description"] or "")[:800],
            "website_text": res.get("text", ""),
        })
    run["state"]["rounds"].append({"round": rnd, "taken": len(take), "batched": len(batch_rows),
                                   "site": stats, "at": now()})
    # per-rung processed counts are finalised in merge (dead rows count as processed misses)
    files = []
    bs = a.batch_size or t["batch_size"]
    for i in range(0, len(batch_rows), bs):
        name = f"r{rnd:02d}-b{i // bs + 1:02d}.jsonl"
        with open(os.path.join(d, "batches", name), "w", encoding="utf-8") as f:
            for br in batch_rows[i: i + bs]:
                f.write(json.dumps(br, ensure_ascii=False) + "\n")
        files.append(name)
    save_seen(d, rows)
    save_run(d, run)
    log(d, f"process round={rnd} taken={len(take)} batched={len(batch_rows)} site={stats}")
    print(f"Round {rnd}: took {len(take)} | " + ", ".join(f"{k} {v}" for k, v in stats.items() if v))
    print(f"Wrote {len(files)} batch file(s) to {os.path.join(d, 'batches')}")
    if not files:
        # nothing to score (all dead) -> close the round now
        finalize_round(d, run, rows, rnd)
        save_seen(d, rows); save_run(d, run)
        print_status(d, run, rows)
        return
    print(f"DECISION: SCORE launch icp-qualifier sub-agents on {len(files)} batch file(s): "
          + " ".join(files) + " -> then run merge")


def finalize_round(d, run, rows, rnd):
    """Attribute processed/qualified counts of a round to the rungs the rows came from."""
    per = {}
    for r in rows:
        if r.get("round_processed") != str(rnd) or not r.get("rung"):
            continue
        if r["status"] in ("batched",):
            continue
        p = per.setdefault(r["rung"], [0, 0])
        if r["status"] == "duplicate":
            continue  # redirect-duplicates are neither hits nor misses
        p[0] += 1
        if r["status"] == "qualified":
            p[1] += 1
    for rung, (proc, qual) in per.items():
        st = rstate(run, rung)
        st["processed"] += proc
        st["qualified"] += qual
        st["last_round_processed"] = proc
        st["last_round_qualified"] = qual
    for rr in run["state"]["rounds"]:
        if rr["round"] == rnd:
            rr["per_rung"] = per


# ----------------------------------------------------------------- merge
def cmd_merge(a):
    d = os.path.abspath(a.run)
    run = load_run(d)
    rows = load_seen(d)
    by_key = {r["key"]: r for r in rows}
    ob = open_batches(d)
    if not ob:
        print("No open batches.")
        print_status(d, run, rows)
        return
    missing = [b for b in ob if not os.path.exists(os.path.join(d, "results", b))]
    if missing and not a.allow_missing:
        print(f"Results missing for: {' '.join(missing)}")
        print(f"DECISION: SCORE launch icp-qualifier sub-agents on {len(missing)} batch file(s): "
              + " ".join(missing) + " -> then run merge")
        return
    rounds = set()
    q = rj = bad = requeued = 0
    for b in ob:
        rounds.add(int(b[1:3]))
        bpath = os.path.join(d, "batches", b)
        with open(bpath, encoding="utf-8") as f:
            keys = [json.loads(l)["key"] for l in f if l.strip()]
        got = {}
        rpath = os.path.join(d, "results", b)
        if os.path.exists(rpath):
            with open(rpath, encoding="utf-8") as f:
                for line in f:
                    line = line.strip().rstrip(",")
                    if not line or line in ("[", "]"):
                        continue
                    try:
                        o = json.loads(line)
                    except json.JSONDecodeError:
                        bad += 1
                        continue
                    if isinstance(o, dict) and o.get("key") in by_key:
                        got[o["key"]] = o
        for k in keys:
            r = by_key.get(k)
            if r is None:
                continue
            o = got.get(k)
            if o is None:
                r["status"] = "scraped"  # back to the queue, rescored next round
                r["round_processed"] = ""
                requeued += 1
                continue
            qual = o.get("qualified")
            if isinstance(qual, str):
                qual = qual.strip().lower() in ("true", "yes", "1")
            try:
                conf = max(0.0, min(1.0, float(o.get("confidence", 0))))
            except (TypeError, ValueError):
                conf = 0.0
            r["status"] = "qualified" if qual else "rejected"
            r["confidence"] = f"{conf:.2f}"
            r["reason"] = str(o.get("reason", ""))[:300]
            q += bool(qual)
            rj += not qual
        open(bpath + ".merged", "w").close()
    for rnd in sorted(rounds):
        finalize_round(d, run, rows, rnd)
    save_seen(d, rows)
    save_run(d, run)
    log(d, f"merge batches={len(ob)} qualified={q} rejected={rj} requeued={requeued} bad_lines={bad}")
    print(f"Merged {len(ob)} batch(es): {q} qualified, {rj} rejected"
          + (f", {requeued} with no verdict put back in the queue" if requeued else "")
          + (f", {bad} unreadable result lines" if bad else ""))
    print_status(d, run, rows)


def cmd_drop(a):
    d = os.path.abspath(a.run)
    run = load_run(d)
    rows = load_seen(d)
    idx = Index(rows)
    n = 0
    for r in read_table(a.file):
        probe = to_row(r, "", "", 0, "")
        hit = idx.find(probe)
        if hit and hit["status"] == "qualified":
            hit["status"] = "rejected"
            hit["reason"] = a.reason
            n += 1
    save_seen(d, rows)
    log(d, f"drop {n} qualified rows: {a.reason}")
    print(f"Marked {n} qualified companies as rejected ({a.reason}).")
    print_status(d, run, rows)


# ----------------------------------------------------------------- report
def cmd_report(a):
    d = os.path.abspath(a.run)
    run = load_run(d)
    rows = load_seen(d)
    qual = [r for r in rows if r["status"] == "qualified"]
    qual.sort(key=lambda r: -float(r.get("confidence") or 0))
    out_fields = ["name", "domain", "final_url", "linkedin_url", "industry", "headcount",
                  "country", "confidence", "reason", "rung", "site_status"]
    p_q = os.path.join(d, "qualified.csv")
    with open(p_q, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=out_fields, extrasaction="ignore")
        w.writeheader(); w.writerows(qual)
    rej = [r for r in rows if r["status"] in ("rejected", "dead", "duplicate")]
    p_r = os.path.join(d, "rejected.csv")
    with open(p_r, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=out_fields + ["status"], extrasaction="ignore")
        w.writeheader(); w.writerows(rej)
    c = counts(rows)
    tb = target_with_buffer(run)
    lines = [f"# {run['name']}: target list summary", "",
             f"- Target: **{run['target']}** (with buffer {tb}); qualified: **{len(qual)}**",
             f"- Companies pulled: {run['state']['ingested_total']} | rounds: {run['state']['round']}",
             f"- Rejected by ICP: {c.get('rejected', 0)} | dead/parked sites: {c.get('dead', 0)} | "
             f"redirect duplicates: {c.get('duplicate', 0)} | left in queue: "
             f"{c.get('pending', 0) + c.get('scraped', 0)}",
             f"- Confidence: >=0.8: {sum(float(r['confidence'] or 0) >= .8 for r in qual)}, "
             f"0.5-0.8: {sum(.5 <= float(r['confidence'] or 0) < .8 for r in qual)}, "
             f"<0.5: {sum(float(r['confidence'] or 0) < .5 for r in qual)}", "",
             "| Rung | Pulled | New | Processed | Qualified | Hit rate | Left because |",
             "|---|---|---|---|---|---|---|"]
    for r in run["rungs"]:
        st = rstate(run, r["name"])
        hr = f"{st['qualified'] / st['processed']:.0%}" if st["processed"] else "-"
        lines.append(f"| {r['name']} | {st['ingested']} | {st['new']} | {st['processed']} | "
                     f"{st['qualified']} | {hr} | {st.get('left_reason', '')} |")
    p_s = os.path.join(d, "summary.md")
    with open(p_s, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print("\n".join(lines))
    print(json.dumps({"qualified_csv": p_q, "rejected_csv": p_r, "summary": p_s}, indent=2))


# ----------------------------------------------------------------- cli
def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = p.add_subparsers(dest="cmd", required=True)

    s = sp.add_parser("init"); s.add_argument("run")
    s.add_argument("--target", type=int, required=True)
    s.add_argument("--buffer", type=float, default=0.15)
    s.add_argument("--icp", default="")
    s.add_argument("--seeds", nargs="*", help="CSV/TXT files of seed companies")
    s.add_argument("--seed", nargs="*", help="seed domains or names inline")
    s.add_argument("--exclude", nargs="*", help="CSV/TXT files: customers, earlier lists, DNC")
    s.add_argument("--max-pulled", type=int, default=4000)
    s.add_argument("--max-rounds", type=int, default=12)
    s.add_argument("--filter-source", choices=["getleads", "prospeo"], default="getleads",
                   help="who serves filter_tight/filter_broad (prospeo: 1 credit per 25, real paging)")
    s.add_argument("--force", action="store_true")
    s.set_defaults(fn=cmd_init)

    s = sp.add_parser("config"); s.add_argument("run"); s.add_argument("key"); s.add_argument("value")
    s.set_defaults(fn=cmd_config)

    s = sp.add_parser("status"); s.add_argument("run"); s.set_defaults(fn=cmd_status)

    s = sp.add_parser("ingest"); s.add_argument("run"); s.add_argument("--rung", required=True)
    s.add_argument("--file"); s.add_argument("--url")
    s.add_argument("--requested", type=int, help="rows asked for (GetLeads max_rows)")
    s.add_argument("--total-available", type=int, help="count_companies result for these filters")
    s.set_defaults(fn=cmd_ingest)

    s = sp.add_parser("seeds"); s.add_argument("run"); s.add_argument("--rung", required=True)
    s.add_argument("--n", type=int); s.add_argument("--from-seeds", action="store_true")
    s.set_defaults(fn=cmd_seeds)

    s = sp.add_parser("exa"); s.add_argument("run"); s.add_argument("--rows", type=int, required=True)
    s.add_argument("--rung"); s.add_argument("--per-query", type=int, default=25)
    s.add_argument("--query", nargs="*", help="your own Exa queries (used before seed-based ones)")
    s.set_defaults(fn=cmd_exa)

    s = sp.add_parser("prospeo"); s.add_argument("run"); s.add_argument("--rung", required=True)
    s.add_argument("--rows", type=int, required=True, help="new companies wanted")
    s.add_argument("--max-pages", type=int, help="cap on page requests (1 credit each)")
    s.set_defaults(fn=cmd_prospeo)

    s = sp.add_parser("prospeo-suggest", help="free: exact Prospeo values for location/industry/...")
    s.add_argument("field", help="location_search | industry_search | technology_search | ...")
    s.add_argument("query"); s.set_defaults(fn=cmd_prospeo_suggest)

    s = sp.add_parser("process"); s.add_argument("run"); s.add_argument("--rows", type=int, required=True)
    s.add_argument("--workers", type=int, default=16); s.add_argument("--batch-size", type=int)
    s.add_argument("--no-scrape", action="store_true", help="skip live check (testing only)")
    s.set_defaults(fn=cmd_process)

    s = sp.add_parser("merge"); s.add_argument("run")
    s.add_argument("--allow-missing", action="store_true",
                   help="merge even if some batches have no results (their rows go back to the queue)")
    s.set_defaults(fn=cmd_merge)

    s = sp.add_parser("drop"); s.add_argument("run"); s.add_argument("--file", required=True)
    s.add_argument("--reason", default="removed in QA"); s.set_defaults(fn=cmd_drop)

    s = sp.add_parser("report"); s.add_argument("run"); s.set_defaults(fn=cmd_report)

    a = p.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
