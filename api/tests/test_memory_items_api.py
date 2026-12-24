import json
import os
import types
import uuid

from fastapi.testclient import TestClient

os.environ.setdefault("MEMORY_API_KEY", "testkey")
os.environ.setdefault("PG_DSN", "postgresql://user:pass@localhost:5432/test")
os.environ.setdefault("QDRANT_URL", "http://localhost:6333")
os.environ.setdefault("LITELLM_BASE_URL", "http://localhost:4000")

import main as main_module
from services.derivation_versions import MEMORY_ITEM_DERIVATION_VERSION


class FakePG:
    def __init__(self):
        self.promote_calls = []
        self.reinforce_calls = []
        self.transition_calls = []
        self.decay_calls = []
        self.decision_calls = []
        self.debug_payload = None

    async def open(self):
        return None

    async def close(self):
        return None

    async def promote_memory_item(self, **kwargs):
        self.promote_calls.append(kwargs)
        now = "2026-01-01T00:00:00+00:00"
        memory_id = str(uuid.uuid4())
        return {
            "memory": {
                "memory_id": memory_id,
                "owner_id": kwargs["owner_id"],
                "memory_type": kwargs["memory_type"],
                "summary": kwargs["summary"],
                "source_refs_json": kwargs["source_refs_json"],
                "source_ref_hash": kwargs["source_ref_hash"],
                "scores_json": kwargs["scores_json"],
                "promotion_state": "promoted",
                "status": "active",
                "supersedes_memory_id": str(kwargs["supersedes_memory_id"])
                if kwargs["supersedes_memory_id"]
                else None,
                "superseded_by_memory_id": None,
                "last_reinforced_at": now if kwargs["reinforce"] else None,
                "expires_at": kwargs["expires_at"],
                "derivation_version": kwargs.get("derivation_version", MEMORY_ITEM_DERIVATION_VERSION),
                "confidence": kwargs["confidence"],
                "explanation_json": kwargs["explanation_json"],
                "generation_trace_id": kwargs["generation_trace_id"],
                "created_at": now,
                "updated_at": now,
            },
            "created": False,
            "updated": True,
            "reinforced": kwargs["reinforce"],
            "superseded": bool(kwargs["supersedes_memory_id"]),
            "events_appended": ["updated", "reinforced"] if kwargs["reinforce"] else ["updated"],
        }

    async def reinforce_memory_item(self, **kwargs):
        self.reinforce_calls.append(kwargs)
        now = "2026-01-01T00:00:00+00:00"
        scores = {**kwargs["scores_json"]}
        scores.setdefault("salience_score", 0.6)
        return {
            "memory_id": str(kwargs["memory_id"]),
            "owner_id": kwargs["owner_id"],
            "memory_type": "core",
            "summary": "remember concise answers",
            "source_refs_json": [{"ref_type": "message", "ref_id": "m-1", "support_kind": "direct"}],
            "source_ref_hash": "hash",
            "scores_json": scores,
            "promotion_state": "promoted",
            "status": "active",
            "supersedes_memory_id": None,
            "superseded_by_memory_id": None,
            "last_reinforced_at": now,
            "expires_at": None,
            "derivation_version": MEMORY_ITEM_DERIVATION_VERSION,
            "confidence": None,
            "explanation_json": {},
            "generation_trace_id": None,
            "created_at": now,
            "updated_at": now,
        }

    async def decay_memory_item(self, **kwargs):
        self.decay_calls.append(kwargs)
        now = "2026-01-01T00:00:02+00:00"
        return {
            "memory_id": str(kwargs["memory_id"]),
            "owner_id": kwargs["owner_id"],
            "memory_type": "core",
            "summary": "remember concise answers",
            "source_refs_json": [{"ref_type": "message", "ref_id": "m-1", "support_kind": "direct"}],
            "source_ref_hash": "hash",
            "scores_json": {"salience_score": 0.3, "last_decay_factor": kwargs["decay_factor"]},
            "promotion_state": "decayed" if kwargs["demote"] else "promoted",
            "status": "forgotten_or_demoted" if kwargs["demote"] else "stale",
            "supersedes_memory_id": None,
            "superseded_by_memory_id": None,
            "last_reinforced_at": None,
            "expires_at": None,
            "derivation_version": MEMORY_ITEM_DERIVATION_VERSION,
            "confidence": None,
            "explanation_json": {},
            "generation_trace_id": None,
            "created_at": now,
            "updated_at": now,
        }

    async def record_memory_decision(self, **kwargs):
        self.decision_calls.append(kwargs)
        now = "2026-01-01T00:00:03+00:00"
        memory_id = str(uuid.uuid4())
        return {
            "memory": {
                "memory_id": memory_id,
                "owner_id": kwargs["owner_id"],
                "memory_type": kwargs["memory_type"],
                "summary": kwargs["summary"],
                "source_refs_json": kwargs["source_refs_json"],
                "source_ref_hash": kwargs["source_ref_hash"],
                "scores_json": kwargs["scores_json"],
                "promotion_state": kwargs["promotion_state"],
                "status": kwargs["status"],
                "supersedes_memory_id": None,
                "superseded_by_memory_id": None,
                "last_reinforced_at": None,
                "expires_at": None,
                "derivation_version": MEMORY_ITEM_DERIVATION_VERSION,
                "confidence": None,
                "explanation_json": kwargs["explanation_json"],
                "generation_trace_id": None,
                "created_at": now,
                "updated_at": now,
            },
            "events": [
                {
                    "event_id": str(uuid.uuid4()),
                    "memory_id": memory_id,
                    "owner_id": kwargs["owner_id"],
                    "event_type": kwargs["event_type"],
                    "reason_json": {**kwargs["reason_json"], "request_id": kwargs["request_id"]},
                    "created_at": now,
                }
            ],
        }

    async def transition_memory_item(self, **kwargs):
        self.transition_calls.append(kwargs)
        now = "2026-01-01T00:00:01+00:00"
        return {
            "memory": {
                "memory_id": str(kwargs["memory_id"]),
                "owner_id": kwargs["owner_id"],
                "memory_type": "core",
                "summary": "remember concise answers",
                "source_refs_json": [{"ref_type": "message", "ref_id": "m-1", "support_kind": "direct"}],
                "source_ref_hash": "hash",
                "scores_json": {},
                "promotion_state": "promoted",
                "status": kwargs["new_status"],
                "supersedes_memory_id": str(kwargs["related_memory_id"])
                if kwargs["new_status"] == "corrected" and kwargs["related_memory_id"]
                else None,
                "superseded_by_memory_id": None,
                "last_reinforced_at": None,
                "expires_at": None,
                "derivation_version": MEMORY_ITEM_DERIVATION_VERSION,
                "confidence": None,
                "explanation_json": {},
                "generation_trace_id": None,
                "created_at": now,
                "updated_at": now,
            },
            "changed": True,
            "events_appended": ["state_changed"],
        }

    async def get_memory_debug(self, memory_id, owner_id):
        now = "2026-01-01T00:00:00+00:00"
        return {
            "memory": {
                "memory_id": str(memory_id),
                "owner_id": "owner",
                "memory_type": "core",
                "summary": "remember concise answers",
                "source_refs_json": [{"ref_type": "message", "ref_id": "m-1", "support_kind": "direct"}],
                "source_ref_hash": "hash",
                "scores_json": {"utility_score": 0.9},
                "promotion_state": "promoted",
                "status": "active",
                "supersedes_memory_id": None,
                "superseded_by_memory_id": None,
                "last_reinforced_at": None,
                "expires_at": None,
                "derivation_version": MEMORY_ITEM_DERIVATION_VERSION,
                "confidence": 0.8,
                "explanation_json": {"rationale": "explicit"},
                "generation_trace_id": "rid-1",
                "created_at": now,
                "updated_at": now,
            },
            "events": [
                {
                    "event_id": str(uuid.uuid4()),
                    "memory_id": str(memory_id),
                    "owner_id": "owner",
                    "event_type": "created",
                    "reason_json": {"request_id": "rid-1"},
                    "created_at": now,
                }
            ],
        }


class FakeQdrant:
    def ping(self):
        return True


def _settings():
    return types.SimpleNamespace(
        memory_api_key="testkey",
        require_request_id=True,
        enforce_request_id_header_body_match=True,
    )


def test_promote_normalizes_refs_and_returns_deterministic_audit_order(monkeypatch):
    pg = FakePG()
    monkeypatch.setattr(main_module, "settings", _settings(), raising=True)
    monkeypatch.setattr(main_module, "pg", pg, raising=True)
    monkeypatch.setattr(main_module, "qdrant", FakeQdrant(), raising=True)

    client = TestClient(main_module.app)
    try:
        body = {
            "request_id": "rid-1",
            "owner_id": "owner",
            "memory_type": "core",
            "summary": "remember concise answers",
            "source_refs": [
                {"ref_type": "message", "ref_id": "m-2"},
                {"ref_type": "message", "ref_id": "m-1"},
            ],
            "scores": {"utility_score": 0.9},
            "confidence": 0.8,
            "explanation": {"rationale": "explicit"},
            "generation_trace_id": "rid-source",
            "reinforce": True,
        }

        response = client.post(
            "/v1/internal/memory/promote",
            headers={"X-API-Key": "testkey", "X-Request-ID": "rid-1"},
            json=body,
        )

        assert response.status_code == 200
        out = response.json()
        assert out["events_appended"] == ["updated", "reinforced"]
        assert out["updated"] is True
        assert out["reinforced"] is True
        assert out["memory"]["derivation_version"] == MEMORY_ITEM_DERIVATION_VERSION
        call = pg.promote_calls[0]
        assert "derivation_version" not in call
        assert [ref["ref_id"] for ref in call["source_refs_json"]] == ["m-1", "m-2"]
        assert len(call["source_ref_hash"]) == 64
    finally:
        client.close()


def test_reinforce_and_debug_endpoints(monkeypatch):
    pg = FakePG()
    monkeypatch.setattr(main_module, "settings", _settings(), raising=True)
    monkeypatch.setattr(main_module, "pg", pg, raising=True)
    monkeypatch.setattr(main_module, "qdrant", FakeQdrant(), raising=True)
    memory_id = str(uuid.uuid4())

    client = TestClient(main_module.app)
    try:
        reinforce = client.post(
            f"/v1/internal/memory/{memory_id}/reinforce",
            headers={"X-API-Key": "testkey", "X-Request-ID": "rid-2"},
            json={
                "request_id": "rid-2",
                "owner_id": "owner",
                "scores": {"recurrence_score": 0.4},
                "reason": {"source": "manual"},
            },
        )
        assert reinforce.status_code == 200
        assert reinforce.json()["last_reinforced_at"] is not None
        assert reinforce.json()["scores"]["salience_score"] == 0.6
        assert pg.reinforce_calls[0]["scores_json"] == {"recurrence_score": 0.4}

        debug = client.get(
            f"/v1/internal/memory/{memory_id}/debug?owner_id=owner",
            headers={"X-API-Key": "testkey"},
        )
        assert debug.status_code == 200
        body = debug.json()
        assert body["memory"]["memory_id"] == memory_id
        assert body["events"][0]["event_type"] == "created"
        assert body["events"][0]["reason"] == {"request_id": "rid-1"}
    finally:
        client.close()


def test_evaluate_suppression_persists_debuggable_decision_record(monkeypatch):
    pg = FakePG()
    monkeypatch.setattr(main_module, "settings", _settings(), raising=True)
    monkeypatch.setattr(main_module, "pg", pg, raising=True)
    monkeypatch.setattr(main_module, "qdrant", FakeQdrant(), raising=True)

    client = TestClient(main_module.app)
    try:
        response = client.post(
            "/v1/internal/memory/evaluate",
            headers={"X-API-Key": "testkey", "X-Request-ID": "rid-evaluate"},
            json={
                "request_id": "rid-evaluate",
                "owner_id": "owner",
                "persist_decision": True,
                "candidate": {"summary": "unsupported trivia", "unsupported": True},
            },
        )

        assert response.status_code == 200
        body = response.json()
        assert body["decision"] == "suppress"
        assert "unsupported" in body["suppression_reasons"]
        assert body["decision_record"]["memory"]["promotion_state"] == "suppressed"
        assert body["decision_record"]["memory"]["freshness_state"] == "forgotten_or_demoted"
        assert body["decision_record"]["events"][0]["event_type"] == "suppressed"
        assert pg.decision_calls[0]["source_refs_json"][0]["support_kind"] == "decision_record"
    finally:
        client.close()


def test_decay_endpoint_lowers_salience_without_changing_source_refs(monkeypatch):
    pg = FakePG()
    monkeypatch.setattr(main_module, "settings", _settings(), raising=True)
    monkeypatch.setattr(main_module, "pg", pg, raising=True)
    monkeypatch.setattr(main_module, "qdrant", FakeQdrant(), raising=True)
    memory_id = str(uuid.uuid4())

    client = TestClient(main_module.app)
    try:
        response = client.post(
            f"/v1/internal/memory/{memory_id}/decay",
            headers={"X-API-Key": "testkey", "X-Request-ID": "rid-decay"},
            json={
                "request_id": "rid-decay",
                "owner_id": "owner",
                "decay_factor": 0.5,
                "demote": True,
                "reason": {"code": "stale_implementation_detail", "metadata": {"age_days": 120}},
            },
        )

        assert response.status_code == 200
        body = response.json()
        assert body["events_appended"] == ["decayed"]
        assert body["memory"]["scores"]["salience_score"] == 0.3
        assert body["memory"]["source_refs"] == [{"ref_type": "message", "ref_id": "m-1", "support_kind": "direct"}]
        assert body["memory"]["freshness_state"] == "forgotten_or_demoted"
        assert pg.decay_calls[0]["reason_json"]["reason_code"] == "stale_implementation_detail"
    finally:
        client.close()


def test_transition_endpoint_preserves_durable_and_effective_state(monkeypatch):
    pg = FakePG()
    monkeypatch.setattr(main_module, "settings", _settings(), raising=True)
    monkeypatch.setattr(main_module, "pg", pg, raising=True)
    monkeypatch.setattr(main_module, "qdrant", FakeQdrant(), raising=True)
    memory_id = str(uuid.uuid4())

    client = TestClient(main_module.app)
    try:
        response = client.post(
            f"/v1/internal/memory/{memory_id}/transition",
            headers={"X-API-Key": "testkey", "X-Request-ID": "rid-transition"},
            json={
                "request_id": "rid-transition",
                "owner_id": "owner",
                "status": "invalidated",
                "reason": {"code": "support_withdrawn", "metadata": {"source": "review"}},
            },
        )
        assert response.status_code == 200
        body = response.json()
        assert body["memory"]["status"] == "invalidated"
        assert body["memory"]["freshness_state"] == "forgotten_or_demoted"
        assert body["events_appended"] == ["state_changed"]
        assert pg.transition_calls[0]["reason_code"] == "support_withdrawn"
    finally:
        client.close()


def test_transition_rejects_unsupported_status_before_storage(monkeypatch):
    pg = FakePG()
    monkeypatch.setattr(main_module, "settings", _settings(), raising=True)
    monkeypatch.setattr(main_module, "pg", pg, raising=True)
    monkeypatch.setattr(main_module, "qdrant", FakeQdrant(), raising=True)

    client = TestClient(main_module.app)
    try:
        response = client.post(
            f"/v1/internal/memory/{uuid.uuid4()}/transition",
            headers={"X-API-Key": "testkey", "X-Request-ID": "rid-transition"},
            json={
                "request_id": "rid-transition",
                "owner_id": "owner",
                "status": "current",
                "reason": {"code": "unsupported"},
            },
        )
        assert response.status_code == 422
        assert pg.transition_calls == []
    finally:
        client.close()


def test_search_returns_only_bounded_evidence_and_preserves_owner(monkeypatch):
    pg = FakePG()
    calls = []

    async def search(**kwargs):
        calls.append(kwargs)
        return [{
            "memory_id": str(uuid.uuid4()), "owner_id": kwargs["owner_id"],
            "summary": "The silver lighthouse", "memory_type": "core",
            "source_refs": [{"ref_type": "message", "ref_id": "m-1", "metadata": {"token": "SECRET"}}],
            "confidence": 0.8, "status": "active", "promotion_state": "promoted",
            "freshness_state": "active", "updated_at": "2026-01-01T00:00:00Z",
            "explanation": {"token": "SECRET"}, "events": [{"token": "SECRET"}],
        }]

    pg.search_memory_items = search
    monkeypatch.setattr(main_module, "settings", _settings())
    monkeypatch.setattr(main_module, "pg", pg)
    client = TestClient(main_module.app)
    response = client.get("/v1/internal/memory/search", params={"owner_id": "owner", "query": "silver lighthouse"},
                          headers={"X-API-Key": "testkey"})
    assert response.status_code == 200
    assert calls == [{"owner_id": "owner", "query": "silver lighthouse", "limit": 5}]
    memory = response.json()["memories"][0]
    assert set(memory) == {"memory_id", "owner_id", "summary", "memory_type", "source_refs", "confidence",
                           "status", "promotion_state", "freshness_state", "expires_at", "updated_at"}
    assert memory["source_refs"] == [{"ref_type": "message", "ref_id": "m-1", "support_kind": "direct"}]
    assert "SECRET" not in response.text
    assert pg.promote_calls == pg.reinforce_calls == pg.transition_calls == pg.decay_calls == pg.decision_calls == []
    client.close()


def test_search_validation_auth_empty_and_read_only(monkeypatch):
    calls = []

    async def search(**kwargs):
        calls.append(kwargs)
        if not kwargs["query"].strip() or kwargs["query"] == "the and":
            raise ValueError("meaningless query")
        return []

    monkeypatch.setattr(main_module, "settings", _settings())
    monkeypatch.setattr(main_module, "pg", types.SimpleNamespace(search_memory_items=search))
    client = TestClient(main_module.app)
    path = "/v1/internal/memory/search"
    params = {"owner_id": "owner", "query": "unknown"}
    assert client.get(path, params=params).status_code == 401
    assert client.get(path, params=params, headers={"X-API-Key": "wrong"}).status_code == 401
    assert calls == []
    headers = {"X-API-Key": "testkey"}
    for invalid in ({"query": ""}, {"query": "x" * 501}, {"owner_id": ""},
                    {"owner_id": "x" * 161}, {"limit": 0}, {"limit": 11}, {"limit": "1.5"}):
        assert client.get(path, params={**params, **invalid}, headers=headers).status_code == 422
    assert calls == []
    for query in ("   ", "the and"):
        assert client.get(path, params={**params, "query": query}, headers=headers).status_code == 422
    for query in ("unknown", "'silver' & lighthouse!", "'; DROP TABLE memory_items; --"):
        response = client.get(path, params={**params, "query": query}, headers=headers)
        assert response.status_code == 200
        assert response.json() == {"memories": []}
        assert calls[-1]["query"] == query
    for method in ("post", "put", "patch", "delete"):
        assert getattr(client, method)(path, headers=headers).status_code == 405
    client.close()


def test_bridge_promotion_authentication(monkeypatch):
    pg = FakePG()
    config = _settings()
    config.memory_bridge_key = "b" * 48
    config.memory_bridge_owner_id = "owner"
    monkeypatch.setattr(main_module, "settings", config)
    monkeypatch.setattr(main_module, "pg", pg)
    payload = {"request_id": "githubmemory-123", "owner_id": "owner", "memory_type": "core",
               "summary": "Clean the telescope every Tuesday",
               "source_refs": [{"ref_type": "github_issue", "ref_id": "danielnguyen/test-repo#7",
                                "support_kind": "explicit_user_request"}],
               "explanation": {"source": "github_memory_ingest", "explicit_user_request": True}, "reinforce": False}
    headers = {"X-API-Key": "testkey", "X-Request-ID": payload["request_id"]}
    client = TestClient(main_module.app)
    try:
        ordinary = client.post("/v1/internal/memory/promote", headers=headers, json=payload)
        assert ordinary.status_code == 200 and "verified_bridge" not in pg.promote_calls[-1]
        denied = client.post("/v1/internal/memory/promote", headers={**headers, "X-BMS-Memory-Bridge-Key": "bad"}, json=payload)
        assert denied.status_code == 403 and "bad" not in denied.text
        accepted = client.post("/v1/internal/memory/promote", headers={**headers, "X-BMS-Memory-Bridge-Key": config.memory_bridge_key}, json=payload)
        assert accepted.status_code == 200 and pg.promote_calls[-1]["verified_bridge"] is True
        too_long = client.post("/v1/internal/memory/promote", headers={**headers, "X-BMS-Memory-Bridge-Key": config.memory_bridge_key}, json={**payload, "summary": "private-sentinel" * 400})
        assert too_long.status_code == 422 and "private-sentinel" not in too_long.text
        duplicate = client.post("/v1/internal/memory/promote", headers=list(headers.items()) + [("X-BMS-Memory-Bridge-Key", config.memory_bridge_key), ("X-BMS-Memory-Bridge-Key", config.memory_bridge_key)], json=payload)
        assert duplicate.status_code == 403
        duplicate_json = client.post("/v1/internal/memory/promote", headers={**headers, "X-BMS-Memory-Bridge-Key": config.memory_bridge_key, "Content-Type": "application/json"}, content=json.dumps(payload)[:-1] + ',"owner_id":"owner"}')
        assert duplicate_json.status_code == 403
        config.memory_bridge_key = "testkey"
        reused = client.post("/v1/internal/memory/promote", headers={**headers, "X-BMS-Memory-Bridge-Key": "testkey"}, json=payload)
        assert reused.status_code == 403
        config.memory_bridge_key = "b" * 48
        for invalid in ({**payload, "owner_id": "another"}, {**payload, "request_id": "bad"},
                        {**payload, "source_refs": [{"ref_type": "github_issue", "ref_id": "wrong#1"}]}):
            result = client.post("/v1/internal/memory/promote", headers={**headers, "X-BMS-Memory-Bridge-Key": config.memory_bridge_key}, json=invalid)
            assert result.status_code in (400, 403)
    finally:
        client.close()


def test_verified_save_rejects_ambiguous_or_unapproved_input(monkeypatch):
    config = _settings()
    config.memory_bridge_key = "b" * 48
    config.memory_bridge_owner_id = "owner"
    pg = FakePG()
    monkeypatch.setattr(main_module, "settings", config)
    monkeypatch.setattr(main_module, "pg", pg)
    payload = {
        "request_id": "githubmemory-123", "owner_id": "owner", "memory_type": "core",
        "summary": "Clean the telescope every Tuesday",
        "source_refs": [{"ref_type": "github_issue", "ref_id": "danielnguyen/test-repo#7",
                         "support_kind": "explicit_user_request"}],
        "explanation": {"source": "github_memory_ingest", "explicit_user_request": True},
        "reinforce": False,
    }
    headers = {"X-API-Key": "testkey", "X-Request-ID": payload["request_id"],
               "X-BMS-Memory-Bridge-Key": config.memory_bridge_key}
    with TestClient(main_module.app) as client:
        for patch in (
            {"explanation": {"source": "github_memory_ingest", "explicit_user_request": 1}},
            {"reinforce": True}, {"scores": {}}, {"owner_id": "owner "},
            {"summary": " padded summary "}, {"memory_type": "procedural"},
            {"source_refs": payload["source_refs"] * 2},
            {"source_refs": [{**payload["source_refs"][0], "metadata": {"bridge_save": True}}]},
            {"source_refs": [{**payload["source_refs"][0], "ref_id": " danielnguyen/test-repo#7"}]},
            {"source_refs": [{**payload["source_refs"][0], "ref_type": "message"}]},
            {"source_refs": [{**payload["source_refs"][0], "support_kind": "direct"}]},
        ):
            result = client.post("/v1/internal/memory/promote", headers=headers, json={**payload, **patch})
            assert result.status_code == 403
            assert payload["summary"] not in result.text
        for name in ("X-API-Key", "X-Request-ID"):
            result = client.post("/v1/internal/memory/promote",
                                 headers={k: v for k, v in headers.items() if k != name}, json=payload)
            assert result.status_code in (400, 401)
            duplicate = client.post("/v1/internal/memory/promote",
                                    headers=list(headers.items()) + [(name, headers[name])], json=payload)
            assert duplicate.status_code in (400, 401, 403)
        mismatch = client.post("/v1/internal/memory/promote",
                               headers={**headers, "X-Request-ID": "githubmemory-456"}, json=payload)
        assert mismatch.status_code == 400
        for key, owner in (("", "owner"), ("short", "owner"), ("testkey", "owner"),
                           (" " * 48, "owner"), ("é" * 48, "owner"), ("b" * 257, "owner"),
                           ("b" * 48, ""), ("b" * 48, " owner"), ("b" * 48, "x" * 161)):
            config.memory_bridge_key, config.memory_bridge_owner_id = key, owner
            denied = client.post("/v1/internal/memory/promote", headers=headers, json=payload)
            assert denied.status_code == 403
        config.memory_bridge_key, config.memory_bridge_owner_id = "b" * 48, "owner"
        assert client.post("/v1/internal/memory/promote",
                           headers={**headers, "X-BMS-Memory-Bridge-Key": ""}, json=payload).status_code == 403
        monkeypatch.setattr(main_module, "evaluate_promotion_candidate",
                            lambda _: {"decision": "suppress", "target_memory_type": "core"})
        assert client.post("/v1/internal/memory/promote", headers=headers, json=payload).status_code == 403
    assert pg.promote_calls == []
    config.memory_bridge_key = ""
    config.memory_bridge_owner_id = ""
    with TestClient(main_module.app) as client:
        ordinary = client.post("/v1/internal/memory/promote",
                               headers={k: v for k, v in headers.items() if k != "X-BMS-Memory-Bridge-Key"},
                               json=payload)
        assert ordinary.status_code == 200
        assert "verified_bridge" not in pg.promote_calls[-1]


def _conversation_payload():
    mid = str(uuid.uuid4())
    return {
        "request_id": "conversationmemory-test", "owner_id": "owner", "memory_type": "core",
        "summary": "Clean the telescope every Tuesday",
        "source_refs": [{"ref_type": "message", "ref_id": mid, "support_kind": "explicit_user_confirmation"}],
        "conversational_save": {
            "conversation_id": str(uuid.uuid4()), "confirmation_message_id": mid,
            "confirmation_text": "Yes, save that exact fact.", "approved_summary": "Clean the telescope every Tuesday",
            "proposal_id": "proposal-test", "proposal_revision": 1, "confirmed": True, "action_permitted": True,
        },
    }


def test_conversational_contract_rejects_malformed_reports_without_ordinary_write(monkeypatch):
    import copy

    pg = FakePG()
    monkeypatch.setattr(main_module, "settings", _settings())
    monkeypatch.setattr(main_module, "pg", pg)
    payload = _conversation_payload()
    headers = {"X-API-Key": "testkey", "X-Request-ID": payload["request_id"]}
    with TestClient(main_module.app) as client:
        invalid = [{**payload, "conversational_save": None}, {k: v for k, v in payload.items() if k != "conversational_save"}]
        for field, value in (
            ("confirmed", False), ("confirmed", 1), ("action_permitted", False), ("action_permitted", "true"),
            ("proposal_revision", True), ("proposal_revision", "1"), ("proposal_revision", 0),
            ("proposal_id", ""), ("proposal_id", "x" * 161), ("conversation_id", "x" * 36),
            ("confirmation_message_id", str(uuid.uuid4())), ("approved_summary", "another fact"),
            ("confirmation_text", "private-sentinel" * 400), ("unknown", True),
        ):
            item = copy.deepcopy(payload)
            item["conversational_save"][field] = value
            invalid.append(item)
        for key in payload["conversational_save"]:
            item = copy.deepcopy(payload)
            del item["conversational_save"][key]
            invalid.append(item)
        for patch in ({"reinforce": False}, {"scores": {}}, {"proof": {}}, {"memory_type": "procedural"},
                      {"explanation": {"source": "conversation_memory_ingest"}},
                      {"source_refs": [{**payload["source_refs"][0], "metadata": {"confirmed": True}}]},
                      {"summary": " padded fact "}, {"owner_id": " owner"},
                      {"source_refs": [{**payload["source_refs"][0], "ref_type": "github_issue"}]}):
            invalid.append({**payload, **patch})
        for item in invalid:
            result = client.post("/v1/internal/memory/promote", json=item, headers=headers)
            assert result.status_code in (403, 422), result.text
            assert payload["summary"] not in result.text and "private-sentinel" not in result.text
        for key in ("X-API-Key", "X-Request-ID"):
            assert client.post("/v1/internal/memory/promote", json=payload,
                               headers={k: v for k, v in headers.items() if k != key}).status_code in (400, 401)
            assert client.post("/v1/internal/memory/promote", json=payload,
                               headers=list(headers.items()) + [(key, headers[key])]).status_code in (400, 401, 403)
        for content in (json.dumps(payload)[:-1] + ',"owner_id":"owner"}',
                        json.dumps(payload).replace('"proposal_revision": 1', '"proposal_revision": 1, "proposal_revision": 1')):
            assert client.post("/v1/internal/memory/promote", content=content,
                               headers={**headers, "Content-Type": "application/json"}).status_code == 403
        assert client.post("/v1/internal/memory/promote", json=payload,
                           headers={**headers, "X-BMS-Memory-Bridge-Key": "b" * 48}).status_code == 403
        assert pg.promote_calls == []
        monkeypatch.setattr(main_module, "evaluate_promotion_candidate",
                            lambda _: {"decision": "suppress", "target_memory_type": "core"})
        assert client.post("/v1/internal/memory/promote", json=payload, headers=headers).status_code == 403
        assert pg.promote_calls == []


def test_conversational_proof_auth_errors_are_bounded(monkeypatch, caplog):
    calls = []

    async def unavailable(**kwargs):
        calls.append(kwargs)
        raise RuntimeError("private-sentinel")

    pg = FakePG()
    pg.get_conversational_save_proof = unavailable
    monkeypatch.setattr(main_module, "settings", _settings())
    monkeypatch.setattr(main_module, "pg", pg)
    path = "/v1/internal/memory/conversational-saves/conversationmemory-test"
    with TestClient(main_module.app) as client:
        assert client.get(path, params={"owner_id": "owner"}).status_code == 401
        for params in ({}, {"owner_id": ""}, {"owner_id": "private-sentinel" * 20}):
            response = client.get(path, params=params, headers={"X-API-Key": "testkey"})
            assert response.status_code == 422 and "private-sentinel" not in response.text
        assert calls == []
        response = client.get(path, params={"owner_id": "owner"}, headers={"X-API-Key": "testkey"})
        assert response.status_code == 503 and "proof" not in response.json()
        assert "private-sentinel" not in response.text
        assert calls == [{"owner_id": "owner", "request_id": "conversationmemory-test"}]
    assert "private-sentinel" not in caplog.text
