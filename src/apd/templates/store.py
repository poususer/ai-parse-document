"""Verified in-memory ObjectStore implementation for local Wave 1 usage and tests."""

from __future__ import annotations

import hashlib
from typing import Any

from apd.contracts import ApdContractError, ErrorCode, SourceRef


class InMemoryObjectStore:
    """In-memory ObjectStore enforcing SHA-256 and byte-length verification."""

    def __init__(self) -> None:
        self._objects: dict[tuple[str, str], bytes] = {}
        self._refs: dict[tuple[str, str], SourceRef] = {}

    def put_verified(
        self,
        ref: SourceRef,
        data: bytes,
        *,
        expected_sha256: str | None = None,
    ) -> SourceRef:
        """Store object bytes after verifying length and SHA-256 digest."""
        actual_sha256 = hashlib.sha256(data).hexdigest()
        target_sha256 = expected_sha256.lower() if expected_sha256 else ref.sha256
        if actual_sha256 != target_sha256:
            raise ApdContractError(
                ErrorCode.UPLOAD_CHECKSUM,
                f"Object {ref.object_id}@{ref.version_id} SHA-256 mismatch",
            )
        if ref.size_bytes is not None and len(data) != ref.size_bytes:
            raise ApdContractError(
                ErrorCode.UPLOAD_CHECKSUM,
                f"Object {ref.object_id}@{ref.version_id} length mismatch",
            )
        verified_ref = SourceRef(
            object_id=ref.object_id,
            version_id=ref.version_id,
            sha256=actual_sha256,
            media_type=ref.media_type,
            sensitivity_level=ref.sensitivity_level,
            doc_id=ref.doc_id,
            batch_id=ref.batch_id,
            company_id=ref.company_id,
            size_bytes=len(data),
        )
        key = (ref.object_id, ref.version_id)
        self._objects[key] = data
        self._refs[key] = verified_ref
        return verified_ref

    def open_version(self, ref: SourceRef) -> bytes:
        """Read verified bytes for a pinned SourceRef version."""
        key = (ref.object_id, ref.version_id)
        if key not in self._objects:
            raise ApdContractError(
                ErrorCode.RESOURCE_NOT_FOUND,
                f"Object {ref.object_id}@{ref.version_id} not found",
            )
        data = self._objects[key]
        if hashlib.sha256(data).hexdigest() != ref.sha256:
            raise ApdContractError(
                ErrorCode.UPLOAD_CHECKSUM,
                f"Stored object {ref.object_id}@{ref.version_id} failed integrity check",
            )
        return data

    def delete_unreferenced(self, candidates: list[SourceRef]) -> dict[str, Any]:
        """Delete candidate object versions from the in-memory store."""
        deleted = 0
        missing = 0
        for ref in candidates:
            key = (ref.object_id, ref.version_id)
            if key in self._objects:
                del self._objects[key]
                self._refs.pop(key, None)
                deleted += 1
            else:
                missing += 1
        return {"deleted": deleted, "missing": missing}
