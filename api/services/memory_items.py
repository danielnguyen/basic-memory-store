from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import json
import re
from uuid import UUID
from typing import Any

from services.memory_lifecycle import effective_freshness_state
from services.derived_contract import normalize_contract_source_refs
from services.derivation_versions import MEMORY_ITEM_DERIVATION_VERSION

DEFAULT_DERIVATION_VERSION = MEMORY_ITEM_DERIVATION_VERSION


def _compact_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def normalize_source_refs(source_refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return normalize_contract_source_refs(source_refs)


def source_ref_hash(source_refs: list[dict[str, Any]]) -> str:
    return sha256(_compact_json(normalize_source_refs(source_refs)).encode("utf-8")).hexdigest()


def normalize_scores(scores: dict[str, Any] | None) -> dict[str, Any]:
    if not scores:
        return {}
    return {str(k): v for k, v in sorted(scores.items(), key=lambda item: str(item[0]))}


def memory_item_changed(existing: dict[str, Any], incoming: dict[str, Any]) -> bool:
    comparable_fields = (
        "memory_type",
        "summary",
        "source_refs_json",
        "scores_json",
        "promotion_state",
        "expires_at",
        "confidence",
        "explanation_json",
        "generation_trace_id",
    )
    for field in comparable_fields:
        if existing.get(field) != incoming.get(field):
            return True
    return False


def shape_memory_item(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "memory_id": row["memory_id"],
        "owner_id": row["owner_id"],
        "memory_type": row["memory_type"],
        "summary": row["summary"],
        "source_refs": row.get("source_refs_json") or [],
        "source_ref_hash": row["source_ref_hash"],
        "scores": row.get("scores_json") or {},
        "promotion_state": row["promotion_state"],
        "status": row["status"],
        "freshness_state": effective_freshness_state(row),
        "supersedes_memory_id": row.get("supersedes_memory_id"),
        "superseded_by_memory_id": row.get("superseded_by_memory_id"),
        "last_reinforced_at": row.get("last_reinforced_at"),
        "expires_at": row.get("expires_at"),
        "derivation_version": row.get("derivation_version") or DEFAULT_DERIVATION_VERSION,
        "confidence": row.get("confidence"),
        "explanation": row.get("explanation_json") or {},
        "generation_trace_id": row.get("generation_trace_id"),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def shape_memory_event(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "event_id": row["event_id"],
        "memory_id": row["memory_id"],
        "owner_id": row["owner_id"],
        "event_type": row["event_type"],
        "reason": row.get("reason_json") or {},
        "created_at": row["created_at"],
    }


def bridge_save_evidence(row: dict[str, Any], request_id: str) -> dict[str, Any]:
    """Bind a server admission to the stored version, independent of session timezone."""
    fields = (
        "memory_id", "owner_id", "memory_type", "summary", "source_refs_json",
        "source_ref_hash", "scores_json", "promotion_state", "status",
        "supersedes_memory_id", "superseded_by_memory_id", "derivation_version",
        "confidence", "explanation_json", "generation_trace_id",
    )
    version = {field: row.get(field) for field in fields}
    for field in ("created_at", "updated_at", "last_reinforced_at", "expires_at"):
        value = row.get(field)
        version[field] = (
            datetime.fromisoformat(str(value)).astimezone(timezone.utc).isoformat()
            if value is not None else None
        )
    return {
        "schema": "bms-bridge-save/v1",
        "memory_id": row["memory_id"],
        "owner_id": row["owner_id"],
        "request_id": request_id,
        "source_ref": row["source_refs_json"][0]["ref_id"],
        "content_digest": sha256(_compact_json({
            "summary": row["summary"], "memory_type": row["memory_type"],
            "source_refs": row["source_refs_json"],
        }).encode("utf-8")).hexdigest(),
        "version_digest": sha256(_compact_json(version).encode("utf-8")).hexdigest(),
    }


def conversation_save_evidence(
    row: dict[str, Any], request_id: str, confirmation: dict[str, Any],
) -> dict[str, Any]:
    evidence = bridge_save_evidence(row, request_id)
    evidence.pop("schema")
    return {
        **evidence, "schema_version": "bms-conversation-save/v1",
        **{key: confirmation[key] for key in (
            "conversation_id", "confirmation_message_id", "confirmation_digest",
            "proposal_id", "proposal_revision",
        )},
    }


def current_save_evidence(row: dict[str, Any], reason: dict[str, Any]) -> dict[str, Any] | None:
    """Only server-owned promotion evidence for the exact eligible version counts."""
    if (row.get("status") != "active" or row.get("promotion_state") != "promoted"
            or row.get("superseded_by_memory_id") is not None
            or (row.get("expires_at") is not None and datetime.fromisoformat(
                str(row["expires_at"])).astimezone(timezone.utc) <= datetime.now(timezone.utc))):
        return None
    try:
        request_id = reason["request_id"]
        if not isinstance(request_id, str) or not request_id:
            return None
        if "conversation_save" in reason and "bridge_save" not in reason:
            proof = reason["conversation_save"]
            if (not isinstance(proof, dict)
                    or not re.fullmatch(r"conversationmemory-[A-Za-z0-9][A-Za-z0-9._:-]{0,140}", request_id)
                    or any(str(UUID(proof[key])) != proof[key] for key in (
                        "conversation_id", "confirmation_message_id"))
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,159}", proof["proposal_id"])
                    or type(proof["proposal_revision"]) is not int
                    or not 1 <= proof["proposal_revision"] <= 2147483647
                    or not re.fullmatch(r"[0-9a-f]{64}", proof["confirmation_digest"])
                    or row["source_refs_json"] != [{
                        "ref_type": "message", "ref_id": proof["confirmation_message_id"],
                        "support_kind": "explicit_user_confirmation",
                    }]):
                return None
            expected = conversation_save_evidence(row, request_id, proof)
        elif "bridge_save" in reason and "conversation_save" not in reason:
            proof = reason["bridge_save"]
            expected = bridge_save_evidence(row, request_id)
        else:
            return None
        return expected if proof == expected else None
    except (KeyError, TypeError, ValueError, IndexError, AttributeError):
        return None


def conversation_save_proof(row: dict[str, Any], evidence: dict[str, Any]) -> dict[str, Any]:
    return {**evidence, "summary": row["summary"], "memory_type": row["memory_type"]}


async def index_verified_save(pg: Any, qdrant: Any, *, owner_id: str, memory_id: Any) -> bool:
    """Verify the current durable version before sending any summary to the embedder.

    Also used by targeted recovery: python -m tools.reindex --owner-id OWNER
    --verified-save-id UUID [UUID ...]. Replaying promotion repairs missed indexing too.
    """
    from uuid import UUID

    rows = await pg.get_verified_save_candidates(owner_id=owner_id, memory_ids=[UUID(str(memory_id))])
    if not rows:
        return False
    await qdrant.upsert_verified_save_vector(rows[0])
    return True
