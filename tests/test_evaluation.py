import json
import random

from seed_chain.evaluation import harness
from seed_chain.mock import MockProvider

SECRET = "sk-test-SECRET-do-not-leak-123"


def _run(tmp_path, monkeypatch, *extra):
    for p in ("SEED_", "SEED_TEAM_", "SEED_BASELINE_", "SEED_JUDGE_"):
        monkeypatch.setenv(p + "API_KEY", SECRET)
    monkeypatch.setenv(
        "SEED_BASELINE_BASE_URL", f"https://user:{SECRET}@example.com/v1?key={SECRET}"
    )
    monkeypatch.chdir(tmp_path)  # isolate from any project .env
    out = tmp_path / "results"
    argv = ["--provider", "mock", "--limit", "2", "--out", str(out), *extra]
    assert harness.main(argv) == 0
    files = list(out.glob("*.json"))
    assert len(files) == 1
    return files[0].read_text(encoding="utf-8")


def test_output_structure_and_no_secrets(tmp_path, monkeypatch, capsys):
    text = _run(tmp_path, monkeypatch, "--ablations", "no_revision")
    assert SECRET not in text
    assert "api_key" not in text
    rep = json.loads(text)
    assert set(rep) == {
        "metadata",
        "rows",
        "summary",
        "disclosure",
        "accounting",
        "pairwise_all_items",
        "pairwise_common_items",
        "pairwise_completed_only",
        "unknown_usage",
        "attempt_ledger",
        "identity",
    }
    md = rep["metadata"]
    assert md["mock"] is True and "not evidence" in md["note"]
    assert set(md["arms"]) == {"baseline", "team", "equal_budget", "team-no_revision"}
    assert md["arms"]["baseline"]["base_url"] == "https://example.com/v1"
    assert len(rep["rows"]) == 2
    for row in rep["rows"]:
        for arm in row["arms"].values():
            assert arm["error"] is None
            assert arm["model_calls"] >= 1 and arm["total_tokens"] > 0
            assert arm["estimated_cost_usd"] is None  # no prices configured
            assert 0 <= arm["unsupported"]["unsupported_rate"] <= 1
        assert "claim_support_coverage" in row["arms"]["team"]["team"]
        pairs = [c["pair"] for c in row["comparisons"]]  # A-B, A-C, B-C, then the ablation
        assert pairs == [["baseline", "team"], ["baseline", "equal_budget"],
                         ["team", "equal_budget"], ["baseline", "team-no_revision"]]  # fmt: skip
    t = rep["disclosure"]["team"]
    assert t["call_ratio_vs_baseline"] > 1
    assert rep["summary"]["team"]["pairwise"]["baseline"]["stable_ties"] == 2  # mock judge
    assert "MOCK RUN" in capsys.readouterr().out


def test_position_randomisation_maps_winner_to_arm(tmp_path, monkeypatch):
    # Judge prefers whichever answer contains a team-only sentence, whatever its position.
    def judge(v):
        a, b = "36" in v["answer_1"], "36" in v["answer_2"]
        return {"winner": "1" if a and not b else "2" if b and not a else "tie", "reason": "x"}

    monkeypatch.setattr(
        harness, "make_provider", lambda cfg, r=2: MockProvider({"pairwise_judge": judge})
    )
    rep = json.loads(_run(tmp_path, monkeypatch, "--ablations", "no_revision", "--seed", "1"))
    every = [c for row in rep["rows"] for c in row["comparisons"]]
    assert {c["first_positions"]["1"] == c["pair"][0] for c in every} == {True, False}  # random
    comps = [c for c in every if "team" in c["pair"]]
    for c in comps:
        assert {j["positions"]["1"] for j in c["judgments"]} == set(c["pair"])  # both orders
        for j in c["judgments"]:
            assert j["winner_arm"] == "team" and j["positions"][j["winner_position"]] == "team"
        assert c["outcome"] in ("stable_x", "stable_y") and c["winner_arm"] == "team"
    assert rep["summary"]["team"]["pairwise"]["baseline"]["stable_wins"] == 2
    assert rep["summary"]["team"]["pairwise"]["equal_budget"]["stable_wins"] == 2


def test_map_winner_and_order_pair():
    assert harness.map_winner("1", {"1": "team", "2": "baseline"}) == "team"
    assert harness.map_winner("2", {"1": "team", "2": "baseline"}) == "baseline"
    assert harness.map_winner("tie", {"1": "team", "2": "baseline"}) == "tie"
    rng = random.Random(0)
    orders = [harness.order_pair(rng, "baseline", "team")["1"] for _ in range(200)]
    assert 60 < orders.count("team") < 140
    r1, r2 = random.Random(7), random.Random(7)
    assert [harness.order_pair(r1, "b", "t") for _ in range(10)] == [
        harness.order_pair(r2, "b", "t") for _ in range(10)
    ]


def test_heuristics():
    assert harness.key_point_coverage("Total is 1100 dollars", ["1,100|1100", "x"]) == 0.5
    assert harness.handles_uncertainty("This depends on your jurisdiction.")
    assert not harness.handles_uncertainty("Take 200 mg.")
    assert harness.split_sentences("A b. C d?\nE") == ["A b.", "C d?", "E"]
