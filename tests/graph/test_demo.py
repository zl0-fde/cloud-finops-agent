from finops_agent.runtime.demo import run


def test_demo_replays_the_worked_examples(gold_path):
    lines: list[str] = []
    run(gold_path, lines.append)
    text = "\n".join(lines)
    assert "SGD 117,000.00" in text and "SGD 84,000.00" in text
    assert "asks back: 2 projects match" in text
    assert "They are one-off items, not a change in usage." in text
    assert "first draft rejected for: one_off_not_mentioned, change_attributed_to_usage" in text
    assert "Billing month 2026-03 is not closed yet" in text
    assert "Up to SGD 100,000: Head of FinOps" in text and "[POL-FIN-003 v2.0]" in text
    assert "Up to SGD 50,000: Head of FinOps" in text and "[POL-FIN-003 v1.0]" in text
    assert "REC-0104-RS (rightsize on db-triage-primary, prod, critical): blocked" in text
    assert "REC-0103-SP (commitment on i-gen-batch, dev, normal): not applicable" in text
