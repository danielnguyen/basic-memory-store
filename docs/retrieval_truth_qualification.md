# Truth-Qualified Retrieval Contract

The V2 retrieval bundle preserves existing response fields and adds bounded metadata so consumers can distinguish canonical evidence from derived augmentation.

## Evidence Roles

- `canonical`: persisted message evidence returned through recent or semantic message retrieval.
- `derived`: additive artifact-derived retrieval context. Derived items do not replace canonical message records.

## Source Availability

Derived items include `source_availability` and bounded `source_checks` when source traversal succeeds. The supported states are:

- `available`
- `missing`
- `malformed`
- `unavailable`
- `owner_mismatch`
- `not_applicable`

Canonical message items use `not_applicable` because their own `source_ref` is the canonical record identity.

## Lifecycle Qualification

Retrieval items keep durable lifecycle status separate from effective freshness:

- `durable_status` reflects the stored memory lifecycle status when a related memory item exists.
- `freshness_state` is the effective freshness projection used by consumers.
- `qualification_reasons` records bounded current-use cautions such as `effective_stale`, `effective_unknown_freshness`, or `durable_rebuilding`.

Confidence, correction links, and supersession links remain in their existing additive fields when present. Missing confidence remains absent.

## Diagnostics

`retrieval_debug.truth_qualification` summarizes canonical counts, derived counts, derivative source checks, source availability counts, lifecycle-restricted derived counts, omission reasons, and canonical fallback reasons. Diagnostics are structural only and must not include raw message, artifact, derivative, prompt, trace, or event content.

## Conservative Behavior

Malformed, missing-source, cross-owner, and source-lookup-unavailable derived augmentation is omitted from `artifact_refs` with bounded diagnostics. Canonical recent evidence remains available when vector search, artifact retrieval, or derivative source traversal fails.

## Recent tool evidence

Canonical recent assistant messages may include `tool_evidence`, a bounded JSON
string retained in the existing message metadata by the orchestrator. Retrieval
projects only this optional field (at most 12,000 characters), not arbitrary
metadata. User/system messages and semantic search results do not expose it.
Existing conversation authorization and message policy filters apply unchanged;
the field contributes to observed content size and token estimates. It is
historical source data, not new verification or an authority/permission grant.
No schema migration, new endpoint or storage service is required. Old messages
return null. Consumers must validate the JSON envelope and preserve errors,
truncation and source uncertainty. CO's matching change supplies that behavior.

`PYTHONPATH=api python -m pytest api/tests/test_retrieve_bundle_mvp.py` covers the
optional projection, limits, role separation, semantic exclusion and existing
retrieval policy boundaries. Full BMS API and applicable composed checks remain
required before rollout.
