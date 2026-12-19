from __future__ import annotations

import types
from uuid import uuid4

from fastapi.testclient import TestClient
import psycopg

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
    strong, weak, foreign, schedule = uuid4(), uuid4(), uuid4(), uuid4()
    now = datetime.now(timezone.utc)
    fixtures = [
        (strong, "owner-a", "The synthetic silver lighthouse marks the harbor.", "active", "promoted", None, None),
        (weak, "owner-a", "A lighthouse marks a distant coast.", "active", "promoted", now + timedelta(days=1), None),
        (foreign, "owner-b", "Private silver lighthouse secret.", "active", "promoted", None, None),
        (schedule, "owner-a", "The fictional otter club meets on Tuesday afternoons.", "active", "promoted", None, None),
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
            post = client.post("/v1/internal/memory/search", headers={"X-API-Key": "testkey"},
                               json={"owner_id": "owner-a", "query": query})
            assert post.status_code == 200 and post.json() == {"memories": []}
            memories = response.json()["memories"]
            assert [m["memory_id"] for m in memories] == [str(strong), str(weak)]
            assert all(m["owner_id"] == "owner-a" and m["freshness_state"] == "active" for m in memories)
            assert memories[0]["confidence"] == 0.8
            assert "SECRET" not in response.text and "Private" not in response.text
            assert memories[0]["source_refs"] == [{"ref_type": "message", "ref_id": "synthetic-source", "support_kind": "direct"}]
            assert "explanation" not in memories[0] and "events" not in response.json()
        for query in ("When does the otter club meet?", "fictional otter Tuesday afternoons"):
            post = client.post("/v1/internal/memory/search", headers={"X-API-Key": "testkey"},
                               json={"owner_id": "owner-a", "query": query})
            assert post.status_code == 200 and post.json() == {"memories": []}
            assert [m["memory_id"] for m in search(query).json()["memories"]] == [str(schedule)]
        assert len(search("silver lighthouse", limit=1).json()["memories"]) == 1
        assert search("silver lighthouse", owner_id="owner-b").json()["memories"][0]["memory_id"] == str(foreign)
        assert search("silver lighthouse", owner_id="missing").json() == {"memories": []}
        for owner, query in (("missing", "silver lighthouse"), ("owner-a", "unicorn nebula"),
                             ("owner-b", "silver lighthouse")):
            post = client.post("/v1/internal/memory/search", headers={"X-API-Key": "testkey"},
                               json={"owner_id": owner, "query": query})
            assert post.status_code == 200 and post.json() == {"memories": []}
        for query in ("unicorn nebula", "'; DROP TABLE memory_items; --", "' OR 1=1; --"):
            assert search(query).json() == {"memories": []}
        for query in ("", "   ", "the and or", "!!!", "x" * 501):
            assert search(query).status_code == 422
        assert search("silver", limit=11).status_code == 422
        assert search("silver", owner_id="   ").status_code == 422

    with psycopg.connect(postgres_database) as conn:
        assert conn.execute("SELECT row_to_json(m) FROM memory_items m ORDER BY id").fetchall() == before
        assert conn.execute("SELECT count(*) FROM memory_events").fetchone() == events_before


def test_github_promotion_has_no_trusted_search_policy(monkeypatch, postgres_database):
    monkeypatch.setattr(main_module, "settings", _settings())
    monkeypatch.setattr(main_module, "qdrant", FakeQdrant())
    monkeypatch.setattr(main_module, "pg", PostgresStore(postgres_database))
    headers = {"X-API-Key": "testkey", "X-Request-ID": "github-promotion"}
    with TestClient(main_module.app) as client:
        promoted = client.post("/v1/internal/memory/promote", headers=headers, json={
            "request_id": "github-promotion", "owner_id": "owner-a", "memory_type": "task",
            "summary": "Synthetic otter club meets Tuesday",
            "source_refs": [{"ref_type": "github_issue", "ref_id": "example/1",
                             "metadata": {"policy_metadata": {"memory_domains": ["personal"],
                                                              "sensitivity": "low"}}}],
        })
        assert promoted.status_code == 200
        params = {"owner_id": "owner-a", "query": "otter club"}
        get = client.get("/v1/internal/memory/search", headers=headers, params=params)
        assert [m["memory_id"] for m in get.json()["memories"]] == [promoted.json()["memory"]["memory_id"]]
        post = client.post("/v1/internal/memory/search", headers=headers, json=params)
        assert post.status_code == 200 and post.json() == {"memories": []}
        assert client.post("/v1/internal/memory/search", headers=headers,
                           json={**params, "owner_id": "owner-b"}).json() == {"memories": []}


def test_verified_bridge_policy_switch_and_replay(monkeypatch, postgres_database):
    monkeypatch.setattr(main_module, "settings", types.SimpleNamespace(
        memory_api_key="testkey", memory_bridge_key="b" * 48, memory_bridge_owner_id="owner-a",
        require_request_id=True, enforce_request_id_header_body_match=True))
    monkeypatch.setattr(main_module, "qdrant", FakeQdrant())
    store = PostgresStore(postgres_database)
    monkeypatch.setattr(main_module, "pg", store)
    headers = {"X-API-Key": "testkey", "X-Request-ID": "githubmemory-123", "X-BMS-Memory-Bridge-Key": "b" * 48}
    read_headers = {"X-API-Key": "testkey"}
    payload = {"request_id": "githubmemory-123", "owner_id": "owner-a", "memory_type": "core",
               "summary": "Polish the astrolabe every Thursday",
               "source_refs": [{"ref_type": "github_issue", "ref_id": "danielnguyen/test-repo#7", "support_kind": "explicit_user_request"}],
               "explanation": {"source": "github_memory_ingest", "explicit_user_request": True}, "reinforce": False}
    with TestClient(main_module.app) as client:
        _promote(client, request_id="legacy", owner_id="owner-a", ref_id="legacy-only")
        promoted = client.post("/v1/internal/memory/promote", headers=headers, json=payload)
        assert promoted.status_code == 200, promoted.text
        mid = promoted.json()["memory"]["memory_id"]
        params = {"owner_id": "owner-a", "query": "astrolabe Thursday"}
        post = client.post("/v1/internal/memory/search", headers=read_headers, json=params)
        assert post.status_code == 200
        assert [item["memory_id"] for item in post.json()["memories"]] == [mid]
        assert post.json()["memories"][0]["policy_metadata"] == {"state": "unclassified"}
        get = client.get("/v1/internal/memory/search", headers=read_headers, params=params).json()["memories"]
        assert [{k: v for k, v in item.items() if k != "policy_metadata"}
                for item in post.json()["memories"]] == get
        assert client.post("/v1/internal/memory/search", headers=read_headers, json={"owner_id": "owner-a", "query": "legacy-only"}).json() == {"memories": []}
        assert client.post("/v1/internal/memory/search", headers=read_headers, json={**params, "owner_id": "owner-b"}).json() == {"memories": []}
        with psycopg.connect(postgres_database) as conn:
            row = conn.execute("SELECT item_updated_at FROM memory_bridge_admissions WHERE memory_id = %s", (mid,)).fetchone()
        from functools import partial
        assert client.portal.call(partial(store.restrict_bridge_memory, memory_id=mid, owner_id="owner-a", item_updated_at=row[0]))
        assert client.post("/v1/internal/memory/search", headers=read_headers, json=params).json() == {"memories": []}
        assert client.post("/v1/internal/memory/promote", headers=headers, json=payload).status_code == 200
        assert client.post("/v1/internal/memory/search", headers=read_headers, json=params).json() == {"memories": []}
        assert client.get("/v1/internal/memory/search", headers=read_headers, params=params).json()["memories"][0]["summary"] == payload["summary"]
