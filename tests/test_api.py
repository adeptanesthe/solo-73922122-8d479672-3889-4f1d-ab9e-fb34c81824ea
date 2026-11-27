from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app, get_store


@pytest.fixture()
def client():
    app.dependency_overrides[get_store] = get_store
    get_store().clear()
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
    get_store().clear()


def scenario_payload(**overrides):
    payload = {
        "opening_cash_cents": 300_000,
        "opening_shares": 0,
        "legs": [
            {
                "leg_id": "S1",
                "kind": "short_assignment",
                "option_type": "call",
                "strike_cents": 4800,
                "contracts": 2,
                "batch": 1,
            },
            {
                "leg_id": "L1",
                "kind": "long",
                "option_type": "call",
                "strike_cents": 4500,
                "contracts": 4,
                "batch": 1,
            },
        ],
    }
    payload.update(overrides)
    return payload


def test_docs_and_openapi_are_served(client):
    assert client.get("/docs").status_code == 200
    schema = client.get("/openapi.json").json()
    assert "/scenarios/{scenario_id}/reports" in schema["paths"]


def test_create_and_read_scenario(client):
    created = client.post("/scenarios", json=scenario_payload())
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["evaluation"]["feasible"] is True
    assert body["evaluation"]["minimum_top_up_cents"] == 0

    fetched = client.get(f"/scenarios/{body['scenario_id']}")
    assert fetched.status_code == 200
    assert fetched.json()["evaluation"] == body["evaluation"]


def test_partial_accept_reject_recalculates(client):
    created = client.post("/scenarios", json=scenario_payload()).json()
    scenario_id = created["scenario_id"]

    updated = client.post(
        f"/scenarios/{scenario_id}/reports",
        json={
            "reports": [
                {"leg_id": "L1", "accepted_lots": 1, "rejected_lots": 1},
            ]
        },
    )
    assert updated.status_code == 200, updated.text
    body = updated.json()
    leg = next(item for item in body["legs"] if item["leg_id"] == "L1")
    assert leg["accepted_lots"] == 1
    assert leg["rejected_lots"] == 1
    assert leg["exercisable_lots"] == 2
    # One additional lot is still needed to cover the two assigned shorts.
    assert body["evaluation"]["leg_plans"] == [
        {"leg_id": "S1", "settled_lots": 2, "additional_exercise_lots": 0},
        {"leg_id": "L1", "settled_lots": 2, "additional_exercise_lots": 1},
    ]

    history = client.get(f"/scenarios/{scenario_id}/reports").json()
    assert len(history["reports"]) == 1
    assert history["reports"][0]["accepted_lots"] == 1
    assert history["reports"][0]["rejected_lots"] == 1


def test_counter_regressions_are_rejected_and_state_is_unchanged(client):
    created = client.post("/scenarios", json=scenario_payload()).json()
    scenario_id = created["scenario_id"]
    client.post(
        f"/scenarios/{scenario_id}/reports",
        json={"reports": [{"leg_id": "L1", "accepted_lots": 2}]},
    )

    decreased = client.post(
        f"/scenarios/{scenario_id}/reports",
        json={"reports": [{"leg_id": "L1", "accepted_lots": 1}]},
    )
    assert decreased.status_code == 409

    too_many = client.post(
        f"/scenarios/{scenario_id}/reports",
        json={"reports": [{"leg_id": "L1", "accepted_lots": 3, "rejected_lots": 2}]},
    )
    assert too_many.status_code == 409

    state = client.get(f"/scenarios/{scenario_id}").json()
    leg = next(item for item in state["legs"] if item["leg_id"] == "L1")
    assert leg["accepted_lots"] == 2
    assert len(client.get(f"/scenarios/{scenario_id}/reports").json()["reports"]) == 1


def test_short_report_and_unknown_leg_are_rejected(client):
    created = client.post("/scenarios", json=scenario_payload()).json()
    scenario_id = created["scenario_id"]

    on_short = client.post(
        f"/scenarios/{scenario_id}/reports",
        json={"reports": [{"leg_id": "S1", "rejected_lots": 1}]},
    )
    assert on_short.status_code == 403

    unknown = client.post(
        f"/scenarios/{scenario_id}/reports",
        json={"reports": [{"leg_id": "missing", "rejected_lots": 1}]},
    )
    assert unknown.status_code == 404


def test_infeasible_scenario_still_exposes_report_history(client):
    payload = {
        "opening_cash_cents": 0,
        "opening_shares": 0,
        "legs": [
            {
                "leg_id": "S1",
                "kind": "short_assignment",
                "option_type": "call",
                "strike_cents": 5000,
                "contracts": 2,
                "batch": 1,
            },
            {
                "leg_id": "L1",
                "kind": "long",
                "option_type": "call",
                "strike_cents": 5000,
                "contracts": 2,
                "batch": 1,
            },
        ],
    }
    created = client.post("/scenarios", json=payload)
    assert created.status_code == 201
    body = created.json()
    assert body["evaluation"]["feasible"] is True

    reported = client.post(
        f"/scenarios/{body['scenario_id']}/reports",
        json={"reports": [{"leg_id": "L1", "rejected_lots": 2}]},
    )
    assert reported.status_code == 200
    evaluation = reported.json()["evaluation"]
    assert evaluation["feasible"] is False
    assert evaluation["minimum_top_up_cents"] is None

    history = client.get(f"/scenarios/{body['scenario_id']}/reports").json()
    assert history["reports"][0]["feasible"] is False


def test_demo_endpoint_creates_a_working_scenario(client):
    created = client.post("/demo/scenarios")
    assert created.status_code == 201
    body = created.json()
    assert body["evaluation"]["feasible"] is True

    scenario_id = body["scenario_id"]
    updated = client.post(
        f"/scenarios/{scenario_id}/reports",
        json={
            "reports": [
                {"leg_id": "L1", "accepted_lots": 1, "rejected_lots": 1},
                {"leg_id": "L2", "rejected_lots": 1},
            ]
        },
    )
    assert updated.status_code == 200
    assert updated.json()["evaluation"]["feasible"] is True


def test_infeasible_result_explains_which_batch_is_short(client):
    payload = {
        "opening_cash_cents": 0,
        "opening_shares": 0,
        "legs": [
            {
                "leg_id": "S1",
                "kind": "short_assignment",
                "option_type": "call",
                "strike_cents": 5000,
                "contracts": 2,
                "batch": 1,
            },
            {
                "leg_id": "L1",
                "kind": "long",
                "option_type": "call",
                "strike_cents": 5000,
                "contracts": 2,
                "batch": 1,
            },
        ],
    }
    created = client.post("/scenarios", json=payload).json()
    reported = client.post(
        f"/scenarios/{created['scenario_id']}/reports",
        json={"reports": [{"leg_id": "L1", "rejected_lots": 1}]},
    ).json()
    evaluation = reported["evaluation"]
    assert evaluation["feasible"] is False
    assert evaluation["reason"] == "share_shortfall"
    assert evaluation["minimum_top_up_cents"] is None
    assert evaluation["best_case_ending_shares"] == [-100, -100]


def test_input_validation(client):
    too_many_long = scenario_payload(
        legs=[
            {
                "leg_id": f"L{i}",
                "kind": "long",
                "option_type": "call",
                "strike_cents": 100,
                "contracts": 11,
                "batch": 1,
            }
            for i in range(2)
        ]
    )
    assert client.post("/scenarios", json=too_many_long).status_code == 422

    bad_batch = scenario_payload()
    bad_batch["legs"][0]["batch"] = 3
    assert client.post("/scenarios", json=bad_batch).status_code == 422

    bad_report = client.post(
        "/scenarios/does-not-exist/reports",
        json={"reports": [{"leg_id": "L1", "accepted_lots": 1}]},
    )
    assert bad_report.status_code == 404


def allocation_scenario(client) -> str:
    created = client.post("/scenarios", json=scenario_payload()).json()
    return created["scenario_id"]


def create_allocation(client, scenario_id, leg_id="S1", **payload):
    body = {
        "seed": 20261127,
        "customers": [
            {"customer_id": "C001", "short_lots": 1},
            {"customer_id": "C002", "short_lots": 1},
        ],
    }
    body.update(payload)
    return client.post(
        f"/scenarios/{scenario_id}/legs/{leg_id}/allocation", json=body
    )


def test_allocation_endpoints_are_documented(client):
    schema = client.get("/openapi.json").json()
    paths = schema["paths"]
    assert "/scenarios/{scenario_id}/legs/{leg_id}/allocation" in paths
    assert (
        "/scenarios/{scenario_id}/legs/{leg_id}/allocation/assigned-lots"
        in paths
    )
    assert "/scenarios/{scenario_id}/legs/{leg_id}/tickets" in paths


def test_allocation_roster_and_draw_order_are_reproducible(client):
    scenario_id = allocation_scenario(client)
    created = create_allocation(client, scenario_id)
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["leg_id"] == "S1"
    assert body["version"] == 1
    assert body["assigned_lots"] == 0
    assert body["max_assigned_lots"] == 2
    assert [item["customer_id"] for item in body["customers"]] == [
        "C001",
        "C002",
    ]
    assert [item["pending_lots"] for item in body["customers"]] == [0, 0]

    fetched = client.get(
        f"/scenarios/{scenario_id}/legs/S1/allocation"
    ).json()
    assert fetched["draw_order_digest"] == body["draw_order_digest"]


def test_allocation_rejects_non_short_leg_and_duplicate_setup(client):
    scenario_id = allocation_scenario(client)
    assert create_allocation(client, scenario_id, "L1").status_code == 409
    assert create_allocation(client, scenario_id, "S1").status_code == 201
    assert create_allocation(client, scenario_id, "S1").status_code == 409
    assert create_allocation(client, scenario_id, "missing").status_code == 404
    assert create_allocation(client, "missing-scenario").status_code == 404


def test_assigned_lots_correction_bounds_are_atomic(client):
    scenario_id = allocation_scenario(client)
    create_allocation(client, scenario_id)

    ok = client.put(
        f"/scenarios/{scenario_id}/legs/S1/allocation/assigned-lots",
        json={"assigned_lots": 1},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["version"] == 2
    assert sum(item["pending_lots"] for item in ok.json()["customers"]) == 1

    too_high = client.put(
        f"/scenarios/{scenario_id}/legs/S1/allocation/assigned-lots",
        json={"assigned_lots": 3},
    )
    assert too_high.status_code == 409
    state = client.get(
        f"/scenarios/{scenario_id}/legs/S1/allocation"
    ).json()
    assert state["assigned_lots"] == 1
    assert state["version"] == 2


def test_ticket_flow_and_stale_version_after_correction(client):
    scenario_id = allocation_scenario(client)
    create_allocation(
        client,
        scenario_id,
        customers=[
            {"customer_id": "C001", "short_lots": 1},
            {"customer_id": "C002", "short_lots": 1},
        ],
    )
    client.put(
        f"/scenarios/{scenario_id}/legs/S1/allocation/assigned-lots",
        json={"assigned_lots": 2},
    )
    roster = client.get(
        f"/scenarios/{scenario_id}/legs/S1/allocation"
    ).json()
    version = roster["version"]
    target = next(
        item for item in roster["customers"] if item["pending_lots"] == 1
    )["customer_id"]

    issued = client.post(
        f"/scenarios/{scenario_id}/legs/S1/tickets",
        json={
            "customer_id": target,
            "lots": 1,
            "expected_version": version,
        },
    )
    assert issued.status_code == 201, issued.text
    body = issued.json()
    assert body["ticket"]["customer_id"] == target
    assert body["ticket"]["strike_cents"] == 4800
    assert body["ticket"]["option_type"] == "call"
    assert body["ticket"]["cash_delta_cents"] == 480_000
    assert body["ticket"]["shares_delta"] == -100
    assert body["allocation"]["version"] == version + 1
    assert body["allocation"]["ticketed_lots"] == 1

    # A correction lowers the counter report to the ticketed floor; the old
    # version is now stale.
    corrected = client.put(
        f"/scenarios/{scenario_id}/legs/S1/allocation/assigned-lots",
        json={"assigned_lots": 1},
    )
    assert corrected.status_code == 200, corrected.text
    stale = client.post(
        f"/scenarios/{scenario_id}/legs/S1/tickets",
        json={
            "customer_id": target,
            "lots": 1,
            "expected_version": version,
        },
    )
    assert stale.status_code == 409
    assert "重新查询" in stale.json()["detail"]

    too_few = client.put(
        f"/scenarios/{scenario_id}/legs/S1/allocation/assigned-lots",
        json={"assigned_lots": 0},
    )
    assert too_few.status_code == 409


def test_ticket_after_new_ticket_is_rejected_as_stale(client):
    scenario_id = allocation_scenario(client)
    create_allocation(client, scenario_id)
    version = client.put(
        f"/scenarios/{scenario_id}/legs/S1/allocation/assigned-lots",
        json={"assigned_lots": 2},
    ).json()["version"]
    roster = client.get(
        f"/scenarios/{scenario_id}/legs/S1/allocation"
    ).json()
    target = next(
        item for item in roster["customers"] if item["pending_lots"] == 1
    )["customer_id"]

    first = client.post(
        f"/scenarios/{scenario_id}/legs/S1/tickets",
        json={"customer_id": target, "lots": 1, "expected_version": version},
    )
    assert first.status_code == 201
    second = client.post(
        f"/scenarios/{scenario_id}/legs/S1/tickets",
        json={"customer_id": target, "lots": 1, "expected_version": version},
    )
    assert second.status_code == 409


def test_ticket_limits_and_validation(client):
    scenario_id = allocation_scenario(client)
    create_allocation(client, scenario_id)
    version = client.put(
        f"/scenarios/{scenario_id}/legs/S1/allocation/assigned-lots",
        json={"assigned_lots": 1},
    ).json()["version"]
    roster = client.get(
        f"/scenarios/{scenario_id}/legs/S1/allocation"
    ).json()
    lucky = next(
        item for item in roster["customers"] if item["pending_lots"] == 1
    )["customer_id"]
    unlucky = next(
        item for item in roster["customers"] if item["pending_lots"] == 0
    )["customer_id"]

    over = client.post(
        f"/scenarios/{scenario_id}/legs/S1/tickets",
        json={"customer_id": lucky, "lots": 2, "expected_version": version},
    )
    assert over.status_code == 409

    nothing_pending = client.post(
        f"/scenarios/{scenario_id}/legs/S1/tickets",
        json={"customer_id": unlucky, "lots": 1, "expected_version": version},
    )
    assert nothing_pending.status_code == 409

    unknown = client.post(
        f"/scenarios/{scenario_id}/legs/S1/tickets",
        json={"customer_id": "nope", "lots": 1, "expected_version": version},
    )
    assert unknown.status_code == 404

    zero = client.post(
        f"/scenarios/{scenario_id}/legs/S1/tickets",
        json={"customer_id": lucky, "lots": 0, "expected_version": version},
    )
    assert zero.status_code == 422


def test_allocation_input_validation(client):
    scenario_id = allocation_scenario(client)
    assert create_allocation(client, scenario_id, seed=-1).status_code == 422
    assert (
        create_allocation(
            client,
            scenario_id,
            customers=[{"customer_id": "C001", "short_lots": 1001}],
        ).status_code
        == 422
    )
    assert (
        create_allocation(
            client,
            scenario_id,
            customers=[
                {"customer_id": "C001", "short_lots": 600},
                {"customer_id": "C002", "short_lots": 401},
            ],
        ).status_code
        == 422
    )
    assert (
        create_allocation(
            client,
            scenario_id,
            customers=[
                {"customer_id": "C001", "short_lots": 1},
                {"customer_id": "C001", "short_lots": 1},
            ],
        ).status_code
        == 422
    )


def test_demo_allocation_builds_a_ready_to_issue_roster(client):
    created = client.post("/demo/allocations")
    assert created.status_code == 201, created.text
    body = created.json()
    allocation = body["allocation"]
    assert allocation["leg_id"] == "S1"
    assert allocation["assigned_lots"] == 2
    assert allocation["max_assigned_lots"] == 2
    assert allocation["total_short_lots"] == 6
    assert sum(item["pending_lots"] for item in allocation["customers"]) == 2
    assert len(allocation["draw_order"]) == 6

    pending = next(
        item for item in allocation["customers"] if item["pending_lots"] > 0
    )
    issued = client.post(
        f"/scenarios/{body['scenario_id']}/legs/S1/tickets",
        json={
            "customer_id": pending["customer_id"],
            "lots": 1,
            "expected_version": allocation["version"],
        },
    )
    assert issued.status_code == 201, issued.text

    lowered = client.put(
        f"/scenarios/{body['scenario_id']}/legs/S1/allocation/assigned-lots",
        json={"assigned_lots": 1},
    )
    assert lowered.status_code == 200, lowered.text
    assert lowered.json()["pending_lots"] == 0


def test_assigned_lots_version_guard_and_noop_correction(client):
    scenario_id = allocation_scenario(client)
    create_allocation(client, scenario_id)
    first = client.put(
        f"/scenarios/{scenario_id}/legs/S1/allocation/assigned-lots",
        json={"assigned_lots": 1},
    ).json()

    stale = client.put(
        f"/scenarios/{scenario_id}/legs/S1/allocation/assigned-lots",
        json={"assigned_lots": 2, "expected_version": first["version"] - 1},
    )
    assert stale.status_code == 409
    assert "重新查询" in stale.json()["detail"]

    # Re-submitting the same cumulative count is not a change: no new version.
    same = client.put(
        f"/scenarios/{scenario_id}/legs/S1/allocation/assigned-lots",
        json={"assigned_lots": 1, "expected_version": first["version"]},
    )
    assert same.status_code == 200
    assert same.json()["version"] == first["version"]

    # A version-guarded correction with the current version goes through.
    changed = client.put(
        f"/scenarios/{scenario_id}/legs/S1/allocation/assigned-lots",
        json={"assigned_lots": 2, "expected_version": first["version"]},
    )
    assert changed.status_code == 200
    assert changed.json()["version"] == first["version"] + 1


def test_concurrent_issue_does_not_over_issue(client):
    from concurrent.futures import ThreadPoolExecutor

    from app.allocation import (
        AllocationCustomer,
        StaleAllocationVersionError,
        summarize,
    )

    store = get_store()
    scenario_id = allocation_scenario(client)
    store.create_allocation(
        scenario_id,
        "S1",
        7,
        [
            AllocationCustomer("C001", 1),
            AllocationCustomer("C002", 1),
        ],
    )
    allocation = store.update_assigned_lots(scenario_id, "S1", 1, None)
    lucky = next(
        item.customer_id
        for item in summarize(allocation).customers
        if item.pending_lots > 0
    )
    # Both threads read the same roster version; only one may win.
    version = allocation.version

    def attempt(_):
        try:
            store.issue_ticket(scenario_id, "S1", lucky, 1, version)
            return "issued"
        except StaleAllocationVersionError:
            return "stale"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(attempt, range(2)))
    assert sorted(outcomes) == ["issued", "stale"]
    final = store.get_allocation(scenario_id, "S1")
    assert final.ticketed_lots == 1
    assert final.ticketed_lots <= final.assigned_lots
    assert [ticket.customer_id for ticket in final.tickets] == [lucky]
