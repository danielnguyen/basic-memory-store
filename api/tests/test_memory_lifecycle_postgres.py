from __future__ import annotations

import types
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
import psycopg
import pytest

import main as main_module
from services.memory_lifecycle import DURABLE_MEMORY_STATUSES
from storage.postgres import PostgresStore


class FakeQdrant:
    def ping(self):
        return True


def _settings():
    return types.SimpleNamespace(
        memory_api_key="testkey",
        require_request_id=True,
        enforce_request_id_header_body_match=True,
    )


def _promote(client: TestClient, *, request_id: str, owner_id: str, ref_id: str) -> dict:
    response = client.post(
        "/v1/internal/memory/promote",
        headers={"X-API-Key": "testkey", "X-Request-ID": request_id},
        json={
            "request_id": request_id,
            "owner_id": owner_id,
            "memory_type": "preference",
            "summary": f"private summary for {ref_id}",
            "source_refs": [{"ref_type": "message", "ref_id": ref_id}],
            "explanation": {"rationale": "explicit source"},
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["memory"]


def _transition(
    client: TestClient,
    *,
    memory_id: str,
    request_id: str,
    owner_id: str,
    status: str,
    related_memory_id: str | None = None,
):
    payload = {
        "request_id": request_id,
        "owner_id": owner_id,
        "status": status,
        "reason": {
            "code": "lifecycle_review",
            "metadata": {
                "source": "operator",
                "nested_private_content": {"text": "must not be persisted"},
            },
        },
    }
    if related_memory_id is not None:
        payload["related_memory_id"] = related_memory_id
    return client.post(
        f"/v1/internal/memory/{memory_id}/transition",
        headers={"X-API-Key": "testkey", "X-Request-ID": request_id},
        json=payload,
    )


def test_every_durable_status_round_trips_on_clean_postgresql_16(postgres_database):
    with psycopg.connect(postgres_database) as conn:
        for index, status in enumerate(DURABLE_MEMORY_STATUSES):
            memory_id = uuid4()
            conn.execute(
                """
                INSERT INTO memory_items (
                    id, owner_id, memory_type, summary, source_ref_hash,
                    promotion_state, status
                ) VALUES (%s, 'owner-status', 'fixture', 'bounded fixture', %s, 'promoted', %s)
                """,
                (memory_id, f"hash-{index}", status),
            )
        rows = conn.execute(
            """
            SELECT status
            FROM memory_items
            WHERE owner_id = 'owner-status'
            ORDER BY source_ref_hash
            """
        ).fetchall()

    assert {row[0] for row in rows} == set(DURABLE_MEMORY_STATUSES)


def test_transition_audit_relationships_owner_scope_idempotency_and_reopen(
    monkeypatch,
    postgres_database,
):
    monkeypatch.setattr(main_module, "settings", _settings(), raising=True)
    monkeypatch.setattr(main_module, "qdrant", FakeQdrant(), raising=True)
    first_store = PostgresStore(postgres_database)
    monkeypatch.setattr(main_module, "pg", first_store, raising=True)

    with TestClient(main_module.app) as client:
        original = _promote(client, request_id="rid-original", owner_id="owner-a", ref_id="message-original")
        replacement = _promote(client, request_id="rid-replacement", owner_id="owner-a", ref_id="message-replacement")
        other = _promote(client, request_id="rid-other", owner_id="owner-a", ref_id="message-other")
        foreign = _promote(client, request_id="rid-foreign", owner_id="owner-b", ref_id="message-foreign")

        stale = _transition(
            client,
            memory_id=original["memory_id"],
            request_id="rid-stale",
            owner_id="owner-a",
            status="stale",
        )
        assert stale.status_code == 200, stale.text
        assert stale.json()["memory"]["status"] == "stale"
        assert stale.json()["memory"]["freshness_state"] == "stale"

        repeated = _transition(
            client,
            memory_id=original["memory_id"],
            request_id="rid-stale-repeat",
            owner_id="owner-a",
            status="stale",
        )
        assert repeated.status_code == 200
        assert repeated.json()["changed"] is False
        assert repeated.json()["events_appended"] == []

        cross_owner = _transition(
            client,
            memory_id=original["memory_id"],
            request_id="rid-cross-owner",
            owner_id="owner-b",
            status="retracted",
        )
        assert cross_owner.status_code == 404

        missing_related = _transition(
            client,
            memory_id=replacement["memory_id"],
            request_id="rid-missing-related",
            owner_id="owner-a",
            status="corrected",
            related_memory_id=str(uuid4()),
        )
        assert missing_related.status_code == 404

        cross_owner_related = _transition(
            client,
            memory_id=replacement["memory_id"],
            request_id="rid-cross-owner-related",
            owner_id="owner-a",
            status="corrected",
            related_memory_id=foreign["memory_id"],
        )
        assert cross_owner_related.status_code == 404

        corrected = _transition(
            client,
            memory_id=replacement["memory_id"],
            request_id="rid-corrected",
            owner_id="owner-a",
            status="corrected",
            related_memory_id=original["memory_id"],
        )
        assert corrected.status_code == 200, corrected.text
        corrected_memory = corrected.json()["memory"]
        assert corrected_memory["status"] == "corrected"
        assert corrected_memory["freshness_state"] == "corrected"
        assert corrected_memory["supersedes_memory_id"] == original["memory_id"]

        conflicting = _transition(
            client,
            memory_id=other["memory_id"],
            request_id="rid-conflict",
            owner_id="owner-a",
            status="corrected",
            related_memory_id=original["memory_id"],
        )
        assert conflicting.status_code == 409

        superseded_item = _promote(
            client,
            request_id="rid-explicit-superseded",
            owner_id="owner-a",
            ref_id="message-explicit-superseded",
        )
        superseding_item = _promote(
            client,
            request_id="rid-explicit-superseding",
            owner_id="owner-a",
            ref_id="message-explicit-superseding",
        )
        superseded = _transition(
            client,
            memory_id=superseded_item["memory_id"],
            request_id="rid-explicit-supersession",
            owner_id="owner-a",
            status="superseded",
            related_memory_id=superseding_item["memory_id"],
        )
        assert superseded.status_code == 200
        assert superseded.json()["memory"]["superseded_by_memory_id"] == superseding_item["memory_id"]
        superseding_debug = client.get(
            f"/v1/internal/memory/{superseding_item['memory_id']}/debug?owner_id=owner-a",
            headers={"X-API-Key": "testkey"},
        ).json()
        assert superseding_debug["memory"]["supersedes_memory_id"] == superseded_item["memory_id"]

        debug_original = client.get(
            f"/v1/internal/memory/{original['memory_id']}/debug?owner_id=owner-a",
            headers={"X-API-Key": "testkey"},
        )
        assert debug_original.status_code == 200
        original_body = debug_original.json()
        assert original_body["memory"]["status"] == "superseded"
        assert original_body["memory"]["superseded_by_memory_id"] == replacement["memory_id"]
        lifecycle_events = [
            event for event in original_body["events"] if event["event_type"] == "state_changed"
        ]
        assert [(event["reason"]["previous_status"], event["reason"]["new_status"]) for event in lifecycle_events] == [
            ("active", "stale"),
            ("stale", "superseded"),
        ]
        assert all("private summary" not in str(event["reason"]) for event in lifecycle_events)
        assert all("nested_private_content" not in event["reason"].get("reason_metadata", {}) for event in lifecycle_events)

        hidden = client.get(
            f"/v1/internal/memory/{original['memory_id']}/debug?owner_id=owner-b",
            headers={"X-API-Key": "testkey"},
        )
        assert hidden.status_code == 404

    second_store = PostgresStore(postgres_database)
    monkeypatch.setattr(main_module, "pg", second_store, raising=True)
    with TestClient(main_module.app) as reopened_client:
        persisted = reopened_client.get(
            f"/v1/internal/memory/{replacement['memory_id']}/debug?owner_id=owner-a",
            headers={"X-API-Key": "testkey"},
        )
        assert persisted.status_code == 200
        body = persisted.json()
        assert body["memory"]["status"] == "corrected"
        assert body["memory"]["supersedes_memory_id"] == original["memory_id"]
        assert any(event["reason"].get("request_id") == "rid-corrected" for event in body["events"])


def test_rejected_transition_is_atomic_and_appends_no_success_event(monkeypatch, postgres_database):
    monkeypatch.setattr(main_module, "settings", _settings(), raising=True)
    monkeypatch.setattr(main_module, "qdrant", FakeQdrant(), raising=True)
    store = PostgresStore(postgres_database)
    monkeypatch.setattr(main_module, "pg", store, raising=True)

    with TestClient(main_module.app) as client:
        memory = _promote(client, request_id="rid-atomic-create", owner_id="owner-a", ref_id="message-atomic")
        before = client.get(
            f"/v1/internal/memory/{memory['memory_id']}/debug?owner_id=owner-a",
            headers={"X-API-Key": "testkey"},
        ).json()
        rejected = _transition(
            client,
            memory_id=memory["memory_id"],
            request_id="rid-atomic-reject",
            owner_id="owner-a",
            status="corrected",
        )
        assert rejected.status_code == 409
        after = client.get(
            f"/v1/internal/memory/{memory['memory_id']}/debug?owner_id=owner-a",
            headers={"X-API-Key": "testkey"},
        ).json()

    assert after["memory"]["status"] == before["memory"]["status"] == "active"
    assert len(after["events"]) == len(before["events"])


def test_existing_promote_supersession_remains_atomic_and_auditable(monkeypatch, postgres_database):
    monkeypatch.setattr(main_module, "settings", _settings(), raising=True)
    monkeypatch.setattr(main_module, "qdrant", FakeQdrant(), raising=True)
    store = PostgresStore(postgres_database)
    monkeypatch.setattr(main_module, "pg", store, raising=True)

    with TestClient(main_module.app) as client:
        original = _promote(
            client,
            request_id="rid-promote-original",
            owner_id="owner-a",
            ref_id="message-promote-original",
        )
        response = client.post(
            "/v1/internal/memory/promote",
            headers={"X-API-Key": "testkey", "X-Request-ID": "rid-promote-replacement"},
            json={
                "request_id": "rid-promote-replacement",
                "owner_id": "owner-a",
                "memory_type": "preference",
                "summary": "replacement memory",
                "source_refs": [{"ref_type": "message", "ref_id": "message-promote-replacement"}],
                "supersedes_memory_id": original["memory_id"],
            },
        )
        assert response.status_code == 200, response.text
        replacement = response.json()["memory"]
        assert replacement["supersedes_memory_id"] == original["memory_id"]

        original_debug = client.get(
            f"/v1/internal/memory/{original['memory_id']}/debug?owner_id=owner-a",
            headers={"X-API-Key": "testkey"},
        ).json()
        assert original_debug["memory"]["superseded_by_memory_id"] == replacement["memory_id"]
        superseded_event = next(
            event for event in original_debug["events"] if event["event_type"] == "superseded"
        )
        assert superseded_event["reason"]["previous_status"] == "active"
        assert superseded_event["reason"]["new_status"] == "superseded"

        conflict = client.post(
            "/v1/internal/memory/promote",
            headers={"X-API-Key": "testkey", "X-Request-ID": "rid-promote-conflict"},
            json={
                "request_id": "rid-promote-conflict",
                "owner_id": "owner-a",
                "memory_type": "preference",
                "summary": "conflicting replacement",
                "source_refs": [{"ref_type": "message", "ref_id": "message-promote-conflict"}],
                "supersedes_memory_id": original["memory_id"],
            },
        )
        assert conflict.status_code == 409


def test_decay_and_suppression_decision_records_are_debuggable_in_postgres(monkeypatch, postgres_database):
    monkeypatch.setattr(main_module, "settings", _settings(), raising=True)
    monkeypatch.setattr(main_module, "qdrant", FakeQdrant(), raising=True)
    store = PostgresStore(postgres_database)
    monkeypatch.setattr(main_module, "pg", store, raising=True)

    with TestClient(main_module.app) as client:
        memory = _promote(client, request_id="rid-decay-create", owner_id="owner-a", ref_id="message-decay")
        decay = client.post(
            f"/v1/internal/memory/{memory['memory_id']}/decay",
            headers={"X-API-Key": "testkey", "X-Request-ID": "rid-decay"},
            json={
                "request_id": "rid-decay",
                "owner_id": "owner-a",
                "decay_factor": 0.5,
                "demote": True,
                "reason": {"code": "stale_implementation_detail", "metadata": {"age_days": 90}},
            },
        )
        assert decay.status_code == 200, decay.text
        decayed = decay.json()["memory"]
        assert decayed["promotion_state"] == "decayed"
        assert decayed["freshness_state"] == "forgotten_or_demoted"
        assert decayed["source_refs"] == memory["source_refs"]

        debug = client.get(
            f"/v1/internal/memory/{memory['memory_id']}/debug?owner_id=owner-a",
            headers={"X-API-Key": "testkey"},
        ).json()
        decayed_event = next(event for event in debug["events"] if event["event_type"] == "decayed")
        assert decayed_event["reason"]["reason_code"] == "stale_implementation_detail"
        assert decayed_event["reason"]["demoted"] is True

        suppressed = client.post(
            "/v1/internal/memory/evaluate",
            headers={"X-API-Key": "testkey", "X-Request-ID": "rid-suppressed"},
            json={
                "request_id": "rid-suppressed",
                "owner_id": "owner-a",
                "persist_decision": True,
                "candidate": {"summary": "unsupported candidate", "unsupported": True},
            },
        )
        assert suppressed.status_code == 200, suppressed.text
        record = suppressed.json()["decision_record"]
        assert record["memory"]["promotion_state"] == "suppressed"
        assert record["memory"]["freshness_state"] == "forgotten_or_demoted"
        assert record["memory"]["source_refs"][0]["support_kind"] == "decision_record"
        assert record["events"][0]["event_type"] == "suppressed"


def test_event_storage_failure_rolls_back_status_change(monkeypatch, postgres_database):
    monkeypatch.setattr(main_module, "settings", _settings(), raising=True)
    monkeypatch.setattr(main_module, "qdrant", FakeQdrant(), raising=True)
    store = PostgresStore(postgres_database)
    monkeypatch.setattr(main_module, "pg", store, raising=True)

    with TestClient(main_module.app) as setup_client:
        memory = _promote(
            setup_client,
            request_id="rid-storage-failure-create",
            owner_id="owner-a",
            ref_id="message-storage-failure",
        )

    with psycopg.connect(postgres_database) as conn:
        conn.execute(
            """
            CREATE FUNCTION reject_lifecycle_event() RETURNS trigger AS $$
            BEGIN
              IF NEW.event_type = 'state_changed' THEN
                RAISE EXCEPTION 'injected lifecycle event failure';
              END IF;
              RETURN NEW;
            END;
            $$ LANGUAGE plpgsql;
            CREATE TRIGGER reject_lifecycle_event_trigger
              BEFORE INSERT ON memory_events
              FOR EACH ROW EXECUTE FUNCTION reject_lifecycle_event();
            """
        )
        conn.commit()

    failure_store = PostgresStore(postgres_database)
    monkeypatch.setattr(main_module, "pg", failure_store, raising=True)
    with TestClient(main_module.app, raise_server_exceptions=False) as client:
        failed = _transition(
            client,
            memory_id=memory["memory_id"],
            request_id="rid-storage-failure",
            owner_id="owner-a",
            status="stale",
        )
        assert failed.status_code == 500

    with psycopg.connect(postgres_database) as conn:
        row = conn.execute(
            "SELECT status FROM memory_items WHERE id = %s",
            (memory["memory_id"],),
        ).fetchone()
        event_count = conn.execute(
            """
            SELECT count(*) FROM memory_events
            WHERE memory_id = %s AND event_type = 'state_changed'
            """,
            (memory["memory_id"],),
        ).fetchone()[0]

    assert row[0] == "active"
    assert event_count == 0


def test_summary_search_ranking_owner_lifecycle_and_safe_queries(monkeypatch, postgres_database):
    from datetime import datetime, timedelta, timezone
    from psycopg.types.json import Json

    monkeypatch.setattr(main_module, "settings", _settings())
    monkeypatch.setattr(main_module, "qdrant", FakeQdrant())
    monkeypatch.setattr(main_module, "pg", PostgresStore(postgres_database))
    strong, weak, foreign = uuid4(), uuid4(), uuid4()
    now = datetime.now(timezone.utc)
    fixtures = [
        (strong, "owner-a", "The synthetic silver lighthouse marks the harbor.", "active", "promoted", None, None),
        (weak, "owner-a", "A lighthouse marks a distant coast.", "active", "promoted", now + timedelta(days=1), None),
        (foreign, "owner-b", "Private silver lighthouse secret.", "active", "promoted", None, None),
    ]
    for status in DURABLE_MEMORY_STATUSES:
        if status != "active":
            fixtures.append((uuid4(), "owner-a", "silver lighthouse", status, "promoted", None, None))
    for state in ("candidate", "suppressed", "decayed"):
        fixtures.append((uuid4(), "owner-a", "silver lighthouse", "active", state, None, None))
    fixtures.extend([
        (uuid4(), "owner-a", "silver lighthouse expired", "active", "promoted", now - timedelta(days=1), None),
        (uuid4(), "owner-a", "silver lighthouse replaced", "active", "promoted", None, strong),
    ])
    with psycopg.connect(postgres_database) as conn:
        assert conn.execute("SHOW server_version_num").fetchone()[0].startswith("16")
        for memory_id, owner, summary, status, promotion, expiry, successor in fixtures:
            conn.execute(
                """INSERT INTO memory_items
                   (id, owner_id, summary, memory_type, source_ref_hash, status, promotion_state,
                    expires_at, superseded_by_memory_id, source_refs_json, confidence, explanation_json)
                   VALUES (%s, %s, %s, 'core', %s, %s, %s, %s, %s, %s, 0.8, %s)""",
                (memory_id, owner, summary, str(memory_id), status, promotion, expiry, successor,
                 Json([{"ref_type": "message", "ref_id": "synthetic-source", "metadata": {"token": "SECRET"}}]),
                 Json({"token": "SECRET"})),
            )
        before = conn.execute("SELECT row_to_json(m) FROM memory_items m ORDER BY id").fetchall()
        events_before = conn.execute("SELECT count(*) FROM memory_events").fetchone()

    with TestClient(main_module.app) as client:
        def search(query, **params):
            return client.get("/v1/internal/memory/search", headers={"X-API-Key": "testkey"},
                              params={"owner_id": "owner-a", "query": query, **params})

        for query in ("What did I save about the silver lighthouse?", "silver lighthouse", "'silver' & lighthouse!",
                      '"silver lighthouse" | !missing', "silver lighthouses"):
            response = search(query)
            assert response.status_code == 200, response.text
            memories = response.json()["memories"]
            assert [m["memory_id"] for m in memories] == [str(strong), str(weak)]
            assert all(m["owner_id"] == "owner-a" and m["freshness_state"] == "active" for m in memories)
            assert memories[0]["confidence"] == 0.8
            assert "SECRET" not in response.text and "Private" not in response.text
            assert memories[0]["source_refs"] == [{"ref_type": "message", "ref_id": "synthetic-source", "support_kind": "direct"}]
            assert "explanation" not in memories[0] and "events" not in response.json()
        assert len(search("silver lighthouse", limit=1).json()["memories"]) == 1
        assert search("silver lighthouse", owner_id="owner-b").json()["memories"][0]["memory_id"] == str(foreign)
        assert search("silver lighthouse", owner_id="missing").json() == {"memories": []}
        for query in ("unicorn nebula", "'; DROP TABLE memory_items; --", "' OR 1=1; --"):
            assert search(query).json() == {"memories": []}
        for query in ("", "   ", "the and or", "!!!", "x" * 501):
            assert search(query).status_code == 422
        assert search("silver", limit=11).status_code == 422
        assert search("silver", owner_id="   ").status_code == 422

    with psycopg.connect(postgres_database) as conn:
        assert conn.execute("SELECT row_to_json(m) FROM memory_items m ORDER BY id").fetchall() == before
        assert conn.execute("SELECT count(*) FROM memory_events").fetchone() == events_before


# Same wire shape as the pinned Node-RED #32 promotion Function; synthetic values only.
def _bridge_request(request_id="githubmemory-123", issue_number=7):
    return {
        "request_id": request_id, "owner_id": "bridge-owner", "memory_type": "core",
        "summary": "Clean the telescope every Tuesday",
        "source_refs": [{"ref_type": "github_issue",
                         "ref_id": f"danielnguyen/test-repo#{issue_number}",
                         "support_kind": "explicit_user_request"}],
        "explanation": {"source": "github_memory_ingest", "explicit_user_request": True},
        "reinforce": False,
    }


def _bridge_post(client, payload, *, verified=True):
    headers = {"X-API-Key": "testkey", "X-Request-ID": payload["request_id"]}
    if verified:
        headers["X-BMS-Memory-Bridge-Key"] = "b" * 48
    return client.post("/v1/internal/memory/promote", headers=headers, json=payload)


def _bridge_client(monkeypatch, dsn):
    config = _settings()
    config.memory_bridge_key, config.memory_bridge_owner_id = "b" * 48, "bridge-owner"
    monkeypatch.setattr(main_module, "settings", config)
    monkeypatch.setattr(main_module, "qdrant", FakeQdrant())
    monkeypatch.setattr(main_module, "pg", PostgresStore(dsn))
    return TestClient(main_module.app)


def test_bridge_save_exact_version_readback_and_timezone(monkeypatch, postgres_database):
    from services.memory_items import bridge_save_evidence

    with _bridge_client(monkeypatch, postgres_database) as client:
        for copied_first, number in ((False, 7), (True, 8)):
            payload = _bridge_request(f"githubmemory-{number + 100}", number)
            if copied_first:
                copy = _bridge_post(client, {**payload, "scores": {"salience_score": 0.8, "restricted": True},
                                             "confidence": 0.7, "generation_trace_id": "synthetic-trace"},
                                    verified=False).json()["memory"]
                with psycopg.connect(postgres_database) as conn:
                    assert conn.execute("SELECT count(*) FROM memory_events WHERE reason_json ? 'bridge_save'").fetchone()[0] == 1
            admitted = _bridge_post(client, payload)
            assert admitted.status_code == 200
            memory = admitted.json()["memory"]
            if copied_first:
                assert memory == copy
                assert admitted.json()["events_appended"] == ["promoted"]
            mid = memory["memory_id"]
            debug = client.get(f"/v1/internal/memory/{mid}/debug", params={"owner_id": "bridge-owner"},
                               headers={"X-API-Key": "testkey"})
            assert debug.status_code == 200
            assert debug.json()["memory"] == memory
            with psycopg.connect(postgres_database) as conn:
                events = conn.execute("SELECT event_type, reason_json FROM memory_events WHERE memory_id = %s", (mid,)).fetchall()
                proofs = [reason["bridge_save"] for kind, reason in events if kind == "promoted" and "bridge_save" in reason]
                assert len(proofs) == 1
                proof = proofs[0]
                assert proof["request_id"] == payload["request_id"]
                assert proof["source_ref"] == f"danielnguyen/test-repo#{number}"
                assert proof["owner_id"] == "bridge-owner" and proof["memory_id"] == mid
                assert payload["summary"] not in str(events)
                for zone in ("UTC", "America/Toronto"):
                    conn.execute("SELECT set_config('TimeZone', %s, true)", (zone,))
                    row = conn.execute("""SELECT id, owner_id, memory_type, summary, source_refs_json, source_ref_hash,
                        scores_json, promotion_state, status, supersedes_memory_id, superseded_by_memory_id,
                        last_reinforced_at, expires_at, derivation_version, confidence, explanation_json,
                        generation_trace_id, created_at, updated_at FROM memory_items WHERE id = %s""", (mid,)).fetchone()
                    assert bridge_save_evidence(main_module.pg._memory_item_from_row(row), payload["request_id"]) == proof
            retry = _bridge_post(client, payload)
            assert retry.status_code == 200 and retry.json()["events_appended"] == []
            assert retry.json()["memory"] == memory
            for patch in ({"summary": "Clean the telescope every Wednesday"},
                          {"source_refs": _bridge_request(issue_number=99)["source_refs"]}):
                assert _bridge_post(client, {**payload, **patch}).status_code == 409
        with psycopg.connect(postgres_database) as conn:
            assert conn.execute("SELECT count(*) FROM memory_items").fetchone()[0] == 2
            assert conn.execute("SELECT count(*) FROM memory_events").fetchone()[0] == 5
    from psycopg.conninfo import make_conninfo
    toronto = make_conninfo(postgres_database, options="-c timezone=America/Toronto")
    with _bridge_client(monkeypatch, toronto) as client:
        for number in (7, 8):
            retry = _bridge_post(client, _bridge_request(f"githubmemory-{number + 100}", number))
            assert retry.status_code == 200 and retry.json()["events_appended"] == []
            assert retry.json()["memory"]["summary"] == "Clean the telescope every Tuesday"


def test_bridge_concurrent_retry_conflict_and_cross_owner(monkeypatch, postgres_database):
    from concurrent.futures import ThreadPoolExecutor

    with _bridge_client(monkeypatch, postgres_database) as client:
        payload = _bridge_request()
        with ThreadPoolExecutor(max_workers=4) as executor:
            responses = list(executor.map(lambda _: _bridge_post(client, payload), range(4)))
        assert [r.status_code for r in responses] == [200] * 4
        assert sum(r.json()["created"] for r in responses) == 1
        assert len({r.json()["memory"]["memory_id"] for r in responses}) == 1
        # Same request and source, different content: exactly one first delivery wins.
        first = _bridge_request("githubmemory-456", 9)
        second = {**first, "summary": "Clean the telescope every Wednesday"}
        with ThreadPoolExecutor(max_workers=2) as executor:
            conflicting = list(executor.map(lambda p: _bridge_post(client, p), (first, second)))
        assert sorted(r.status_code for r in conflicting) == [200, 409]
        winner = next(r.json()["memory"] for r in conflicting if r.status_code == 200)
        assert winner["summary"] in (first["summary"], second["summary"])
        # An ordinary foreign owner's matching source/request cannot block or confer origin.
        foreign = {**_bridge_request("githubmemory-789", 10), "owner_id": "other-owner"}
        assert _bridge_post(client, foreign, verified=False).status_code == 200
        assert _bridge_post(client, foreign).status_code == 403
        assert _bridge_post(client, _bridge_request("githubmemory-789", 10)).status_code == 200
        with psycopg.connect(postgres_database) as conn:
            assert conn.execute("SELECT count(*) FROM memory_items").fetchone()[0] == 4
            assert conn.execute("SELECT count(*) FROM memory_events").fetchone()[0] == 8
            assert conn.execute("SELECT count(*) FROM memory_events WHERE owner_id = 'other-owner' AND reason_json ? 'bridge_save'").fetchone()[0] == 0


def test_bridge_unverified_mutation_and_withdrawal_prevent_replay(monkeypatch, postgres_database):
    with _bridge_client(monkeypatch, postgres_database) as client:
        for number, status in enumerate(("retracted", "expired", "superseded", "forgotten_or_demoted"), 20):
            payload = _bridge_request(f"githubmemory-{number}", number)
            mid = _bridge_post(client, payload).json()["memory"]["memory_id"]
            replacement_id = None
            if status == "superseded":
                replacement_id = _promote(client, request_id="replacement", owner_id="bridge-owner",
                                          ref_id="replacement")["memory_id"]
            response = _transition(client, memory_id=mid, request_id=f"withdraw-{number}",
                                   owner_id="bridge-owner", status=status, related_memory_id=replacement_id)
            assert response.status_code == 200
            assert _bridge_post(client, payload).status_code == 409
            with psycopg.connect(postgres_database) as conn:
                assert conn.execute("SELECT status FROM memory_items WHERE id = %s", (mid,)).fetchone()[0] == status
        payload = _bridge_request("githubmemory-555", 55)
        mid = _bridge_post(client, payload).json()["memory"]["memory_id"]
        edited = _bridge_post(client, {**payload, "summary": "Clean the telescope every Wednesday"}, verified=False)
        assert edited.status_code == 200 and edited.json()["memory"]["memory_id"] == mid
        assert _bridge_post(client, payload).status_code == 409
        with psycopg.connect(postgres_database) as conn:
            assert conn.execute("SELECT summary FROM memory_items WHERE id = %s", (mid,)).fetchone()[0] == edited.json()["memory"]["summary"]
        # Even restoring the old content through ordinary promotion cannot restore its admission.
        assert _bridge_post(client, payload, verified=False).status_code == 200
        assert _bridge_post(client, payload).status_code == 409
        demoted = _bridge_request("githubmemory-556", 56)
        mid = _bridge_post(client, demoted).json()["memory"]["memory_id"]
        response = client.post(f"/v1/internal/memory/{mid}/decay",
                               headers={"X-API-Key": "testkey", "X-Request-ID": "demote"},
                               json={"request_id": "demote", "owner_id": "bridge-owner", "demote": True,
                                     "decay_factor": 1.0, "reason": {"code": "lifecycle_review"}})
        assert response.status_code == 200
        assert _bridge_post(client, demoted).status_code == 409
        with psycopg.connect(postgres_database) as conn:
            assert conn.execute("SELECT promotion_state FROM memory_items WHERE id = %s", (mid,)).fetchone()[0] == "decayed"
            assert conn.execute("SELECT count(*) FROM memory_items").fetchone()[0] == 7
            assert conn.execute("SELECT count(*) FROM memory_events").fetchone()[0] == 21


def test_bridge_legacy_withdrawn_copy_and_event_failure(monkeypatch, postgres_database):
    import pytest

    with _bridge_client(monkeypatch, postgres_database) as client:
        for number, patch in ((60, "candidate"), (61, "retracted"), (62, "expired")):
            payload = _bridge_request(f"githubmemory-{number}", number)
            mid = _bridge_post(client, payload, verified=False).json()["memory"]["memory_id"]
            with psycopg.connect(postgres_database) as conn:
                if patch == "candidate":
                    conn.execute("UPDATE memory_items SET promotion_state = 'candidate' WHERE id = %s", (mid,))
                elif patch == "expired":
                    conn.execute("UPDATE memory_items SET expires_at = now() - interval '1 day' WHERE id = %s", (mid,))
                else:
                    conn.execute("UPDATE memory_items SET status = 'retracted' WHERE id = %s", (mid,))
            assert _bridge_post(client, payload).status_code == 409
        with psycopg.connect(postgres_database) as conn:
            conn.execute("""CREATE FUNCTION fail_bridge_event() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN IF NEW.reason_json ? 'bridge_save' THEN RAISE EXCEPTION 'synthetic event failure';
                END IF; RETURN NEW; END $$""")
            conn.execute("CREATE TRIGGER fail_bridge_event BEFORE INSERT ON memory_events FOR EACH ROW EXECUTE FUNCTION fail_bridge_event()")
        fresh = _bridge_request("githubmemory-700", 70)
        copied = _bridge_request("githubmemory-710", 71)
        _bridge_post(client, copied, verified=False)
        for payload in (fresh, copied):
            with pytest.raises(psycopg.errors.RaiseException, match="synthetic event failure"):
                _bridge_post(client, payload)
        with psycopg.connect(postgres_database) as conn:
            assert conn.execute("SELECT count(*) FROM memory_items").fetchone()[0] == 4
            assert conn.execute("SELECT count(*) FROM memory_events").fetchone()[0] == 8
            assert conn.execute("SELECT count(*) FROM memory_events WHERE reason_json ? 'bridge_save'").fetchone()[0] == 0


def test_bridge_forged_metadata_never_confers_origin(monkeypatch, postgres_database):
    from functools import partial
    from uuid import UUID
    from services.memory_items import source_ref_hash

    with _bridge_client(monkeypatch, postgres_database) as client:
        payload = _bridge_request()
        forged = {"schema": "bms-bridge-save/v1", "request_id": payload["request_id"]}
        untrusted = {**payload, "explanation": {**payload["explanation"], "bridge_save": forged}}
        mid = _bridge_post(client, untrusted, verified=False).json()["memory"]["memory_id"]
        reinforced = client.post(f"/v1/internal/memory/{mid}/reinforce",
                                 headers={"X-API-Key": "testkey", "X-Request-ID": "forged-reinforce"},
                                 json={"request_id": "forged-reinforce", "owner_id": "bridge-owner",
                                       "reason": {"bridge_save": forged}})
        assert reinforced.status_code == 200
        # Exercise internal event writers too: arbitrary lifecycle metadata and decision reasons.
        client.portal.call(partial(main_module.pg.append_memory_lifecycle_event,
                                   memory_id=UUID(mid), owner_id="bridge-owner", event_type="promoted",
                                   reason_json={"request_id": payload["request_id"], "bridge_save": forged}))
        client.portal.call(partial(main_module.pg.record_memory_decision,
                                   owner_id="bridge-owner", memory_type="core", summary=payload["summary"],
                                   source_refs_json=payload["source_refs"], source_ref_hash="decision-fixture",
                                   scores_json={}, promotion_state="candidate", status="active",
                                   explanation_json={"bridge_save": forged}, request_id="forged-decision",
                                   event_type="promoted", reason_json={"bridge_save": forged}))
        client.portal.call(partial(main_module.pg.decay_memory_item,
                                   memory_id=UUID(mid), owner_id="bridge-owner", decay_factor=0.1,
                                   demote=False, request_id="forged-decay", reason_json={"bridge_save": forged}))
        assert _bridge_post(client, payload).status_code == 409
        with psycopg.connect(postgres_database) as conn:
            assert conn.execute("SELECT count(*) FROM memory_events WHERE reason_json ? 'bridge_save'").fetchone()[0] == 0
            assert conn.execute("SELECT explanation_json->'bridge_save' FROM memory_items WHERE id = %s", (mid,)).fetchone()[0] == forged
            assert conn.execute("SELECT source_ref_hash FROM memory_items WHERE id = %s", (mid,)).fetchone()[0] == source_ref_hash(payload["source_refs"])


def test_bridge_procedural_save_uses_existing_admission(monkeypatch, postgres_database):
    with _bridge_client(monkeypatch, postgres_database) as client:
        payload = {**_bridge_request(), "summary": "Run the telescope maintenance procedure every Saturday"}
        evaluated = client.post("/v1/internal/memory/evaluate",
                                headers={"X-API-Key": "testkey", "X-Request-ID": payload["request_id"]},
                                json={"request_id": payload["request_id"], "owner_id": payload["owner_id"],
                                      "persist_decision": False,
                                      "candidate": {"summary": payload["summary"], "source_refs": payload["source_refs"],
                                                    "explicit_instruction": True}})
        assert evaluated.status_code == 200
        assert evaluated.json()["decision"] == "promote"
        assert evaluated.json()["target_memory_type"] == "procedural"
        payload["memory_type"] = evaluated.json()["target_memory_type"]
        saved = _bridge_post(client, payload)
        assert saved.status_code == 200 and saved.json()["memory"]["memory_type"] == "procedural"
        with psycopg.connect(postgres_database) as conn:
            proof = conn.execute("SELECT reason_json->'bridge_save' FROM memory_events WHERE event_type = 'promoted'").fetchone()[0]
            assert proof["memory_id"] == saved.json()["memory"]["memory_id"]
            assert conn.execute("SELECT count(*) FROM memory_items").fetchone()[0] == 1


class SaveEmbedder:
    """Controlled vectors exercise discovery; this is not a model-quality benchmark."""
    def __init__(self):
        self.calls = []
        self.fail = False

    async def embed_texts(self, model, texts):
        self.calls.append((model, texts))
        if self.fail:
            raise RuntimeError("synthetic embedder outage")
        return [[0.8, 0.6, 0.0] if text.startswith("Observe") else [1.0, 0.0, 0.0] for text in texts]


def _save_vectors():
    from qdrant_client import QdrantClient
    from storage.qdrant import QdrantStore

    embedder = SaveEmbedder()
    store = QdrantStore("http://unused", "synthetic-saves", embedder, "test-embed")
    store.client.close()
    store.client = QdrantClient(":memory:")
    return store, embedder


def _save_retrieve(client, cid, query="telescope", **patch):
    payload = {
        "request_id": "retrieve-saves", "owner_id": "bridge-owner", "query": query,
        "retrieval": {"scope": "owner", "k": 2, "min_score": 1.0},
        "include_artifacts": True,
    }
    payload.update(patch)
    return client.post(f"/v2/conversations/{cid}/retrieve",
                       headers={"X-API-Key": "testkey", "X-Request-ID": "retrieve-saves"}, json=payload)


def _fresh_save_conversation(client):
    cid = client.portal.call(main_module.pg.create_conversation, "bridge-owner", "new-client")
    # Unrelated canonical history must survive saves, failed embedding, and verification failure.
    client.portal.call(main_module.pg.add_message, cid, "bridge-owner", "user", "Unrelated history")
    return cid


def test_verified_saves_http_keyword_paraphrase_shortlist_and_shared_embedding(monkeypatch, postgres_database):
    vectors, embedder = _save_vectors()
    with _bridge_client(monkeypatch, postgres_database) as client:
        monkeypatch.setattr(main_module, "qdrant", vectors)
        first = _bridge_post(client, _bridge_request()).json()["memory"]
        for number in (8, 9, 10):
            payload = _bridge_request(f"githubmemory-{number}", number)
            payload["summary"] = "Observe the planets every Friday"
            assert _bridge_post(client, payload).status_code == 200
        # Same verified request indexes idempotently, without creating duplicate points.
        assert _bridge_post(client, _bridge_request()).status_code == 200
        assert vectors.client.count(vectors.collection).count == 4
        points = vectors.client.scroll(vectors.collection, limit=10)[0]
        assert all(set(p.payload) == {"ref_type", "owner_id", "memory_id", "version_digest"} for p in points)
        assert str(first["memory_id"]) not in {str(p.id) for p in points}
        assert client.portal.call(lambda: vectors.search(owner_id="bridge-owner", query="telescope")) == []
        assert client.portal.call(lambda: vectors.search_artifact_chunks(
            owner_id="bridge-owner", query="telescope", k=3, min_score=0.0)) == []
        cid = _fresh_save_conversation(client)
        shortlist_options = {"scope": "owner", "k": 2, "min_score": 0.25}
        before = len(embedder.calls)
        response = _save_retrieve(client, cid, retrieval=shortlist_options)
        assert response.status_code == 200, response.text
        bundle = response.json()["bundle"]
        assert len(embedder.calls) == before + 1  # saves + messages + artifacts share one query vector
        assert len(bundle["verified_saves"]) == 3
        direct = bundle["verified_saves"][0]
        assert direct["memory_id"] == first["memory_id"]
        assert direct["summary"] == first["summary"]
        assert direct["source_refs"] == first["source_refs"]
        assert direct["matched_by"] == ["keyword", "semantic"]
        assert "conversation_id" not in direct and "message_id" not in direct
        assert [row["content"] for row in bundle["recent"]] == ["Unrelated history"]
        assert bundle["semantic"] == [] and bundle["artifact_refs"] == []
        assert bundle["observed_metadata"]["estimated_chars"] <= 200
        assert bundle["token_estimate_total"] <= 50
        paraphrase = "Maintain optical equipment before dawn"
        with psycopg.connect(postgres_database) as conn:
            overlap = conn.execute("""SELECT tsvector_to_array(to_tsvector('english', %s)) &&
                tsvector_to_array(to_tsvector('english', %s))""", (first["summary"], paraphrase)).fetchone()[0]
            assert not overlap
        result = _save_retrieve(client, cid, paraphrase, retrieval=shortlist_options).json()["bundle"]["verified_saves"]
        assert first["memory_id"] in {row["memory_id"] for row in result}
        assert all(row["matched_by"] == ["semantic"] for row in result)
        near_miss = _save_retrieve(client, cid, "What time does the telescope cleaning finish?", retrieval=shortlist_options).json()
        assert 1 <= len(near_miss["bundle"]["verified_saves"]) <= 3
        assert "answer" not in near_miss and "selected" not in near_miss
        # Keyword-only comparison: no semantic discovery, direct hits survive vector failure.
        embedder.fail = True
        assert _save_retrieve(client, cid, paraphrase, retrieval=shortlist_options).json()["bundle"]["verified_saves"] == []
        fallback = _save_retrieve(client, cid, retrieval=shortlist_options).json()["bundle"]
        assert [r["memory_id"] for r in fallback["verified_saves"]] == [first["memory_id"]]
        assert fallback["verified_saves"][0]["matched_by"] == ["keyword"]
        assert fallback["recent"][0]["content"] == "Unrelated history"


@pytest.mark.parametrize("change", [
    "ordinary", "missing_proof", "forged_proof", "stale_proof", "changed_version",
    "wrong_owner", "expired", "retracted", "superseded", "demoted", "mismatched_vector",
    "mismatched_identity", "wrong_event_type",
])
def test_verified_save_exclusions_before_embedding_and_on_both_retrieval_paths(
    monkeypatch, postgres_database, change,
):
    from services.memory_items import index_verified_save
    from psycopg.types.json import Json

    vectors, embedder = _save_vectors()
    with _bridge_client(monkeypatch, postgres_database) as client:
        monkeypatch.setattr(main_module, "qdrant", vectors)
        saved = _bridge_post(client, _bridge_request(), verified=change != "ordinary").json()["memory"]
        mid = saved["memory_id"]
        with psycopg.connect(postgres_database) as conn:
            if change == "missing_proof":
                conn.execute("DELETE FROM memory_events WHERE memory_id = %s", (mid,))
            elif change == "stale_proof":
                conn.execute("UPDATE memory_events SET reason_json = jsonb_set(reason_json, '{bridge_save,version_digest}', '\"old-version\"') WHERE memory_id = %s", (mid,))
            elif change == "forged_proof":
                conn.execute("UPDATE memory_events SET reason_json = %s WHERE memory_id = %s",
                             (Json({"request_id": "forged", "bridge_save": {"schema": "bms-bridge-save/v1"}}), mid))
            elif change == "wrong_event_type":
                conn.execute("UPDATE memory_events SET event_type = 'reinforced' WHERE memory_id = %s", (mid,))
            elif change == "changed_version":
                conn.execute("UPDATE memory_items SET summary = 'telescope changed private content' WHERE id = %s", (mid,))
            elif change == "wrong_owner":
                conn.execute("UPDATE memory_items SET owner_id = 'different-owner' WHERE id = %s", (mid,))
            elif change == "expired":
                conn.execute("UPDATE memory_items SET expires_at = now() - interval '1 day' WHERE id = %s", (mid,))
            elif change == "retracted":
                conn.execute("UPDATE memory_items SET status = 'retracted' WHERE id = %s", (mid,))
            elif change == "superseded":
                conn.execute("UPDATE memory_items SET superseded_by_memory_id = id WHERE id = %s", (mid,))
            elif change == "demoted":
                conn.execute("UPDATE memory_items SET promotion_state = 'candidate' WHERE id = %s", (mid,))
        if change in {"mismatched_vector", "mismatched_identity"}:
            point = vectors.client.scroll(vectors.collection)[0][0]
            patch = {"version_digest": "stale-version"} if change == "mismatched_vector" else {"memory_id": str(uuid4())}
            vectors.client.set_payload(vectors.collection, {**patch, "summary": "untrusted payload text"}, [point.id])
        if change == "ordinary":
            from qdrant_client.models import PointStruct

            # Simulate an untrusted vector for an ordinary lookalike without embedding its text.
            vectors.ensure_collection(vector_size=3)
            vectors.client.upsert(vectors.collection, [PointStruct(
                id=str(uuid4()), vector=[1.0, 0.0, 0.0], payload={"ref_type": "verified_save",
                    "owner_id": "bridge-owner", "memory_id": mid, "version_digest": "unverified"})])
        before = len(embedder.calls)
        indexed = client.portal.call(lambda: index_verified_save(
            main_module.pg, vectors, owner_id="bridge-owner", memory_id=mid)) if change not in {"mismatched_vector", "mismatched_identity"} else True
        if change not in {"mismatched_vector", "mismatched_identity"}:
            assert not indexed
            assert len(embedder.calls) == before  # ineligible summary never sent to embedder
        cid = _fresh_save_conversation(client)
        for query in ("telescope", "Maintain optical equipment before dawn"):
            response = _save_retrieve(client, cid, query)
            assert response.status_code == 200, response.text
            rows = response.json()["bundle"]["verified_saves"]
            if change in {"mismatched_vector", "mismatched_identity"} and query == "telescope":
                assert len(rows) == 1 and rows[0]["matched_by"] == ["keyword"]
                assert rows[0]["summary"] == saved["summary"]
            else:
                assert rows == []
            assert "untrusted payload text" not in response.text


def test_verified_save_http_restrictions_and_raw_mode(monkeypatch, postgres_database):
    from test_retrieve_bundle_mvp import _mandatory_policy

    vectors, embedder = _save_vectors()
    with _bridge_client(monkeypatch, postgres_database) as client:
        monkeypatch.setattr(main_module, "qdrant", vectors)
        assert _bridge_post(client, _bridge_request()).status_code == 200
        cid = _fresh_save_conversation(client)
        patches = [
            {"retrieval": {"scope": "conversation"}}, {"retrieval": {"scope": "client"}},
            {"allowed_memory_domains": []}, {"allowed_memory_domains": ["technical"]},
            {"blocked_memory_domains": ["personal"]}, {"containment_policy": _mandatory_policy()},
            {"mode": "raw"},
        ]
        for patch in patches:
            response = _save_retrieve(client, cid, **patch)
            assert response.status_code == 200, response.text
            assert response.json()["bundle"]["verified_saves"] == []
        assert _save_retrieve(client, cid, owner_id="other-owner").status_code == 404
        assert _save_retrieve(client, uuid4()).status_code == 404
        assert client.post(f"/v2/conversations/{cid}/retrieve", json={}).status_code == 401
        incompatible = _save_retrieve(client, cid, allowed_memory_domains=["personal"], containment_policy=_mandatory_policy())
        assert incompatible.status_code == 422
        assert len(_save_retrieve(client, cid).json()["bundle"]["verified_saves"]) == 1
        foreign_cid = client.portal.call(main_module.pg.create_conversation, "other-owner", "other-client")
        foreign = _save_retrieve(client, foreign_cid, owner_id="other-owner")
        assert foreign.status_code == 200
        assert foreign.json()["bundle"]["verified_saves"] == []


def test_verified_save_index_recovery_outages_timezone_and_verification_failure(monkeypatch, postgres_database):
    from tools.reindex import reindex_verified_saves
    from psycopg.conninfo import make_conninfo

    vectors, embedder = _save_vectors()
    with _bridge_client(monkeypatch, postgres_database) as client:
        monkeypatch.setattr(main_module, "qdrant", vectors)
        embedder.fail = True
        result = _bridge_post(client, _bridge_request())
        assert result.status_code == 200  # durable save survives embedding outage
        mid = UUID(result.json()["memory"]["memory_id"])
        embedder.fail = False
        original_upsert = vectors.client.upsert
        monkeypatch.setattr(vectors.client, "upsert", lambda **kw: (_ for _ in ()).throw(RuntimeError("synthetic vector outage")))
        assert _bridge_post(client, _bridge_request()).status_code == 200
        # The failed vector write also leaves keyword fallback available.
        cid = _fresh_save_conversation(client)
        assert _save_retrieve(client, cid).json()["bundle"]["verified_saves"][0]["matched_by"] == ["keyword"]
        monkeypatch.setattr(vectors.client, "upsert", original_upsert)
        # Explicit ID recovery repairs already verified records without promotion or corpus scan.
        client.portal.call(lambda: reindex_verified_saves(main_module.pg, vectors, owner_id="bridge-owner", memory_ids=[mid, mid]))
        # Exercise the public CLI branch with the same disposable PostgreSQL and vectors.
        import sys
        from tools import reindex

        monkeypatch.setattr(sys, "argv", ["reindex", "--owner-id", "bridge-owner", "--verified-save-id", str(mid)])
        monkeypatch.setattr(reindex, "get_settings", lambda: types.SimpleNamespace(
            pg_dsn=postgres_database, litellm_base_url="http://unused", litellm_api_key="testkey",
            qdrant_url="http://unused", qdrant_collection="synthetic-saves", embed_model="test-embed"))
        monkeypatch.setattr(reindex, "QdrantStore", lambda *args: vectors)
        client.portal.call(reindex.main)
        assert vectors.client.count(vectors.collection).count == 1
        vectors.client.delete(vectors.collection, [vectors.client.scroll(vectors.collection)[0][0].id])
        assert vectors.client.count(vectors.collection).count == 0
        # Replaying a verified save repairs a lost vector too.
        assert _bridge_post(client, _bridge_request()).status_code == 200
        assert vectors.client.count(vectors.collection).count == 1
        cid = _fresh_save_conversation(client)
        original_search = vectors.client.search
        monkeypatch.setattr(vectors.client, "search", lambda **kw: (_ for _ in ()).throw(RuntimeError("synthetic outage")))
        fallback = _save_retrieve(client, cid).json()["bundle"]
        assert fallback["verified_saves"][0]["matched_by"] == ["keyword"]
        assert fallback["recent"][0]["content"] == "Unrelated history"
        monkeypatch.setattr(vectors.client, "search", original_search)
        # Verification failure withholds candidates and preserves canonical history.
        async def fail_verification(**kwargs):
            raise RuntimeError("synthetic database verification failure")
        monkeypatch.setattr(main_module.pg, "get_verified_save_candidates", fail_verification)
        fallback = _save_retrieve(client, cid).json()["bundle"]
        assert fallback["verified_saves"] == [] and fallback["recent"]
    toronto = make_conninfo(postgres_database, options="-c timezone=America/Toronto")
    with _bridge_client(monkeypatch, toronto) as client:
        monkeypatch.setattr(main_module, "qdrant", vectors)
        response = _save_retrieve(client, cid)
        assert response.status_code == 200
        assert len(response.json()["bundle"]["verified_saves"]) == 1


def test_verified_saves_recheck_after_discovery_withdrawal(monkeypatch, postgres_database):
    vectors, _ = _save_vectors()
    with _bridge_client(monkeypatch, postgres_database) as client:
        monkeypatch.setattr(main_module, "qdrant", vectors)
        mid = _bridge_post(client, _bridge_request()).json()["memory"]["memory_id"]
        cid = _fresh_save_conversation(client)
        original = main_module.pg.get_verified_save_candidates

        async def withdraw_after_keyword(**kwargs):
            rows = await original(**kwargs)
            if kwargs.get("query") is not None:
                with psycopg.connect(postgres_database) as conn:
                    conn.execute("UPDATE memory_items SET status = 'retracted' WHERE id = %s", (mid,))
            return rows

        monkeypatch.setattr(main_module.pg, "get_verified_save_candidates", withdraw_after_keyword)
        response = _save_retrieve(client, cid)
        assert response.status_code == 200
        assert response.json()["bundle"]["verified_saves"] == []
        assert response.json()["bundle"]["recent"]


@pytest.mark.parametrize("query,query_vector,min_score,matched_by", [
    ("municipal parking permits", [-1.0, 0.0, 0.0], 0.25, []),
    ("telescope", [-1.0, 0.0, 0.0], 0.25, ["keyword"]),
    ("municipal parking permits", [0.6, 0.8, 0.0], 0.75, []),
    ("telescope", [0.6, 0.8, 0.0], 0.75, ["keyword"]),
    ("Maintain optical equipment before dawn", [1.0, 0.0, 0.0], 1.0, ["semantic"]),
    ("Maintain optical equipment before dawn", [0.6, 0.8, 0.0], 0.25, ["semantic"]),
])
def test_verified_save_semantic_threshold_http(
    monkeypatch, postgres_database, query, query_vector, min_score, matched_by,
):
    vectors, embedder = _save_vectors()
    with _bridge_client(monkeypatch, postgres_database) as client:
        monkeypatch.setattr(main_module, "qdrant", vectors)
        saved = _bridge_post(client, _bridge_request())
        assert saved.status_code == 200
        memory = saved.json()["memory"]
        cid = _fresh_save_conversation(client)

        async def controlled_query(model, texts):
            embedder.calls.append((model, texts))
            assert texts == [query]
            return [query_vector]

        monkeypatch.setattr(embedder, "embed_texts", controlled_query)
        before = len(embedder.calls)
        response = _save_retrieve(client, cid, query, retrieval={
            "scope": "owner", "k": 2, "min_score": min_score,
        })
        assert response.status_code == 200
        bundle = response.json()["bundle"]
        assert len(embedder.calls) == before + 1
        assert bundle["recent"][0]["content"] == "Unrelated history"
        assert bundle["semantic"] == [] and bundle["artifact_refs"] == []
        candidates = bundle["verified_saves"]
        if not matched_by:
            assert candidates == []
        else:
            assert len(candidates) == 1
            candidate = candidates[0]
            assert candidate["memory_id"] == memory["memory_id"]
            assert candidate["summary"] == memory["summary"]
            assert candidate["source_refs"] == memory["source_refs"]
            assert candidate["matched_by"] == matched_by
            if matched_by == ["keyword"]:
                assert candidate["semantic_score"] is None
            else:
                assert candidate["semantic_score"] == pytest.approx(query_vector[0])
                assert candidate["semantic_score"] >= min_score


def test_recent_only_http_matches_canonical_window_without_search(monkeypatch, postgres_database):
    from functools import partial
    from unittest.mock import AsyncMock

    vectors, embedder = _save_vectors()
    with _bridge_client(monkeypatch, postgres_database) as client:
        config = main_module.settings
        config.retrieval_k, config.recent_turns, config.enable_trace_storage = 8, 3, True
        monkeypatch.setattr(main_module, "qdrant", vectors)
        saved = _bridge_post(client, _bridge_request()).json()["memory"]
        cid = client.portal.call(main_module.pg.create_conversation, "bridge-owner", "current-client")
        other = client.portal.call(main_module.pg.create_conversation, "bridge-owner", "other-client")
        empty = client.portal.call(main_module.pg.create_conversation, "bridge-owner", "empty-client")
        mids = []
        for index, (role, content, speaker) in enumerate([
            ("user", "EARLIER_CANARY telescope", None),
            ("assistant", "Older answer", "bridge-owner:data:1"),
            ("user", "Could you explain that?", None),
            ("assistant", "Current Data answer", "bridge-owner:data:1"),
            ("assistant", "Current Mavis answer", "bridge-owner:mavis:2"),
        ]):
            mid = client.portal.call(partial(
                main_module.pg.add_message, cid, "bridge-owner", role, content,
                metadata={"speaker_profile_ref": speaker, "private_extra": "PRIVATE_CANARY"},
                policy_metadata={"memory_domains": ["technical"], "sensitivity": "low"},
            ))
            mids.append(mid)
            with psycopg.connect(postgres_database) as conn:
                conn.execute("UPDATE messages SET created_at = '2026-01-01'::timestamptz + %s * interval '1 second' WHERE id = %s",
                             (index, mid))
        client.portal.call(main_module.pg.add_message, other, "bridge-owner", "user", "OTHER_THREAD_CANARY")
        aid = uuid4()
        with psycopg.connect(postgres_database) as conn:
            conn.execute("""INSERT INTO artifacts (id, owner_id, conversation_id, mime, size, object_uri, filename)
                            VALUES (%s, 'bridge-owner', %s, 'text/plain', 1, 'synthetic://fixture', 'ARTIFACT_CANARY')""",
                         (aid, cid))
        # Index an earlier message: normal explicit owner search must still find it.
        client.portal.call(partial(vectors.upsert_message_vector, message_id=mids[0], conversation_id=cid,
                                  owner_id="bridge-owner", role="user", content="EARLIER_CANARY telescope",
                                  client_id="current-client"))
        baseline = _save_retrieve(client, cid).json()["bundle"]["recent"]
        for mode in ("augmented", "raw", "compare"):
            result = _save_retrieve(client, cid, mode=mode)
            assert result.status_code == 200, result.text
            bundle = result.json()["bundle"]
            assert str(mids[0]) in {row["message_id"] for row in bundle["semantic"]}
            assert bool(bundle["verified_saves"]) is (mode != "raw")

        forbidden = []
        for target, names in (
            (vectors, ("embed_query", "search", "search_artifact_chunks", "search_verified_saves")),
            (main_module.pg, ("get_verified_save_candidates", "get_message_snippets_by_ids",
                              "get_derived_text_snippets_by_ids", "get_conversation_messages")),
        ):
            for name in names:
                fake = AsyncMock(side_effect=RuntimeError("synthetic unavailable search"))
                monkeypatch.setattr(target, name, fake)
                forbidden.append(fake)
        before = len(embedder.calls)
        response = _save_retrieve(client, cid, "Search earlier telescope saves", mode="recent_only",
                                  retrieval={"scope": "conversation", "k": 1})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["bundle"]["recent"] == baseline
        assert [row["message_id"] for row in baseline] == [str(mid) for mid in mids[-3:]]
        assert [row["speaker_profile_ref"] for row in baseline] == [None, "bridge-owner:data:1", "bridge-owner:mavis:2"]
        assert all(row["policy_metadata"]["memory_domains"] == ["technical"] for row in baseline)
        assert body["bundle"]["semantic"] == body["bundle"]["verified_saves"] == body["bundle"]["artifact_refs"] == []
        trace = client.portal.call(main_module.pg.get_trace_by_request_id, "retrieve-saves")
        for canary in ("EARLIER_CANARY", "OTHER_THREAD_CANARY", "ARTIFACT_CANARY", "PRIVATE_CANARY", saved["summary"]):
            assert canary not in response.text
            assert canary not in str(trace)
        assert len(embedder.calls) == before
        empty_result = _save_retrieve(client, empty, mode="recent_only", retrieval={"scope": "conversation"})
        assert empty_result.status_code == 200
        assert empty_result.json()["bundle"]["recent"] == []
        for fake in forbidden:
            fake.assert_not_called()
    vectors.client.close()


def test_recent_only_postgres_policy_before_limit_and_publication(monkeypatch, postgres_database):
    from psycopg.types.json import Jsonb
    from test_retrieve_bundle_mvp import _mandatory_policy, _record_policy

    with _bridge_client(monkeypatch, postgres_database) as client:
        config = main_module.settings
        config.retrieval_k, config.recent_turns = 8, 2
        cid = client.portal.call(main_module.pg.create_conversation, "bridge-owner", "policy-client")
        wid = uuid4()
        with psycopg.connect(postgres_database) as conn:
            conn.execute("""INSERT INTO work_items (work_id, owner_id, conversation_id, request_id, surface)
                            VALUES (%s, 'bridge-owner', %s, 'unpublished', 'test')""", (wid, cid))
            cases = [
                ("eligible-one", "bridge-owner", _record_policy(entity_ids=["friend"]), None),
                ("eligible-two", "bridge-owner", _record_policy(entity_ids=["friend"]), None),
                ("BLOCKED_DOMAIN", "bridge-owner", _record_policy(domains=["finance"], entity_ids=["friend"]), None),
                ("MISSING_POLICY", "bridge-owner", None, None),
                ("RESTRICTED", "bridge-owner", _record_policy(sensitivity="restricted", entity_ids=["friend"]), None),
                ("WRONG_RELATIONSHIP", "bridge-owner", _record_policy(entity_ids=["stranger"]), None),
                ("FOREIGN_OWNER", "foreign-owner", _record_policy(entity_ids=["friend"]), None),
                ("UNPUBLISHED", "bridge-owner", _record_policy(entity_ids=["friend"]), wid),
            ]
            for index, (text, owner, policy, work) in enumerate(cases):
                conn.execute("""INSERT INTO messages (conversation_id, owner_id, role, content, policy_metadata, work_id, created_at)
                                VALUES (%s, %s, 'assistant', %s, %s, %s, '2026-01-01'::timestamptz + %s * interval '1 second')""",
                             (cid, owner, text, Jsonb(policy) if policy else None, work, index))
        policy = _mandatory_policy(blocked=["finance"], relationship={
            "applied": True, "entity_ids": ["friend"], "relationship_ids": [], "relationship_scopes": [],
        })
        response = _save_retrieve(client, cid, mode="recent_only", retrieval={"scope": "conversation"},
                                  containment_policy=policy)
        assert response.status_code == 200, response.text
        assert [row["content"] for row in response.json()["bundle"]["recent"]] == ["eligible-one", "eligible-two"]
        for text, _, _, _ in cases[2:]:
            assert text not in response.text
        denied = _save_retrieve(client, cid, mode="recent_only", retrieval={"scope": "conversation"},
                                containment_policy=_mandatory_policy(domains=[]))
        assert denied.status_code == 200 and denied.json()["bundle"]["recent"] == []


def _conversation_request(client, *, cid=None, request_id=None, summary="Clean the telescope every Tuesday"):
    cid = cid or client.portal.call(main_module.pg.create_conversation, "bridge-owner", "synthetic-chat")
    confirmation_text = "Yes, save that exact fact."
    mid = client.portal.call(main_module.pg.add_message, cid, "bridge-owner", "user", confirmation_text)
    return {
        "request_id": request_id or f"conversationmemory-{uuid4()}",
        "owner_id": "bridge-owner", "memory_type": "core", "summary": summary,
        "source_refs": [{"ref_type": "message", "ref_id": str(mid), "support_kind": "explicit_user_confirmation"}],
        "conversational_save": {
            "conversation_id": str(cid), "confirmation_message_id": str(mid),
            "confirmation_text": confirmation_text, "approved_summary": summary,
            "proposal_id": str(uuid4()), "proposal_revision": 1,
            "confirmed": True, "action_permitted": True,
        },
    }


def _conversation_post(client, payload):
    return client.post("/v1/internal/memory/promote", json=payload,
                       headers={"X-API-Key": "testkey", "X-Request-ID": payload["request_id"]})


def _conversation_proof(client, payload, **params):
    return client.get(f"/v1/internal/memory/conversational-saves/{payload['request_id']}",
                      params={"owner_id": payload["owner_id"], **params}, headers={"X-API-Key": "testkey"})


def test_conversation_save_lost_reply_recovers_committed_proof_without_write(monkeypatch, postgres_database):
    with _bridge_client(monkeypatch, postgres_database) as client:
        payload = _conversation_request(client)
        import httpx

        def lose_successful_reply(response):
            assert response.status_code == 200
            raise httpx.ReadError("synthetic lost reply", request=response.request)

        client.event_hooks["response"] = [lose_successful_reply]
        with pytest.raises(httpx.ReadError, match="synthetic lost reply"):
            _conversation_post(client, payload)
        client.event_hooks["response"] = []
        with psycopg.connect(postgres_database) as conn:
            before = conn.execute("SELECT id, memory_id, reason_json FROM memory_events ORDER BY id").fetchall()
            promoted = [r[2]["conversation_save"] for r in before if "conversation_save" in r[2]]
            assert len(promoted) == 1
            assert payload["summary"] not in str(before)
            assert payload["conversational_save"]["confirmation_text"] not in str(before)
        recovered = _conversation_proof(client, payload)
        assert recovered.status_code == 200, recovered.text
        proof = recovered.json()
        assert proof == {**promoted[0], "summary": payload["summary"], "memory_type": payload["memory_type"]}
        assert proof["request_id"] == payload["request_id"]
        assert proof["summary"] == payload["summary"]
        assert all(str(row[1]) == proof["memory_id"] for row in before)
        assert proof["proposal_id"] == payload["conversational_save"]["proposal_id"]
        assert proof["proposal_revision"] == 1
        assert proof["version_digest"] == promoted[0]["version_digest"]
        assert "confirmation_text" not in proof
        # Reopening with a different session timezone leaves the same event/version intact.
        from psycopg.conninfo import make_conninfo
        with psycopg.connect(make_conninfo(postgres_database, options="-c timezone=America/Toronto")) as conn:
            row = conn.execute("""SELECT id, owner_id, memory_type, summary, source_refs_json, source_ref_hash,
                scores_json, promotion_state, status, supersedes_memory_id, superseded_by_memory_id,
                last_reinforced_at, expires_at, derivation_version, confidence, explanation_json,
                generation_trace_id, created_at, updated_at FROM memory_items WHERE id = %s""", (proof["memory_id"],)).fetchone()
            from services.memory_items import current_save_evidence
            reason = next(r[2] for r in before if "conversation_save" in r[2])
            assert current_save_evidence(main_module.pg._memory_item_from_row(row), reason) == promoted[0]
        assert _conversation_proof(client, payload, owner_id="other-owner").status_code == 404
        assert _conversation_proof(client, {**payload, "request_id": "conversationmemory-unknown"}).status_code == 404
        with psycopg.connect(postgres_database) as conn:
            assert conn.execute("SELECT id, memory_id, reason_json FROM memory_events ORDER BY id").fetchall() == before


@pytest.mark.parametrize("invalid", ["assistant", "tool", "wrong_message_owner", "wrong_thread_owner", "wrong_thread", "missing", "changed_text"])
def test_conversation_save_requires_canonical_owner_user_confirmation(monkeypatch, postgres_database, invalid):
    with _bridge_client(monkeypatch, postgres_database) as client:
        payload = _conversation_request(client)
        report = payload["conversational_save"]
        with psycopg.connect(postgres_database) as conn:
            persisted = conn.execute("SELECT role, owner_id, conversation_id, content FROM messages WHERE id = %s",
                                     (report["confirmation_message_id"],)).fetchone()
            assert persisted == ("user", payload["owner_id"], UUID(report["conversation_id"]), report["confirmation_text"])
            if invalid in {"assistant", "tool"}:
                conn.execute("UPDATE messages SET role = %s WHERE id = %s", (invalid, report["confirmation_message_id"]))
            elif invalid == "wrong_message_owner":
                conn.execute("UPDATE messages SET owner_id = 'other-owner' WHERE id = %s", (report["confirmation_message_id"],))
            elif invalid == "wrong_thread_owner":
                conn.execute("UPDATE conversations SET owner_id = 'other-owner' WHERE id = %s", (report["conversation_id"],))
            elif invalid == "wrong_thread":
                report["conversation_id"] = str(uuid4())
            elif invalid == "missing":
                report["confirmation_message_id"] = str(uuid4())
                payload["source_refs"][0]["ref_id"] = report["confirmation_message_id"]
            else:
                report["confirmation_text"] = "private-sentinel"
        rejected = _conversation_post(client, payload)
        assert rejected.status_code == 409 and "private-sentinel" not in rejected.text
        assert _conversation_proof(client, payload).status_code == 404
        with psycopg.connect(postgres_database) as conn:
            assert conn.execute("SELECT count(*) FROM memory_items").fetchone()[0] == 0
            assert conn.execute("SELECT count(*) FROM memory_events").fetchone()[0] == 0


def test_conversation_save_concurrent_duplicates_conflicts_and_two_confirmations(monkeypatch, postgres_database):
    import copy
    from concurrent.futures import ThreadPoolExecutor

    with _bridge_client(monkeypatch, postgres_database) as client:
        payload = _conversation_request(client)
        with ThreadPoolExecutor(max_workers=4) as executor:
            replies = list(executor.map(lambda _: _conversation_post(client, payload), range(4)))
        assert [r.status_code for r in replies] == [200] * 4
        assert sum(r.json()["created"] for r in replies) == 1
        assert len({r.json()["proof"]["memory_id"] for r in replies}) == 1
        assert all(r.json()["proof"] == replies[0].json()["proof"] for r in replies)
        second = _conversation_request(client, cid=UUID(payload["conversational_save"]["conversation_id"]),
                                       summary="Store the spare lens in the blue cupboard")
        assert _conversation_post(client, second).status_code == 200
        variants = []
        for field, value in (("proposal_revision", 2), ("proposal_id", "different-proposal")):
            changed = copy.deepcopy(payload)
            changed["conversational_save"][field] = value
            variants.append(changed)
        changed = copy.deepcopy(payload)
        changed["summary"] = changed["conversational_save"]["approved_summary"] = "Clean the telescope every Wednesday"
        variants.append(changed)
        variants.append({**second, "request_id": payload["request_id"]})
        variants.append({**payload, "request_id": "conversationmemory-new-request"})
        changed = _conversation_request(client)
        changed["conversational_save"]["proposal_id"] = payload["conversational_save"]["proposal_id"]
        changed["conversational_save"]["proposal_revision"] = 2
        variants.append(changed)
        for changed in variants:
            result = _conversation_post(client, changed)
            assert result.status_code == 409 and "proof" not in result.json()
        # Two first deliveries with the same stable request but conflicting facts: one winner.
        first = _conversation_request(client)
        conflicting = copy.deepcopy(first)
        conflicting["summary"] = conflicting["conversational_save"]["approved_summary"] = "Clean the telescope every Friday"
        with ThreadPoolExecutor(max_workers=2) as executor:
            replies = list(executor.map(lambda p: _conversation_post(client, p), (first, conflicting)))
        assert sorted(r.status_code for r in replies) == [200, 409]
        with psycopg.connect(postgres_database) as conn:
            assert conn.execute("SELECT count(*) FROM memory_items").fetchone()[0] == 3
            assert conn.execute("SELECT count(*) FROM memory_events WHERE reason_json ? 'conversation_save'").fetchone()[0] == 3
            assert conn.execute("SELECT count(*) FROM memory_events WHERE reason_json ? 'bridge_save'").fetchone()[0] == 0
            assert conn.execute("SELECT count(*) FROM memory_events").fetchone()[0] == 6


@pytest.mark.parametrize("mutation", ["summary", "scores", "expires", "retracted", "stale", "demoted", "superseded", "proof"])
def test_conversation_save_replay_and_readback_withhold_ineligible_versions(monkeypatch, postgres_database, mutation):
    from functools import partial

    with _bridge_client(monkeypatch, postgres_database) as client:
        payload = _conversation_request(client)
        saved = _conversation_post(client, payload).json()
        mid = saved["memory"]["memory_id"]
        with psycopg.connect(postgres_database) as conn:
            if mutation == "summary":
                conn.execute("UPDATE memory_items SET summary = 'different fact' WHERE id = %s", (mid,))
            elif mutation == "scores":
                conn.execute("UPDATE memory_items SET scores_json = '{\"restricted\":true}' WHERE id = %s", (mid,))
            elif mutation == "expires":
                conn.execute("UPDATE memory_items SET expires_at = now() - interval '1 day' WHERE id = %s", (mid,))
            elif mutation in {"retracted", "stale"}:
                conn.execute("UPDATE memory_items SET status = %s WHERE id = %s", (mutation, mid))
            elif mutation == "demoted":
                conn.execute("UPDATE memory_items SET promotion_state = 'decayed' WHERE id = %s", (mid,))
            elif mutation == "superseded":
                conn.execute("UPDATE memory_items SET superseded_by_memory_id = id WHERE id = %s", (mid,))
            else:
                conn.execute("UPDATE memory_events SET reason_json = jsonb_set(reason_json, '{conversation_save,version_digest}', '\"invalid\"') WHERE memory_id = %s AND reason_json ? 'conversation_save'", (mid,))
            before = conn.execute("SELECT id, summary, status, updated_at FROM memory_items").fetchall()
        assert _conversation_post(client, payload).status_code == 409
        assert _conversation_proof(client, payload).status_code == 409
        rows = client.portal.call(partial(main_module.pg.get_verified_save_candidates,
                                         owner_id=payload["owner_id"], memory_ids=[UUID(mid)]))
        assert rows == []
        with psycopg.connect(postgres_database) as conn:
            assert conn.execute("SELECT id, summary, status, updated_at FROM memory_items").fetchall() == before
            assert conn.execute("SELECT count(*) FROM memory_events").fetchone()[0] == 2


def test_conversation_save_event_rollback_and_unavailable_recovery(monkeypatch, postgres_database, caplog):
    with _bridge_client(monkeypatch, postgres_database) as client:
        payload = _conversation_request(client)
        with psycopg.connect(postgres_database) as conn:
            conn.execute("""CREATE FUNCTION fail_conversation_event() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN IF NEW.reason_json ? 'conversation_save' THEN RAISE EXCEPTION 'private-sentinel';
                END IF; RETURN NEW; END $$""")
            conn.execute("CREATE TRIGGER fail_conversation_event BEFORE INSERT ON memory_events FOR EACH ROW EXECUTE FUNCTION fail_conversation_event()")
        result = _conversation_post(client, payload)
        assert result.status_code == 503 and "private-sentinel" not in result.text
        assert _conversation_proof(client, payload).status_code == 404
        with psycopg.connect(postgres_database) as conn:
            assert conn.execute("SELECT count(*) FROM memory_items").fetchone()[0] == 0
            assert conn.execute("SELECT count(*) FROM memory_events").fetchone()[0] == 0
            conn.execute("DROP TRIGGER fail_conversation_event ON memory_events")
        assert _conversation_post(client, payload).status_code == 200
        async def fail_read(**kwargs):
            raise RuntimeError("private-sentinel")
        monkeypatch.setattr(main_module.pg, "get_conversational_save_proof", fail_read)
        response = _conversation_proof(client, payload)
        assert response.status_code == 503 and "proof" not in response.json()
        assert "private-sentinel" not in response.text
    assert "private-sentinel" not in caplog.text


def test_conversation_save_retrieval_excludes_history_controls_and_rechecks_vectors(monkeypatch, postgres_database):
    vectors, embedder = _save_vectors()
    with _bridge_client(monkeypatch, postgres_database) as client:
        monkeypatch.setattr(main_module, "qdrant", vectors)
        saved_request = _conversation_request(client)
        saved = _conversation_post(client, saved_request).json()
        proof = saved["proof"]
        cid = _fresh_save_conversation(client)
        # The unsaved and rejected facts remain in canonical history.
        unsaved_fact = "The observatory password is synthetic canary alpha"
        rejected_fact = "The instrument nickname is synthetic canary beta"
        client.portal.call(main_module.pg.add_message, UUID(saved_request["conversational_save"]["conversation_id"]),
                           "bridge-owner", "user", unsaved_fact)
        rejected = _conversation_request(client, summary=rejected_fact)
        rejected["conversational_save"]["confirmation_text"] = "This differs from the persisted confirmation"
        client.portal.call(main_module.pg.add_message, UUID(rejected["conversational_save"]["conversation_id"]),
                           "bridge-owner", "user", rejected_fact)
        assert _conversation_post(client, rejected).status_code == 409
        for query, path in (("telescope", "keyword"), ("optical equipment weekly care", "semantic")):
            response = _save_retrieve(client, cid, query)
            assert response.status_code == 200
            bundle = response.json()["bundle"]
            rows = bundle["verified_saves"]
            assert len(rows) == 1 and path in rows[0]["matched_by"]
            assert rows[0]["memory_id"] == proof["memory_id"]
            assert rows[0]["version_digest"] == proof["version_digest"]
            assert rows[0]["source_refs"] == saved["memory"]["source_refs"]
            assert rows[0]["summary"] == saved_request["summary"]
            assert bundle["semantic"] == []
            assert all(r.get("text") not in (saved_request["summary"], unsaved_fact, rejected_fact)
                       for r in bundle["recent"])
        assert all(unsaved_fact not in texts and rejected_fact not in texts for _, texts in embedder.calls)
        original_embed = embedder.embed_texts
        async def control_vectors(model, texts):
            if any("synthetic canary" in text for text in texts):
                return [[-1.0, 0.0, 0.0] for _ in texts]
            return await original_embed(model, texts)
        monkeypatch.setattr(embedder, "embed_texts", control_vectors)
        for control in (unsaved_fact, rejected_fact):
            assert _save_retrieve(client, cid, control).json()["bundle"]["verified_saves"] == []
        embedder.fail = True
        assert _save_retrieve(client, cid, "telescope").json()["bundle"]["verified_saves"][0]["matched_by"] == ["keyword"]
        assert _conversation_proof(client, saved_request).json() == proof
        missed_index = _conversation_request(client, summary="Maintain the observatory dome hinges on Sunday")
        missed_save = _conversation_post(client, missed_index)
        assert missed_save.status_code == 200
        assert _conversation_proof(client, missed_index).json() == missed_save.json()["proof"]
        assert _save_retrieve(client, cid, "hinges").json()["bundle"]["verified_saves"][0]["matched_by"] == ["keyword"]
        # Stale vectors cannot certify a modified item, even at a high score.
        with psycopg.connect(postgres_database) as conn:
            conn.execute("UPDATE memory_items SET summary = 'changed telescope fact' WHERE id = %s", (proof["memory_id"],))
        embedder.fail = False
        assert _save_retrieve(client, cid, "telescope").json()["bundle"]["verified_saves"] == []
        assert _save_retrieve(client, cid, "optical equipment weekly care").json()["bundle"]["verified_saves"] == []
        assert _conversation_proof(client, saved_request).status_code == 409
    vectors.client.close()


def test_conversation_save_copied_proof_and_event_writers_cannot_mint_origin(monkeypatch, postgres_database):
    from functools import partial
    from services.memory_items import source_ref_hash

    with _bridge_client(monkeypatch, postgres_database) as client:
        genuine = _conversation_request(client)
        proof = _conversation_post(client, genuine).json()["proof"]
        payload = _conversation_request(client)
        ordinary = {k: v for k, v in payload.items() if k != "conversational_save"}
        ordinary["request_id"] = "ordinary-copy"
        ordinary["explanation"] = {"conversation_save": proof, "explicit_user_request": True}
        copied = _conversation_post(client, ordinary)
        assert copied.status_code == 200 and copied.json()["proof"] is None
        mid = copied.json()["memory"]["memory_id"]
        for event_type in ("promoted", "reinforced"):
            client.portal.call(partial(main_module.pg.append_memory_lifecycle_event,
                memory_id=UUID(mid), owner_id="bridge-owner", event_type=event_type,
                reason_json={"request_id": payload["request_id"], "conversation_save": proof}))
        client.portal.call(partial(main_module.pg.record_memory_decision,
            owner_id="bridge-owner", memory_type="core", summary=payload["summary"],
            source_refs_json=payload["source_refs"], source_ref_hash="decision-copy",
            scores_json={}, promotion_state="promoted", status="active", explanation_json={},
            request_id=payload["request_id"], event_type="promoted", reason_json={"conversation_save": proof}))
        client.portal.call(partial(main_module.pg.reinforce_memory_item,
            memory_id=UUID(mid), owner_id="bridge-owner", scores_json={},
            request_id="copy-reinforce", reason_json={"conversation_save": proof}))
        client.portal.call(partial(main_module.pg.decay_memory_item,
            memory_id=UUID(mid), owner_id="bridge-owner", decay_factor=0.1, demote=False,
            request_id="copy-decay", reason_json={"conversation_save": proof}))
        assert _conversation_proof(client, payload).status_code == 404
        assert _conversation_post(client, payload).status_code == 409
        with psycopg.connect(postgres_database) as conn:
            assert conn.execute("SELECT count(*) FROM memory_events WHERE reason_json ? 'conversation_save'").fetchone()[0] == 1
            assert conn.execute("SELECT source_ref_hash FROM memory_items WHERE id = %s", (mid,)).fetchone()[0] == source_ref_hash(payload["source_refs"])
        rows = client.portal.call(partial(main_module.pg.get_verified_save_candidates,
                                         owner_id="bridge-owner", memory_ids=[UUID(mid)]))
        assert rows == []
