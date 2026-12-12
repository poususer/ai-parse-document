"""Format/magic-byte verification, Content-Range checks, cursor signing, and DB RBAC loading."""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import re
import uuid
import zipfile
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session

from apd.contracts import (
    ApdContractError,
    ErrorCode,
    ErrorItem,
    ErrorScope,
    RoleCode,
    UserStatus,
)
from apd.policy.rbac import ROLE_EXTRA_PERMISSIONS, ActorPrincipal, Permission, RoleGrant
from apd.storage.models import RoleModel, UserModel, UserRoleModel

_DOCX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

ALLOWED_MEDIA_TYPES: frozenset[str] = frozenset(
    {
        "application/pdf",
        "image/png",
        "image/jpeg",
        "image/jpg",
        "text/plain",
        _DOCX_MEDIA_TYPE,
        _XLSX_MEDIA_TYPE,
    }
)

_MEDIA_TYPE_TO_EXTENSIONS: dict[str, frozenset[str]] = {
    "application/pdf": frozenset({".pdf"}),
    "image/png": frozenset({".png"}),
    "image/jpeg": frozenset({".jpg", ".jpeg"}),
    "image/jpg": frozenset({".jpg", ".jpeg"}),
    "text/plain": frozenset({".txt"}),
    _DOCX_MEDIA_TYPE: frozenset({".docx"}),
    _XLSX_MEDIA_TYPE: frozenset({".xlsx"}),
}

_CONTAINER_OR_EMAIL_MEDIA_TYPES: frozenset[str] = frozenset(
    {
        "message/rfc822",
        "application/vnd.ms-outlook",
        "application/zip",
        "application/x-zip-compressed",
        "application/gzip",
        "application/x-gzip",
        "application/x-tar",
        "application/x-7z-compressed",
        "application/vnd.rar",
    }
)

_CONTAINER_OR_MACRO_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".eml",
        ".msg",
        ".zip",
        ".tar",
        ".gz",
        ".tgz",
        ".7z",
        ".rar",
        ".docm",
        ".xlsm",
        ".pptm",
    }
)

_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+)$", re.IGNORECASE)


def normalize_media_type_and_validate_filename(media_type: str, filename: str, doc_ref: str) -> str:
    """Validate upload media_type and extension, rejecting emails, archives, and macros (415)."""
    normalized = media_type.strip().lower()
    ext = PurePosixPath(filename.replace("\\", "/")).suffix.lower()

    if normalized in _CONTAINER_OR_EMAIL_MEDIA_TYPES or ext in _CONTAINER_OR_MACRO_EXTENSIONS:
        raise ApdContractError(
            ErrorCode.UPLOAD_FORMAT,
            "Email/archive containers and macro-enabled files are not supported",
            errors=[
                ErrorItem(
                    scope=ErrorScope.DOCUMENT,
                    ref_id=doc_ref,
                    code=ErrorCode.UPLOAD_FORMAT,
                    retryable=False,
                )
            ],
        )

    if normalized not in ALLOWED_MEDIA_TYPES:
        raise ApdContractError(
            ErrorCode.UPLOAD_FORMAT,
            f"Unsupported media_type: {normalized!r}",
            errors=[
                ErrorItem(
                    scope=ErrorScope.DOCUMENT,
                    ref_id=doc_ref,
                    code=ErrorCode.UPLOAD_FORMAT,
                    retryable=False,
                )
            ],
        )

    if normalized == "image/jpg":
        normalized = "image/jpeg"

    allowed_exts = _MEDIA_TYPE_TO_EXTENSIONS[normalized]
    if ext and ext not in allowed_exts:
        raise ApdContractError(
            ErrorCode.UPLOAD_FORMAT,
            f"Filename extension {ext!r} does not match media_type {normalized!r}",
            errors=[
                ErrorItem(
                    scope=ErrorScope.DOCUMENT,
                    ref_id=doc_ref,
                    code=ErrorCode.UPLOAD_FORMAT,
                    retryable=False,
                )
            ],
        )
    return normalized


def validate_assembled_document_bytes(
    data: bytes,
    *,
    media_type: str,
    doc_id: str,
) -> None:
    """Verify actual assembled bytes match declared entity type and contain no macros."""
    if not data:
        raise ApdContractError(
            ErrorCode.UPLOAD_FORMAT,
            "Assembled document payload is empty",
            errors=[
                ErrorItem(
                    scope=ErrorScope.DOCUMENT,
                    ref_id=doc_id,
                    code=ErrorCode.UPLOAD_FORMAT,
                    retryable=False,
                )
            ],
        )

    def _fail(msg: str) -> None:
        raise ApdContractError(
            ErrorCode.UPLOAD_FORMAT,
            msg,
            errors=[
                ErrorItem(
                    scope=ErrorScope.DOCUMENT,
                    ref_id=doc_id,
                    code=ErrorCode.UPLOAD_FORMAT,
                    retryable=False,
                )
            ],
        )

    if media_type == "application/pdf":
        if not data.lstrip().startswith(b"%PDF"):
            _fail("File signature is not a valid PDF")
    elif media_type == "image/png":
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            _fail("File signature is not a valid PNG")
    elif media_type in {"image/jpeg", "image/jpg"}:
        if not data.startswith(b"\xff\xd8\xff"):
            _fail("File signature is not a valid JPEG")
    elif media_type == "text/plain":
        if b"\x00" in data or data.lstrip().startswith(b"%PDF"):
            _fail("Binary signature detected in text/plain upload")
    elif media_type in {_DOCX_MEDIA_TYPE, _XLSX_MEDIA_TYPE}:
        required_prefix = "word/" if media_type == _DOCX_MEDIA_TYPE else "xl/"
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                names = [info.filename.lower() for info in zf.infolist()]
                if any("vbaproject.bin" in n for n in names):
                    _fail("Macro-enabled Office documents are forbidden")
                if "[content_types].xml" not in names or not any(
                    n.startswith(required_prefix) for n in names
                ):
                    _fail(f"Archive does not match {media_type}")
        except zipfile.BadZipFile:
            _fail("Office document is not a valid OOXML ZIP container")
    else:
        _fail(f"Unsupported media_type: {media_type}")


def parse_content_range_header(
    header_value: str | None,
    *,
    part_no: int,
    total_size: int,
    part_size_bytes: int,
    actual_body_len: int,
    doc_id: str,
) -> tuple[int, int]:
    """Validate `Content-Range: bytes start-end/total` and part boundaries."""
    if not header_value:
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            "Missing Content-Range header",
            errors=[
                ErrorItem(
                    scope=ErrorScope.DOCUMENT,
                    ref_id=doc_id,
                    code=ErrorCode.REQ_INVALID,
                    retryable=False,
                )
            ],
        )
    m = _CONTENT_RANGE_RE.fullmatch(header_value.strip())
    if not m:
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            "Invalid Content-Range header format",
            errors=[
                ErrorItem(
                    scope=ErrorScope.DOCUMENT,
                    ref_id=doc_id,
                    code=ErrorCode.REQ_INVALID,
                    retryable=False,
                )
            ],
        )

    start = int(m.group(1))
    end = int(m.group(2))
    total = int(m.group(3))

    expected_start = (part_no - 1) * part_size_bytes
    expected_end = min(expected_start + part_size_bytes, total_size) - 1
    expected_len = expected_end - expected_start + 1

    if total != total_size or start != expected_start or end != expected_end:
        raise ApdContractError(
            ErrorCode.REQ_INVALID,
            "Content-Range boundaries do not match declared document part",
            errors=[
                ErrorItem(
                    scope=ErrorScope.DOCUMENT,
                    ref_id=doc_id,
                    code=ErrorCode.REQ_INVALID,
                    retryable=False,
                )
            ],
        )

    if actual_body_len != expected_len:
        raise ApdContractError(
            ErrorCode.UPLOAD_CHECKSUM,
            "Part byte length does not match Content-Range",
            errors=[
                ErrorItem(
                    scope=ErrorScope.DOCUMENT,
                    ref_id=doc_id,
                    code=ErrorCode.UPLOAD_CHECKSUM,
                    retryable=False,
                )
            ],
        )
    return start, end


def sign_pagination_cursor(hmac_key: str, payload: dict[str, Any]) -> str:
    """Create an HMAC-signed opaque pagination cursor bound to principal & query context."""
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    sig = hmac.new(hmac_key.encode("utf-8"), raw, hashlib.sha256).digest()
    token = base64.urlsafe_b64encode(raw).decode("ascii")
    sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii")
    return f"{token}.{sig_b64}"


def verify_pagination_cursor(
    hmac_key: str,
    cursor: str,
    *,
    expected_binding: dict[str, Any],
) -> dict[str, Any]:
    """Verify HMAC signature and principal/permission/filter/sort binding on cursor."""
    try:
        token_b64, sig_b64 = cursor.split(".", 1)
        raw = base64.urlsafe_b64decode(token_b64.encode("ascii"))
        sig = base64.urlsafe_b64decode(sig_b64.encode("ascii"))
    except Exception as exc:
        raise ApdContractError(ErrorCode.REQ_INVALID, "Malformed pagination cursor") from exc

    expected_sig = hmac.new(hmac_key.encode("utf-8"), raw, hashlib.sha256).digest()
    if not hmac.compare_digest(sig, expected_sig):
        raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid pagination cursor signature")

    try:
        decoded = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid pagination cursor payload") from exc

    if not isinstance(decoded, dict):
        raise ApdContractError(ErrorCode.REQ_INVALID, "Invalid pagination cursor structure")

    for k, expected_val in expected_binding.items():
        if decoded.get(k) != expected_val:
            raise ApdContractError(
                ErrorCode.REQ_INVALID,
                "Pagination cursor is no longer valid for current principal or query",
            )
    return decoded


def load_actor_principal(
    session: Session,
    user_id: uuid.UUID,
    *,
    now: datetime | None = None,
) -> ActorPrincipal:
    """Load an ActorPrincipal from `users` and `user_roles` tables."""
    user = session.get(UserModel, user_id)
    if user is None:
        raise ApdContractError(ErrorCode.AUTH_REQUIRED, "Authenticated user not found")

    rows = session.execute(
        sa.select(UserRoleModel, RoleModel.code)
        .join(RoleModel, UserRoleModel.role_id == RoleModel.id)
        .where(UserRoleModel.user_id == user_id)
    ).all()

    check_now = now or datetime.now(UTC)
    if check_now.tzinfo is None:
        check_now = check_now.replace(tzinfo=UTC)

    grants: list[RoleGrant] = []
    for ur, role_code_str in rows:
        role_code = RoleCode(role_code_str)
        allowed_extra = ROLE_EXTRA_PERMISSIONS[role_code]
        extra_perms: set[Permission] = set()
        batch_ids: set[str] = set()
        raw_perms = ur.permissions or []
        if isinstance(raw_perms, list):
            for entry in raw_perms:
                if not isinstance(entry, str):
                    continue
                if entry.startswith("batch:"):
                    bid = entry.split(":", 1)[1].strip()
                    if bid:
                        batch_ids.add(bid)
                    continue
                try:
                    perm = Permission(entry)
                except ValueError:
                    continue
                if perm in allowed_extra:
                    extra_perms.add(perm)

        grants.append(
            RoleGrant(
                grant_id=str(ur.id),
                role=role_code,
                company_id=str(ur.company_id) if ur.company_id else None,
                batch_ids=frozenset(batch_ids),
                permissions=frozenset(extra_perms),
                expires_at=ur.expires_at,
            )
        )

    return ActorPrincipal(
        user_id=str(user.id),
        status=UserStatus(user.status),
        is_service_account=False,
        grants=grants,
    )
