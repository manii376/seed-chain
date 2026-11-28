"""MP9: three arms (A baseline, B team, C equal-budget), budget matching, fallback handling, the
shared answer format, double-order blind judging and resume safety. Mock providers only: no
live API, no experiment, no result here is evidence of quality."""

import asyncio
import json
import os
import random
import shutil

import pytest
from conftest import make_settings
from test_reliability import CostlyMock

from seed_chain import answer_format
from seed_chain.config import first_pass_calls, load_settings
from seed_chain.evaluation import equal_budget, harness
from seed_chain.mock import MockProvider
from seed_chain.prompts import load_prompt
from seed_chain.provider import BudgetExceeded, Completion, IncompleteOutput, ProviderError, Runner

TEAM_ONLY = "36"  # appears in the mock team's specialist claims, never in a single-model answer


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in [k for k in os.environ if k.startswith("SEED_")]:
        monkeypatch.delenv(k)
    saved = dict(os.environ)
    yield tmp_path
    for k in set(os.environ) - set(saved):
        del os.environ[k]


def run_eval(out, *extra, limit="1"):
    assert harness.main(["--provider", "mock", "--limit", limit, "--out", str(out), *extra]) == 0
    (f,) = out.glob("*.json")
    return f, json.loads(f.read_text(encoding="utf-8"))


def per_arm_providers(monkeypatch, **handlers):
    """One recording MockProvider per arm, in build order: baseline, team, equal_budget, judge."""
    made = {}
    order = iter(["baseline", "team", "equal_budget", "judge"])

    def make(cfg, r=2):
        name = next(order)
        made[name] = MockProvider(handlers.get(name))
        return made[name]

    monkeypatch.setattr(harness, "make_provider", make)
    return made


# ---------------------------------------------------------------- three-arm execution


def test_three_distinct_arms_share_prompt_model_settings_and_closed_book(env, monkeypatch):
    made = per_arm_providers(monkeypatch)
    _, rep = run_eval(env / "r")
    md = rep["metadata"]
    assert list(md["arms"]) == ["baseline", "team", "equal_budget"] and md["search"] == "none"
    base, team, c = (md["arms"][n] for n in ("baseline", "team", "equal_budget"))
    keys = ("model", "provider_order", "quantizations", "reasoning", "seed", "max_tokens")
    assert all(base[k] == team[k] == c[k] for k in keys)  # one application model configuration
    drafts = {n: [r.user for r in made[n].requests if r.name == "generalist_answer"]
              for n in ("baseline", "team", "equal_budget")}  # fmt: skip
    first = drafts["baseline"][0]
    assert drafts["team"][0] == first and all(u == first for u in drafts["equal_budget"])
    assert {r.name for r in made["baseline"].requests} == {"generalist_answer"}  # no team stages
    assert {r.name for r in made["equal_budget"].requests} <= {"generalist_answer",
                                                               "self_consistency_selector"}  # fmt: skip
    row = rep["rows"][0]["arms"]
    assert row["equal_budget"]["budget"]["target_tokens"] == row["team"]["total_tokens"]


def test_arm_c_never_sees_the_teams_output(env, monkeypatch):
    made = per_arm_providers(monkeypatch)
    _, rep = run_eval(env / "r")
    assert TEAM_ONLY in rep["rows"][0]["arms"]["team"]["answer"]
    for req in made["equal_budget"].requests:
        assert TEAM_ONLY not in req.user and "claim" not in req.user.lower()
    sel = [r for r in made["equal_budget"].requests if r.name == "self_consistency_selector"]
    cands = [r for r in made["equal_budget"].requests if r.name == "generalist_answer"]
    if sel:  # it chose among its own candidates only
        shown = sel[0].variables["candidates_json"]
        assert len(shown) == len(cands) and {c["answer"] for c in shown} <= {
            MockProvider().handlers["generalist_answer"]({})
        }


# ---------------------------------------------------------------- budget controller


class Sized:
    """Candidates cost `cand` tokens (100 prompt + rest completion); the selector's prompt is
    100 + every candidate's completion + 550 template tokens, so the controller's estimate is
    exact. `grow` makes each later candidate larger than the estimate."""

    def __init__(self, cand=150, grow=0, fail_at=(), unknown_at=()):
        self.cand, self.grow, self.n = cand, grow, 0
        self.fail_at, self.unknown_at = set(fail_at), set(unknown_at)
        self.requests = []

    async def complete(self, req):
        self.requests.append(req)
        if req.name == "self_consistency_selector":
            n = len(req.variables["candidates_json"])
            return Completion('{"selected": 1, "reason": "r"}', 100 + 50 * n + 550, 50)
        i = self.n
        self.n += 1
        comp = self.cand - 100 + self.grow * i
        if i in self.fail_at:
            raise IncompleteOutput("generalist_answer: no usable answer: truncated", attempts=1,
                                   completion=Completion("", 100, comp, finish_reason="length"))  # fmt: skip
        return Completion(f"Answer:\nCandidate {i}.\n\nAssumptions and caveats:\n- None stated.",
                          100, comp, usage_reported=i not in self.unknown_at)  # fmt: skip


def run_c(provider, target, prior=150, seed=1234):
    from seed_chain.config import ModelConfig

    r = Runner(provider, ModelConfig(provider="mock"), max_calls=120)
    out = asyncio.run(equal_budget.run_equal_budget(r, "q", target, prior, seed))
    return out, r


def test_budget_is_matched_within_tolerance_and_counts_every_call():
    p = Sized()
    out, r = run_c(p, 5_000)
    b = out["budget"]
    totals = [c["total_tokens"] for c in r.usage.call_log]
    assert b["actual_tokens"] == sum(totals)  # candidates and the selection call
    assert r.usage.call_log[-1]["agent"] == "self_consistency_selector"
    assert b["stop_reason"] == "budget" and b["actual_tokens"] <= 5_000 * 1.05
    assert b["budget_matched"] is True and abs(b["deviation_pct"]) <= 5
    assert out["candidates_ok"] == len(totals) - 1 and out["selection"]["called"]


def test_over_and_under_budget_are_marked_unmatched():
    out, _ = run_c(Sized(grow=3000), 3000)  # the 2nd candidate alone exceeds the budget
    assert out["budget"]["budget_matched"] is False
    assert out["budget"]["unmatched_reason"] == "over budget" and out["budget"]["deviation_pct"] > 5
    out, _ = run_c(Sized(), 100_000, prior=150)  # 60 candidates cannot reach this budget
    assert out["budget"]["stop_reason"] in ("max_candidates", "selector_context")
    assert (out["budget"]["budget_matched"], out["budget"]["unmatched_reason"]) == (
        False,
        "under budget",
    )


def test_unknown_usage_is_never_zero_and_unmatches_the_item():
    out, r = run_c(Sized(unknown_at={1}), 10_000)
    b = out["budget"]
    assert b["stop_reason"] == "usage_unknown" and b["actual_tokens"] is None
    assert b["budget_matched"] is False and b["unmatched_reason"].startswith("usage unknown")


def test_failed_candidates_count_toward_the_budget():
    out, r = run_c(Sized(fail_at={0}), 10_000)
    failed = [c for c in out["candidates"] if not c["ok"]]
    assert failed and failed[0]["total_tokens"] == 150
    assert out["budget"]["actual_tokens"] == sum(c["total_tokens"] for c in r.usage.call_log)


def test_candidate_seeds_are_deterministic_and_selection_uses_the_base_seed():
    p1, p2 = Sized(), Sized()
    run_c(p1, 3000)
    run_c(p2, 3000)
    seeds = [r.seed for r in p1.requests if r.name == "generalist_answer"]
    assert seeds == [1234 + 1000 + i for i in range(len(seeds))]
    assert seeds == [r.seed for r in p2.requests if r.name == "generalist_answer"]
    assert [r.seed for r in p1.requests if r.name == "self_consistency_selector"] == [None]


def test_the_selector_prompt_must_fit_the_context():
    out, _ = run_c(Sized(cand=2100), 200_000, prior=2100)  # 2,000-token candidates
    b = out["budget"]
    assert b["stop_reason"] == "selector_context" and b["budget_matched"] is False
    assert out["candidates_ok"] * 2000 <= equal_budget.MAX_SELECTOR_PROMPT_TOKENS + 2000


def test_invalid_selection_fails_the_arm():
    class BadPick(Sized):
        async def complete(self, req):
            c = await super().complete(req)
            if req.name == "self_consistency_selector":
                c.text = '{"selected": 99, "reason": "r"}'
            return c

    with pytest.raises(ProviderError, match="selector chose 99"):
        run_c(BadPick(), 3000)


def test_unknown_team_usage_means_arm_c_is_not_run_and_not_equal_budget(env, monkeypatch):
    class NoUsage(MockProvider):
        async def complete(self, req):
            c = await super().complete(req)
            c.usage_reported = req.name != "lead_planner"
            return c

    providers = iter([MockProvider(), NoUsage(), MockProvider(), MockProvider()])
    monkeypatch.setattr(harness, "make_provider", lambda cfg, r=2: next(providers))
    _, rep = run_eval(env / "r")
    c = rep["rows"][0]["arms"]["equal_budget"]
    assert "token usage is unknown" in c["error"] and c["budget"]["budget_matched"] is False
    assert c["model_calls"] == 0  # nothing was spent on an unmatchable comparator
    comps = {tuple(x["pair"]): x for x in rep["rows"][0]["comparisons"]}
    assert comps[("baseline", "equal_budget")]["outcome"] == "not_run"
    assert comps[("team", "equal_budget")]["budget_matched"] is False
    s = rep["summary"]["team"]["pairwise"]["equal_budget"]
    assert s["budget_matched_only"]["comparisons"] == 0  # never presented as equal-budget


# ---------------------------------------------------------------- fallback


def exhausted(v):
    raise BudgetExceeded("call budget of 120 exhausted")


def test_pipeline_outcome_distinguishes_completion_from_fallback(solve):
    res, _ = solve()
    assert res["outcome"]["team"] == "completed" and res["fallback"] is None
    res, _ = solve(handlers={"specialist_worker": exhausted})
    o = res["outcome"]  # Phase A: nothing was verified, so there is no answer (never the draft)
    assert (o["team"], o["kind"], o["stage"]) == ("unavailable", "budget", "specialists")
    assert o["calls_used"] >= 1 and res["fallback"] is None and res["final_answer"] is None
    assert res["final_text"] != res["baseline_answer"]


def test_stopped_team_without_answer_is_never_judged_or_scored(env, monkeypatch):
    per_arm_providers(monkeypatch, team={"specialist_worker": exhausted})
    _, rep = run_eval(env / "r", limit="2")
    for row in rep["rows"]:
        t = row["arms"]["team"]
        assert t["outcome"] == "incomplete" and t["judge_text"] is None and "fallback" not in t
        assert t["stopped"]["kind"] == "budget" and t["stopped"]["stage"] == "specialists"
        assert t["unsupported"]["status"] == "not_run"
        assert "incomplete" in t["unsupported"]["error"]
        for c in row["comparisons"]:
            if "team" in c["pair"]:
                assert c["outcome"] == "not_run" and c["winner_arm"] is None
                assert all(j["status"] == "not_run" for j in c["judgments"])
    s = rep["summary"]["team"]
    assert s["outcomes"] == {"completed": 0, "fallback": 0, "failed": 0, "incomplete": 2}
    assert s["fallback_rate"] == 0.0 and s["items_ok"] == 0 and s["fallbacks"] == []
    vs = s["pairwise"]["baseline"]
    assert (vs["stable_wins"], vs["stable_losses"], vs["stable_ties"], vs["not_run"]) == (
        0,
        0,
        0,
        2,
    )
    assert s["operational"]["runs"] == 2  # still part of the operational picture


def test_workload_limits_fit_the_call_budget(env):
    assert first_pass_calls(6, 24) == 92 <= 120 < first_pass_calls(6, 40)
    assert load_settings().max_claims == 24
    os.environ["SEED_MAX_CLAIMS"] = "40"
    with pytest.raises(ValueError, match="need 140 calls for one verification pass"):
        load_settings()


# ---------------------------------------------------------------- shared answer format


def test_every_answering_role_gets_the_same_format_instruction():
    for name in ("generalist_answer", "closed_book_writer"):
        assert answer_format.INSTRUCTION in load_prompt(name).system
    assert "{{ANSWER_FORMAT}}" not in load_prompt("generalist_answer").system


def test_formats_preserve_content_and_drop_only_internal_tags():
    fa = {"answer": [{"sentence": "Pay 110.16 USD [C1, C2].", "claims": ["C1"]},
                     {"sentence": "Tax is 8.16 USD.", "claims": ["C2"]}],
          "assumptions_section": [{"sentence": "Tax applies after the discount [C9].", "claims": ["C9"]}]}  # fmt: skip
    team = answer_format.from_final_answer(fa)
    assert team == ("Answer:\nPay 110.16 USD. Tax is 8.16 USD.\n\nAssumptions and caveats:\n"
                    "- Tax applies after the discount.")  # fmt: skip
    free, conformed = answer_format.normalise(
        "Pay 110.16 USD.\nSteps: 120*0.85=102.\n\nAssumptions: tax after discount\n- rounding to cents"
    )
    assert not conformed
    assert free == ("Answer:\nPay 110.16 USD.\nSteps: 120*0.85=102.\n\nAssumptions and caveats:\n"
                    "- tax after discount\n- rounding to cents")  # fmt: skip
    none, _ = answer_format.normalise("Answer:\nX.\n\nAssumptions and caveats:\n- None stated.")
    assert none.endswith("- None stated.") and none.count("None stated") == 1
    plain, conformed = answer_format.normalise("Just one paragraph [S1].")
    assert plain == "Answer:\nJust one paragraph.\n\nAssumptions and caveats:\n- None stated."
    assert answer_format.sentences(team) == ["Pay 110.16 USD.", "Tax is 8.16 USD.",
                                             "Tax applies after the discount."]  # fmt: skip


def test_the_judge_sees_one_layout_and_no_arm_identity(env, monkeypatch):
    made = per_arm_providers(monkeypatch)
    _, rep = run_eval(env / "r")
    texts = [r.variables[k] for r in made["judge"].requests if r.name == "pairwise_judge"
             for k in ("answer_1", "answer_2")]  # fmt: skip
    assert len(texts) == 2 * 2 * 3  # three pairs, two orders, two answers each
    for t in texts:
        assert t.startswith("Answer:\n") and "\n\nAssumptions and caveats:\n- " in t
        assert "[C" not in t and "[S" not in t
        for word in ("baseline", "team", "equal_budget", "seed chain", "candidate", "claim id"):
            assert word not in t.lower()
    for arm in rep["rows"][0]["arms"].values():  # original and judge-visible text kept apart
        assert arm["answer"] and arm["judge_text"].startswith("Answer:")


# ---------------------------------------------------------------- double-order judging


def j(status, winner=None):
    return {"status": status, "winner_arm": winner}


@pytest.mark.parametrize(("judgments", "outcome"), [
    ([j("completed", "x"), j("completed", "x")], "stable_x"),
    ([j("completed", "y"), j("completed", "y")], "stable_y"),
    ([j("completed", "tie"), j("completed", "tie")], "stable_tie"),
    ([j("completed", "x"), j("completed", "y")], "position_sensitive"),
    ([j("completed", "x"), j("completed", "tie")], "position_sensitive"),
    ([j("completed", "x"), j("failed")], "unjudged"),
    ([j("not_run"), j("not_run")], "not_run"),
])  # fmt: skip
def test_two_orders_make_one_outcome(judgments, outcome):
    assert harness.classify("x", "y", judgments) == outcome


def test_reversed_orders_map_back_and_position_bias_is_reported(env, monkeypatch):
    per_arm_providers(
        monkeypatch, judge={"pairwise_judge": lambda v: {"winner": "1", "reason": "r"}}
    )
    _, rep = run_eval(env / "r", limit="2")
    for row in rep["rows"]:
        for c in row["comparisons"]:
            first, second = c["judgments"]
            assert first["positions"] == {
                "1": second["positions"]["2"],
                "2": second["positions"]["1"],
            }
            assert first["winner_arm"] == first["positions"]["1"] != second["winner_arm"]
            assert first["response"] == {"winner": "1", "reason": "r"}  # raw verdicts kept
            assert c["outcome"] == "position_sensitive" and c["winner_arm"] is None
    s = rep["summary"]["team"]["pairwise"]["baseline"]
    assert s["comparisons"] == 2  # one per item: the two orders are not two observations
    assert s["position_sensitive"] == 2 and s["order_reversal_disagreement_rate"] == 1.0
    assert s["stable_wins"] == s["stable_losses"] == s["stable_ties"] == 0


def test_one_failed_order_leaves_the_pair_unjudged():
    calls = {"n": 0}

    def judge_fn(v):
        calls["n"] += 1
        return {"winner": "1", "reason": "r"} if calls["n"] == 1 else "not json"

    judge = harness.Arm("judge", make_settings().model, make_settings(), set())
    judge.provider = MockProvider({"pairwise_judge": judge_fn})
    rows = {n: {"arm": n, "answer": "Answer:\nX.", "judge_text": "Answer:\nX.", "error": None}
            for n in ("baseline", "team")}  # fmt: skip
    c = asyncio.run(
        harness.compare(judge, {"prompt": "q"}, rows, "baseline", "team", random.Random(0))
    )
    assert c["outcome"] == "unjudged" and c["winner_arm"] is None


# ---------------------------------------------------------------- resume, manifest, benchmark


def test_manifest_records_every_reproducibility_setting(env):
    _, rep = run_eval(env / "r")
    md = rep["metadata"]
    assert md["protocol"]["version"] == harness.PROTOCOL_VERSION
    assert md["equal_budget"]["tolerance"] == 0.05 and md["equal_budget"]["controller_version"]
    pv = md["prompt_versions"]
    assert pv["answer_format"]["version"] == answer_format.VERSION
    assert pv["prompts"]["generalist_answer"]["temperature"] == 0.3
    assert pv["prompts"]["blind_verifier"]["temperature"] == 0.0
    assert md["benchmark"]["sha256"] and md["workload"]["first_pass_calls"] == 92


@pytest.mark.parametrize("change", ["benchmark", "prompt", "tolerance", "workload", "arms"])
def test_resume_refuses_any_changed_setting(env, monkeypatch, change):
    bench = env / "bench.jsonl"
    shutil.copy(harness.DEFAULT_PROMPTS, bench)
    f, _ = run_eval(env / "r", "--prompts", str(bench))
    extra = []
    if change == "benchmark":
        bench.write_text(bench.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    elif change == "prompt":
        monkeypatch.setattr(harness, "prompt_versions", lambda: {"changed": True})
    elif change == "tolerance":
        monkeypatch.setattr(equal_budget, "TOLERANCE", 0.10)
    elif change == "workload":
        os.environ["SEED_MAX_TASKS"] = "5"
    else:
        extra = ["--no-equal-budget"]
    with pytest.raises(SystemExit, match="differs from the checkpoint"):
        harness.main(["--provider", "mock", "--limit", "1", "--out", str(env / "x"),
                      "--prompts", str(bench), "--resume", str(f), *extra])  # fmt: skip


def test_benchmark_items_are_validated_and_objective_metrics_need_no_model(env):
    bad = env / "bad.jsonl"
    bad.write_text('{"id": "a", "prompt": "p"}\n{"id": "a", "prompt": "q"}\n', encoding="utf-8")
    with pytest.raises(SystemExit, match="duplicate id"):
        harness.main(["--provider", "mock", "--out", str(env / "o"), "--prompts", str(bad)])
    item = {"key_points": ["110.16"], "caveats": ["after the discount"],
            "constraints": ["USD"], "expected_answers": [r"\b110\.16\b"]}  # fmt: skip
    m = harness.objective_metrics("Pay 110.16 USD, tax after the discount.", item)
    assert m["reference_match_heuristic"] is True
    assert m["caveat_coverage_heuristic"] == m["constraint_satisfaction_heuristic"] == 1.0
    assert set(harness.objective_metrics("x", {}).values()) == {None}  # nothing invented


def test_generation_and_judge_costs_stay_separate(env, monkeypatch):
    monkeypatch.setattr(harness, "make_provider", lambda cfg, r=2: CostlyMock())
    _, rep = run_eval(env / "r")
    rc = rep["disclosure"]["reported_cost"]
    assert rc["arms"]["complete"] and rc["judge"]["complete"]
    assert rc["combined_usd"] == pytest.approx(rc["arms"]["usd"] + rc["judge"]["usd"])
    judge_free = lambda name: None if "judge" in name else 0.001  # noqa: E731
    monkeypatch.setattr(harness, "make_provider", lambda cfg, r=2: CostlyMock(judge_free))
    _, rep = run_eval(env / "s")
    rc = rep["disclosure"]["reported_cost"]
    assert rc["arms"]["complete"] and rc["combined_usd"] is None  # never a partial total


def test_old_results_are_never_overwritten(env):
    f1, _ = run_eval(env / "r")
    before = f1.read_text(encoding="utf-8")
    assert harness.main(["--provider", "mock", "--limit", "1", "--out", str(env / "r")]) == 0
    files = sorted((env / "r").glob("*.json"))
    assert len(files) == 2 and f1.read_text(encoding="utf-8") == before
