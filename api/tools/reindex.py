from __future__ import annotations

import argparse
import asyncio
import logging
from uuid import UUID

from settings import get_settings
from clients.litellm import LiteLLMClient
from storage.postgres import PostgresStore
from storage.qdrant import QdrantStore
from services.memory_items import index_verified_save

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")


async def reindex_verified_saves(pg, qdrant, *, owner_id: str, memory_ids: list[UUID]) -> None:
    """Explicit, bounded recovery, including saves verified before vector indexing existed."""
    if not 1 <= len(memory_ids) <= 100:
        raise ValueError("Supply between one and 100 verified save IDs")
    for memory_id in dict.fromkeys(memory_ids):
        try:
            await index_verified_save(pg, qdrant, owner_id=owner_id, memory_id=memory_id)
        except Exception:
            logging.warning("Verified save reindex unavailable (continuing)")


async def main() -> None:
    ap = argparse.ArgumentParser(description="Reindex Postgres messages into Qdrant (derived index).")
    ap.add_argument("--owner-id", required=True)
    ap.add_argument("--since", default=None, help="ISO timestamp (timestamptz), e.g. 2026-01-01T00:00:00Z")
    ap.add_argument("--conversation-id", default=None, help="UUID string (optional)")
    ap.add_argument("--batch-size", type=int, default=500)
    ap.add_argument("--max", type=int, default=5000)
    ap.add_argument("--verified-save-id", nargs="+", type=UUID, default=None,
                    help="Repair only these verified saves (at most 100); no corpus scan.")
    args = ap.parse_args()
    if args.verified_save_id is not None and not 1 <= len(args.verified_save_id) <= 100:
        ap.error("Supply between one and 100 verified save IDs")

    settings = get_settings()

    pg = PostgresStore(settings.pg_dsn)
    litellm = LiteLLMClient(settings.litellm_base_url, settings.litellm_api_key)
    qdrant = QdrantStore(settings.qdrant_url, settings.qdrant_collection, litellm, settings.embed_model)

    await pg.open()
    try:
        if args.verified_save_id is not None:
            await reindex_verified_saves(pg, qdrant, owner_id=args.owner_id, memory_ids=args.verified_save_id)
            return
        conv_id = UUID(args.conversation_id) if args.conversation_id else None

        total = 0
        offset = 0

        while total < args.max:
            batch = await pg.get_messages_for_reindex(
                owner_id=args.owner_id,
                since=args.since,
                conversation_id=conv_id,
                limit=min(args.batch_size, args.max - total),
                offset=offset,
            )
            if not batch:
                break

            for row in batch:
                try:
                    await qdrant.upsert_message_vector(
                        message_id=row["message_id"],
                        owner_id=row["owner_id"],
                        conversation_id=row["conversation_id"],
                        role=row["role"],
                        content=row["content"],
                        client_id=row["client_id"],
                        policy_metadata=row.get("policy_metadata"),
                    )
                except Exception:
                    logging.exception(
                        "reindex upsert failed (continuing)",
                        extra={"message_id": str(row["message_id"])},
                    )

            total += len(batch)
            offset += len(batch)
            logging.info("reindex progress: %s", total)

        logging.info("reindex complete: %s messages processed", total)

    finally:
        await pg.close()


if __name__ == "__main__":
    asyncio.run(main())
