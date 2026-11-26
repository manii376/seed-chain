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
    assert set(rep) == {"metadata", "rows", "summary", "disclosure"}
    md = rep["metadata"]
    assert md["mock"] is True and "not evidence" in md["note"]
    assert set(md["arms"]) == {"baseline", "team", "team-no_revision"}
    assert md["arms"]["baseline"]["base_url"] == "https://example.com/v1"
    assert len(rep["rows"]) == 2
    for row in rep["rows"]:
        for arm in row["arms"].values():
            assert arm["error"] is None
            assert arm["model_calls"] >= 1 and arm["total_tokens"] > 0
            assert arm["estimated_cost_usd"] is None  # no prices configured
            assert 0 <= arm["unsupported"]["unsupported_rate"] <= 1
        assert "claim_support_coverage" in row["arms"]["team"]["team"]
        assert len(row["pairwise"]) == 2
    t = rep["disclosure"]["team"]
    assert t["call_ratio_vs_baseline"] > 1
    assert rep["summary"]["team"]["pairwise_vs_baseline"]["ties"] == 2
    assert "MOCK RUN" in capsys.readouterr().out


def test_position_randomisation_maps_winner_to_arm(tmp_path, monkeypatch):
    # Judge prefers whichever answer contains a team-only sentence, whatever its position.
    def judge(v):
        a, b = "36" in v["answer_a"], "36" in v["answer_b"]
        return {"winner": "A" if a and not b else "B" if b and not a else "tie", "reason": "x"}

    monkeypatch.setattr(
        harness, "make_provider", lambda cfg, r=2: MockProvider({"pairwise_judge": judge})
    )
    rep = json.loads(_run(tmp_path, monkeypatch, "--ablations", "no_revision", "--seed", "1"))
    pws = [p for row in rep["rows"] for p in row["pairwise"]]
    assert {p["positions"]["A"] == p["team_arm"] for p in pws} == {True, False}  # both orders seen
    for p in pws:
        assert p["winner_arm"] == p["team_arm"]
        assert p["positions"][p["winner_position"]] == p["team_arm"]
    assert rep["summary"]["team"]["pairwise_vs_baseline"]["wins"] == 2


def test_map_winner_and_order_pair():
    assert harness.map_winner("A", {"A": "team", "B": "baseline"}) == "team"
    assert harness.map_winner("B", {"A": "team", "B": "baseline"}) == "baseline"
    assert harness.map_winner("tie", {"A": "team", "B": "baseline"}) == "tie"
    rng = random.Random(0)
    orders = [harness.order_pair(rng, "baseline", "team")["A"] for _ in range(200)]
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
