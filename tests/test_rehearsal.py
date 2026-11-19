"""Candidate settlement contract rehearsal tests."""

import hashlib

from conftest import DEFAULT_CSV, preview_and_confirm, upload


def _create(client, columns, days):
    return client.post(
        "/api/rehearsal",
        json={"columns": columns, "days": days},
        headers={"Accept": "application/json"},
    )


def _publish_days(client, days):
    for day in days:
        preview, confirmed = preview_and_confirm(client, day=day)
        assert confirmed.status_code == 201, confirmed.get_json()


def _candidate_ok():
    return [
        {"name": "ticket_id", "type": "text"},
        {"name": "amount", "type": "integer"},
        {"name": "travel_date", "type": "text"},
    ]


def test_requires_published_days_and_day_count(client):
    assert _create(client, _candidate_ok(), []).status_code == 400
    assert _create(client, _candidate_ok(), ["2026-11-01"]).status_code == 201
    too_many = [f"2026-11-{i:02d}" for i in range(1, 9)]
    assert _create(client, _candidate_ok(), too_many).status_code == 400


def test_day_without_publication_is_pending_and_blocks_enable(client):
    _create(client, _candidate_ok(), ["2026-11-01"])
    state = client.get("/api/rehearsal").get_json()
    assert state["days"][0]["state"] == "pending"
    assert state["days"][0]["result"] == "pending"
    assert state["can_enable"] is False


def test_payload_reports_missing_columns_and_type_errors(client):
    _publish_days(client, ["2026-11-01"])

    missing = _create(
        client,
        [{"name": "ticket_id", "type": "text"}, {"name": "no_such_col", "type": "text"}],
        ["2026-11-01"],
    ).get_json()
    assert missing["days"][0]["state"] == "pending"
    assert missing["days"][0]["result"] == "failed"
    assert missing["days"][0]["missing_columns"] == ["no_such_col"]
    assert missing["days"][0]["verified_rev"] == 1
    assert missing["can_enable"] is False

    bad_type = _create(
        client,
        [{"name": "ticket_id", "type": "integer"}, {"name": "amount", "type": "integer"}],
        ["2026-11-01"],
    ).get_json()
    day = bad_type["days"][0]
    assert day["state"] == "pending"
    assert day["result"] == "failed"
    assert day["bad_row_count"] == 3
    assert day["issues"][0]["column"] == "ticket_id"
    assert len(day["issues"]) == 3


def test_passing_rehearsal_can_be_enabled_without_touching_published_files(client):
    _publish_days(client, ["2026-11-05", "2026-11-06"])
    before = {
        (day, kind): hashlib.sha256(
            client.get(f"/download/{day}/1/{kind}").data
        ).hexdigest()
        for day in ("2026-11-05", "2026-11-06")
        for kind in ("original", "settlement", "ridership")
    }

    create = _create(client, _candidate_ok(), ["2026-11-05", "2026-11-06"])
    assert create.status_code == 201
    payload = create.get_json()
    assert payload["can_enable"] is True
    assert {day["state"] for day in payload["days"]} == {"passed"}

    enabled = client.post(
        f"/api/rehearsal/{payload['rehearsal']['id']}/enable",
        headers={"Accept": "application/json"},
    )
    assert enabled.status_code == 200, enabled.get_json()
    contracts = client.get("/api/contracts").get_json()
    assert contracts["settlement"]["version"] == 2
    assert [c["name"] for c in contracts["settlement"]["columns"]] == [
        "ticket_id", "amount", "travel_date",
    ]
    # Published revisions are byte-identical.
    after = {
        (day, kind): hashlib.sha256(
            client.get(f"/download/{day}/1/{kind}").data
        ).hexdigest()
        for day in ("2026-11-05", "2026-11-06")
        for kind in ("original", "settlement", "ridership")
    }
    assert before == after
    state = client.get("/api/rehearsal").get_json()
    assert state["active"]["version"] == 2


def test_republication_auto_reverifies_new_revision(client):
    _publish_days(client, ["2026-11-07"])
    created = _create(client, _candidate_ok(), ["2026-11-07"]).get_json()
    assert created["can_enable"] is True

    # Republish the same day under the still-live contract => r2.
    preview, confirmed = preview_and_confirm(
        client, day="2026-11-07", data=DEFAULT_CSV.replace("T1", "T1b").encode()
    )
    assert confirmed.get_json()["rev"] == 2

    state = client.get("/api/rehearsal").get_json()
    day = state["days"][0]
    # The new revision was re-verified automatically; the old verdict was not
    # simply reused.
    assert day["state"] == "passed"
    assert day["stale"] is False
    assert day["verified_rev"] == 2
    assert day["current_rev"] == 2
    assert state["can_enable"] is True


def test_republication_with_incompatible_new_version_blocks_enable(client):
    # Revision 1 keeps ticket_id numeric; the candidate contract treats it as an
    # integer.  Revision 2 switches ticket_id to text, which is still valid for
    # the live (text) settlement contract but fails the candidate.
    numeric_ids = DEFAULT_CSV.replace("T1,", "1,").replace("T2,", "2,").replace("T3,", "3,")
    preview, confirmed = preview_and_confirm(
        client, day="2026-11-10", data=numeric_ids.encode()
    )
    assert confirmed.status_code == 201

    create = _create(
        client,
        [{"name": "ticket_id", "type": "integer"}, {"name": "amount", "type": "integer"}],
        ["2026-11-10"],
    )
    assert create.get_json()["can_enable"] is True
    rehearsal_id = create.get_json()["rehearsal"]["id"]

    preview, confirmed = preview_and_confirm(
        client, day="2026-11-10", data=DEFAULT_CSV.replace("G22,88", "G22,89").encode()
    )
    assert confirmed.status_code == 201, confirmed.get_json()

    state = client.get("/api/rehearsal").get_json()
    day = state["days"][0]
    assert day["state"] == "pending"
    assert day["result"] == "failed"
    assert day["verified_rev"] == 2
    assert day["bad_row_count"] == 3
    assert state["can_enable"] is False

    blocked = client.post(
        f"/api/rehearsal/{rehearsal_id}/enable",
        headers={"Accept": "application/json"},
    )
    assert blocked.status_code == 422
    assert client.get("/api/contracts").get_json()["settlement"]["version"] == 1


def test_unverified_new_revision_is_pending_and_single_day_reverify(client):
    from railapp import db

    _publish_days(client, ["2026-11-11"])
    created = _create(client, _candidate_ok(), ["2026-11-11"]).get_json()
    preview, confirmed = preview_and_confirm(
        client, day="2026-11-11", data=DEFAULT_CSV.replace("T1", "T1c").encode()
    )
    assert confirmed.get_json()["rev"] == 2

    # Simulate a new revision that was not (yet) re-verified: the stored verdict
    # still points at r1.  Reads must treat the old pass as expired.
    app = client.application
    conn = db.connect(app.config["DB_PATH"])
    try:
        conn.execute(
            """UPDATE rehearsal_days SET state = 'passed', verified_rev = 1
               WHERE rehearsal_id = ? AND day = '2026-11-11'""",
            (created["rehearsal"]["id"],),
        )
    finally:
        conn.close()

    state = client.get("/api/rehearsal").get_json()
    day = state["days"][0]
    assert day["state"] == "pending"
    assert day["stale"] is True
    assert day["verified_rev"] == 1
    assert day["current_rev"] == 2
    assert state["can_enable"] is False

    blocked = client.post(
        f"/api/rehearsal/{created['rehearsal']['id']}/enable",
        headers={"Accept": "application/json"},
    )
    assert blocked.status_code == 422
    assert client.get("/api/contracts").get_json()["settlement"]["version"] == 1

    reverified = client.post(
        f"/api/rehearsal/{created['rehearsal']['id']}/days/2026-11-11/reverify",
        headers={"Accept": "application/json"},
    )
    assert reverified.status_code == 200
    day = reverified.get_json()["days"][0]
    assert day["state"] == "passed"
    assert day["verified_rev"] == 2
    assert reverified.get_json()["can_enable"] is True


def test_contract_change_after_start_blocks_enable_and_keeps_contract(client):
    _publish_days(client, ["2026-11-08"])
    created = _create(client, _candidate_ok(), ["2026-11-08"]).get_json()
    assert created["can_enable"] is True

    client.put(
        "/api/contracts/settlement",
        json={"columns": [{"name": "ticket_id", "type": "text"}]},
    )
    assert client.get("/api/contracts").get_json()["settlement"]["version"] == 2

    state = client.get("/api/rehearsal").get_json()
    assert state["can_enable"] is False
    assert any("变更" in reason for reason in state["blocked_reasons"])

    blocked = client.post(
        f"/api/rehearsal/{created['rehearsal']['id']}/enable",
        headers={"Accept": "application/json"},
    )
    assert blocked.status_code == 409
    assert blocked.get_json()["error"] == "contract_changed_since_start"
    contracts = client.get("/api/contracts").get_json()
    assert contracts["settlement"]["version"] == 2
    assert contracts["settlement"]["columns"] == [{"name": "ticket_id", "type": "text"}]


def test_rehearsal_does_not_affect_publishing(client):
    _publish_days(client, ["2026-11-04"])
    # An incompatible candidate is stored but must not block publishing.
    _create(
        client,
        [{"name": "does_not_exist", "type": "text"}],
        ["2026-11-04"],
    )
    preview, confirmed = preview_and_confirm(client, day="2026-11-04")
    assert confirmed.status_code == 201
    published = confirmed.get_json()
    assert published["rev"] == 2
    # Publishing still used the live settlement contract.
    assert published["downstreams"]["settlement"]["columns"] == [
        {"name": "ticket_id", "type": "text"},
        {"name": "passenger_id", "type": "text"},
        {"name": "train_no", "type": "text"},
        {"name": "amount", "type": "integer"},
        {"name": "travel_date", "type": "text"},
    ]


def test_reverify_rejects_day_not_selected(client):
    _publish_days(client, ["2026-11-01", "2026-11-02"])
    created = _create(client, _candidate_ok(), ["2026-11-01"]).get_json()
    response = client.post(
        f"/api/rehearsal/{created['rehearsal']['id']}/days/2026-11-02/reverify",
        headers={"Accept": "application/json"},
    )
    assert response.status_code == 404
    assert response.get_json()["error"] == "day_not_selected"


def test_rehearsal_page_renders(client):
    assert client.get("/rehearsal").status_code == 200
    _publish_days(client, ["2026-11-01"])
    _create(client, _candidate_ok(), ["2026-11-01"])
    page = client.get("/rehearsal")
    assert page.status_code == 200
    assert "2026-11-01" in page.get_data(as_text=True)
    assert "启用候选契约" in page.get_data(as_text=True)


def test_enabling_the_same_rehearsal_twice_is_rejected(client):
    _publish_days(client, ["2026-11-01"])
    first = _create(client, _candidate_ok(), ["2026-11-01"]).get_json()
    url = f"/api/rehearsal/{first['rehearsal']['id']}/enable"
    assert client.post(url, headers={"Accept": "application/json"}).status_code == 200
    again = client.post(url, headers={"Accept": "application/json"})
    assert again.status_code == 409
    assert again.get_json()["error"] == "rehearsal_already_enabled"
    # The live contract was not bumped a second time.
    assert client.get("/api/contracts").get_json()["settlement"]["version"] == 2


def test_rehearsal_after_enable_can_switch_again(client):
    _publish_days(client, ["2026-11-01"])
    first = _create(client, _candidate_ok(), ["2026-11-01"]).get_json()
    assert client.post(
        f"/api/rehearsal/{first['rehearsal']['id']}/enable",
        headers={"Accept": "application/json"},
    ).status_code == 200

    # A rehearsal started after the enable has the new live contract as its
    # baseline and can itself be enabled.
    second = _create(
        client,
        [{"name": "ticket_id", "type": "text"}],
        ["2026-11-01"],
    ).get_json()
    assert second["can_enable"] is True
    enabled = client.post(
        f"/api/rehearsal/{second['rehearsal']['id']}/enable",
        headers={"Accept": "application/json"},
    )
    assert enabled.status_code == 200, enabled.get_json()
    assert client.get("/api/contracts").get_json()["settlement"]["version"] == 3
