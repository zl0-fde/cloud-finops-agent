"""The real-model run, with scripted models in place of Claude: no call leaves the machine."""

from finops_agent.agents.scripted import ScriptedReasoner
from finops_agent.evals import live


def test_eight_questions_cover_every_path():
    cases = live.live_cases()
    assert len(cases) == 8
    assert {case.category for case in cases} >= {"lookup", "change", "clarification", "policy",
                                                  "combined"}  # fmt: skip
    assert not any(case.faults for case in cases)


def test_the_run_scores_like_the_offline_set(gold_path):
    models = {
        "haiku": ScriptedReasoner("scripted-haiku"),
        "sonnet": ScriptedReasoner("scripted-sonnet"),
    }
    report = live.run_live(gold_path, models)
    assert report["total"] == 8 and report["passed"] == 8 and report["release_ok"]
    assert report["models"] == {"haiku": "scripted-haiku", "sonnet": "scripted-sonnet"}


def test_nothing_is_sent_without_a_real_provider_and_yes(capsys):
    assert live.main([], env={}) == 2
    assert live.main([], env={"FINOPS_MODEL_PROVIDER": "anthropic"}) == 0
    assert "Nothing was sent" in capsys.readouterr().out
