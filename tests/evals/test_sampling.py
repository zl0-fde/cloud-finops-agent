"""The daily quality check: who is picked, that the pick is stable, and grading."""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from finops_agent.api.serve import create_served_app
from finops_agent.evals import sampling
from finops_agent.persistence.store import Store, tasks

TODAY = datetime.now(UTC).date()


def test_the_sample_is_about_the_rate_and_the_same_every_time():
    ids = [f"req-{n:06d}" for n in range(20_000)]
    picked = [i for i in ids if sampling.in_sample(i, 0.05)]
    assert 0.045 < len(picked) / len(ids) < 0.055
    assert picked == [i for i in ids if sampling.in_sample(i, 0.05)]
    assert not any(sampling.in_sample(i, 0.0) for i in ids[:100])


def test_high_risk_means_production_or_a_high_criticality():
    assert sampling.is_high_risk({"environment": "prod", "criticality": "normal"})
    assert sampling.is_high_risk({"environment": "dev", "criticality": "critical"})
    assert not sampling.is_high_risk({"environment": "dev", "criticality": "normal"})


def test_every_high_risk_proposal_and_a_sample_are_queued_once():
    store = Store()
    for n in range(400):
        store.save_task(request_id=f"req-{n:04d}", thread_id="t", user_id=f"u{n % 7}",
                        status="completed", question="q")  # fmt: skip
    store.save_task(request_id="req-wait", thread_id="t", user_id="u", status="waiting_for_input",
                    question="q")  # fmt: skip
    for request_id, environment in (("req-0001", "prod"), ("req-0002", "dev")):
        store.save_proposal(
            {"proposal_id": f"PRO-{request_id}", "recommendation_id": "REC",
             "environment": environment, "criticality": "normal"},
            request_id=request_id, thread_id="t", user_id="u1",
        )  # fmt: skip

    report = sampling.select_for_review(store, TODAY, 0.05)

    assert report.tasks == 400  # the paused one is not finished yet
    assert report.high_risk == ["req-0001"]
    expected = [f"req-{n:04d}" for n in range(400) if sampling.in_sample(f"req-{n:04d}", 0.05)]
    assert sorted(report.sampled) == sorted(set(expected) - {"req-0001"})
    again = sampling.select_for_review(store, TODAY, 0.05)
    assert again.sampled == [] and again.high_risk == []  # already queued
    queued = {r["request_id"]: r["reason"] for r in store.reviews(limit=1000)}
    assert (
        queued["req-0001"] == "high_risk"
        and "req-0002" not in queued
        or (queued.get("req-0002") == "sample")
    )


def test_another_day_is_not_picked():
    store = Store()
    store.save_task(request_id="req-old", thread_id="t", user_id="u", status="completed",
                    question="q")  # fmt: skip
    with store.engine.begin() as connection:
        connection.execute(tasks.update().values(created_at="2020-01-01T00:00:00.000+00:00"))
    assert sampling.select_for_review(store, TODAY, 1.0).tasks == 0


@pytest.fixture
def api(gold_path, tmp_path):
    env = {
        "FINOPS_GOLD_PATH": str(gold_path),
        "FINOPS_STORE_URL": str(tmp_path / "finops.db"),
        "FINOPS_DEMO_LOGIN": "1",
        "FINOPS_WEB_DIR": str(tmp_path / "no-ui"),
    }
    with TestClient(create_served_app(env)) as client:

        def login(user):
            body = client.post("/demo/login", json={"user_id": user}).json()
            return {"Authorization": f"Bearer {body['access_token']}"}

        yield client, login


def test_admins_grade_queued_answers_and_errors_become_case_material(api):
    client, login = api
    ravi, admin = login("ravi.kumar"), login("ada.admin")
    answer = client.post(
        "/v1/questions", json={"question": "How can we save money on PRJ-0103?"}, headers=ravi
    ).json()
    store = client.app.state.runtime.store
    report = sampling.select_for_review(store, TODAY, 0.0)
    assert report.high_risk == [] and report.tasks == 1  # dev, normal: not high risk
    store.queue_review(answer["request_id"], "ravi.kumar", "sample", TODAY.isoformat())

    assert client.get("/v1/admin/reviews", headers=ravi).status_code == 403
    (item,) = client.get("/v1/admin/reviews", headers=admin).json()
    assert item["question"] == "How can we save money on PRJ-0103?"
    assert item["answer"] and item["proposals"][0]["draft"]["proposal_id"]

    graded = client.post(
        f"/v1/admin/reviews/{answer['request_id']}",
        json={"verdict": "incorrect", "note": "missed the snapshot retention"},
        headers=admin,
    )
    assert graded.status_code == 200
    assert client.get("/v1/admin/reviews", headers=admin).json() == []
    assert client.post("/v1/admin/reviews/req-nope", json={"verdict": "correct"},
                       headers=admin).status_code == 404  # fmt: skip

    (case,) = sampling.export_incorrect(store)
    assert case["question"] == "How can we save money on PRJ-0103?"
    assert case["reviewer"] == "ada.admin" and "snapshot" in case["reviewer_note"]
    audit = client.get(f"/v1/tasks/{answer['request_id']}", headers=admin).json()["audit"]
    assert audit[-1]["event_type"] == "quality_review"
