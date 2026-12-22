"""Offline tests for the target-list-builder state machine (no API keys, no network)."""
import json


def decision(out):
    return [l for l in out.splitlines() if l.startswith("DECISION:")][-1]


def statuses(tlb, run_dir):
    return {r["domain"]: r["status"] for r in tlb.load_seen(str(run_dir))}


def test_init_loads_seeds_and_asks_for_filters(run_tlb, tlb, tmp_path):
    from conftest import EXAMPLES
    run = tmp_path / "run"
    run_tlb("init", run, "--target", 50, "--seeds", EXAMPLES / "seeds.csv")
    cfg = json.loads((run / "run.json").read_text(encoding="utf-8"))
    assert tlb.target_with_buffer(cfg) == 58  # 50 + 15% buffer, rounded up
    assert set(statuses(tlb, run).values()) == {"seed"}
    assert len(statuses(tlb, run)) == 7
    assert decision(run_tlb("status", run)).startswith("DECISION: SET_FILTERS rung=filter_tight")


def test_ingest_drops_seeds_and_duplicate_domains(run_tlb, tlb, tmp_path):
    run = tmp_path / "run"
    run_tlb("init", run, "--target", 50, "--seed", "grafana.com")
    pull = tmp_path / "pull.csv"
    pull.write_text("company name,domain\nGrafana Labs,grafana.com\nGitLab,gitlab.com\n"
                    "GitLab Inc,https://www.gitlab.com/\nHashiCorp,hashicorp.com\n", encoding="utf-8")
    run_tlb("ingest", run, "--rung", "filter_tight", "--file", pull)
    s = statuses(tlb, run)
    assert s["grafana.com"] == "seed"
    assert s["gitlab.com"] == "pending" and s["hashicorp.com"] == "pending"
    assert len(s) == 3  # the www/https copy of gitlab.com was collapsed


def test_high_duplicate_rate_moves_to_next_rung(run_tlb, tlb, tmp_path):
    run = tmp_path / "run"
    run_tlb("init", run, "--target", 50, "--seed", "a.com", "b.com", "c.com")
    pull = tmp_path / "pull.csv"
    pull.write_text("domain\na.com\nb.com\nc.com\nd.com\n", encoding="utf-8")  # 75% already seen
    out = run_tlb("ingest", run, "--rung", "filter_tight", "--file", pull)
    cfg = json.loads((run / "run.json").read_text(encoding="utf-8"))
    assert "duplicates" in cfg["state"]["rungs"]["filter_tight"]["left_reason"]
    # without Prospeo/Exa keys those rungs are skipped; next is web lookalike scouting
    assert decision(out).startswith("DECISION: PULL rung=seed_lookalikes source=web")


def make_run(tlb, tmp_path, target=10, qualified=0):
    d = tmp_path / "run"
    (d / "batches").mkdir(parents=True)
    run = {"name": "t", "target": target, "buffer": 0.0, "limits": {"max_pulled": 4000, "max_rounds": 12},
           "thresholds": dict(tlb.DEFAULT_THRESHOLDS), "rungs": [dict(r) for r in tlb.DEFAULT_RUNGS],
           "filters": {}, "state": {"rung_index": 0, "round": 1, "ingested_total": 0, "seed_coverage": None,
                                    "used_seeds": {}, "rungs": {}, "rounds": []}}
    rows = [{"status": "qualified"} for _ in range(qualified)]
    return str(d), run, rows


def test_stops_when_target_plus_buffer_reached(tlb, tmp_path):
    d, run, rows = make_run(tlb, tmp_path, target=10, qualified=10)
    act, _ = tlb.decide(d, run, rows, persist=False)
    assert act == "STOP"


def test_low_hit_rate_leaves_rung(tlb, tmp_path):
    d, run, rows = make_run(tlb, tmp_path, target=100, qualified=3)
    run["filters"]["filter_tight"] = {"industries": ["x"]}
    st = tlb.rstate(run, "filter_tight")
    st.update(processed=100, qualified=3, last_round_processed=100, last_round_qualified=3)
    tlb.decide(d, run, rows, persist=False)
    assert "hit rate" in st["left_reason"]


def test_round_size_scales_with_hit_rate(tlb, tmp_path):
    d, run, rows = make_run(tlb, tmp_path)
    st = tlb.rstate(run, "filter_tight")
    assert tlb.round_size(run, "filter_tight", 40) == run["thresholds"]["probe_size"]  # nothing scored yet
    st.update(processed=100, qualified=50)  # 50% hit rate
    assert tlb.round_size(run, "filter_tight", 40) == 104  # ceil(40 / 0.5 * 1.3)


def test_merge_requeues_companies_without_a_verdict(run_tlb, tlb, tmp_path):
    run = tmp_path / "run"
    run_tlb("init", run, "--target", 50, "--seed", "seed.com")
    rows = tlb.load_seen(str(run))
    for dom in ("one.com", "two.com"):
        rows.append({**rows[0], "key": dom, "domain": dom, "name": dom, "status": "batched",
                     "source": "test", "rung": "filter_tight"})
    tlb.save_seen(str(run), rows)
    (run / "batches" / "r01-b01.jsonl").write_text(
        "\n".join(json.dumps({"key": k}) for k in ("one.com", "two.com")), encoding="utf-8")
    (run / "results" / "r01-b01.jsonl").write_text(
        json.dumps({"key": "one.com", "qualified": True, "confidence": 0.9, "reason": "fits"}), encoding="utf-8")
    out = run_tlb("merge", run)
    s = statuses(tlb, run)
    assert s["one.com"] == "qualified"
    assert s["two.com"] == "scraped"  # back in the queue, not lost and not marked rejected
    assert "put back in the queue" in out
