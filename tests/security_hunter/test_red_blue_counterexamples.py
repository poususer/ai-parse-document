"""白盒红蓝反例体检用例（仅本地内存/临时目录，不触碰外部服务或真实凭据）。

本文件只做两件事：
1. 红队：用源码铁证 + 可复现的最小断言，坐实开源公开前的高危默认密钥/默认账号问题。
2. 蓝队：用极端反例验证上传、鉴权、SSRF、注入等防线确实关闭了常见攻击面。

所有用例均不修改业务源码、不访问数据库/Redis/MinIO、不打印任何真实凭据。
"""

from __future__ import annotations

import io
import uuid
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import jwt
import pytest
from pydantic import ValidationError

from apd.auth.config import AuthSettings
from apd.auth.tokens import JwtService
from apd.contracts import (
    ApdContractError,
    ErrorCode,
    RoleCode,
    UserStatus,
)
from apd.ingest.validation import (
    normalize_media_type_and_validate_filename,
    parse_content_range_header,
    validate_assembled_document_bytes,
)
from apd.policy import (
    AccessContext,
    ActorPrincipal,
    Permission,
    RoleGrant,
    authorize,
)
from apd.runtime.config import RuntimeSettings
from apd.runtime.model_gateway import _validate_target_url
from apd.storage.config import StorageSettings
from apd.storage.crypto import decrypt_bytes, encrypt_bytes

REPO_ROOT = Path(__file__).resolve().parents[2]


def _actor(
    user_id: str = "user-1",
    *,
    grants: list[RoleGrant] | None = None,
) -> ActorPrincipal:
    return ActorPrincipal(
        user_id=user_id,
        status=UserStatus.ACTIVE,
        is_service_account=False,
        grants=grants or [],
    )


# ---------------------------------------------------------------------------
# 修复后正向回归：默认密钥/默认口令不再被接受，安全头与跨域白名单生效
# ---------------------------------------------------------------------------


def test_missing_jwt_secret_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """未注入 APD_JWT_SECRET 时，认证配置必须 fail-fast（不再提供公开默认密钥）。"""
    monkeypatch.delenv("APD_JWT_SECRET", raising=False)
    with pytest.raises(ValidationError):
        AuthSettings()


def test_weak_jwt_secret_is_rejected() -> None:
    """长度不足 32 字符的弱密钥必须被拒绝。"""
    with pytest.raises(ValidationError):
        AuthSettings(jwt_secret="too-short")


def test_jwt_service_accepts_only_an_explicitly_injected_secret() -> None:
    """显式注入高熵密钥后，签发与校验保持可用（密钥不再来自源码默认值）。"""
    settings = AuthSettings(jwt_secret="test-only-jwt-secret-not-for-production-0001")
    service = JwtService(settings)
    now = int(datetime.now(UTC).timestamp())
    payload = {
        "iss": settings.jwt_issuer,
        "aud": settings.access_audience,
        "typ": "access",
        "sub": str(uuid.uuid4()),
        "sid": "test-session",
        "ver": 1,
        "jti": str(uuid.uuid4()),
        "iat": now,
        "exp": now + 3600,
    }
    token = jwt.encode(payload, settings.jwt_secret, algorithm="HS256")
    claims = service.decode_access_token(token)
    assert claims.user_id == payload["sub"]
    assert claims.token_type == "access"


def test_missing_storage_secrets_are_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """未注入 HMAC / 加密密钥时，存储配置必须 fail-fast（不再提供公开默认密钥）。"""
    monkeypatch.delenv("APD_HMAC_KEY", raising=False)
    monkeypatch.delenv("APD_ENCRYPTION_KEY", raising=False)
    with pytest.raises(ValidationError):
        StorageSettings()


def test_storage_settings_work_without_test_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """生产/compose 环境不传 APD_TEST_DATABASE_URL 时，StorageSettings 必须正常初始化。"""
    monkeypatch.delenv("APD_TEST_DATABASE_URL", raising=False)
    settings = StorageSettings()
    assert settings.test_database_url is None
    assert settings.database_url.startswith("postgresql")


def test_encryption_roundtrips_with_an_explicitly_injected_key() -> None:
    """显式注入密钥后对称加解密仍可正常往返（确保修复未破坏数据通道）。"""
    key = "test-only-encryption-key-not-for-production-0001"
    token = encrypt_bytes(key, b"filename-or-pii-mask-payload")
    assert decrypt_bytes(key, token) == b"filename-or-pii-mask-payload"


def test_dev_account_seeding_is_disabled_by_default() -> None:
    """默认不播种账号且无默认口令（本地演示需显式开启并注入独立口令）。"""
    assert RuntimeSettings().seed_dev_accounts is False
    assert AuthSettings().dev_default_password is None


def test_compose_requires_explicit_secrets_and_credentials() -> None:
    """docker compose 不再携带公开固定口令/弱密钥，缺失时以 :? 强制失败。"""
    compose = (REPO_ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert "Dev123456!" not in compose
    assert "APD_DEV_DEFAULT_PASSWORD" not in compose
    assert "local-dev-jwt-secret-change-me" not in compose
    assert "local-dev-hmac-key-change-me" not in compose
    assert "local-dev-enc-key-change-me" not in compose
    assert "APD_JWT_SECRET: ${APD_JWT_SECRET:?APD_JWT_SECRET is required}" in compose
    assert "APD_HMAC_KEY: ${APD_HMAC_KEY:?APD_HMAC_KEY is required}" in compose
    assert "APD_ENCRYPTION_KEY: ${APD_ENCRYPTION_KEY:?APD_ENCRYPTION_KEY is required}" in compose
    assert "POSTGRES_PASSWORD: ${POSTGRES_PASSWORD:?POSTGRES_PASSWORD is required}" in compose
    assert "MINIO_ROOT_PASSWORD: ${MINIO_ROOT_PASSWORD:?MINIO_ROOT_PASSWORD is required}" in compose


def test_security_headers_are_applied_to_responses() -> None:
    """API 统一响应必须携带防点击劫持 / CSP / nosniff 等安全响应头。"""
    from fastapi.testclient import TestClient

    from apd.runtime.api import app as api_app

    client = TestClient(api_app)
    response = client.get("/healthz")
    assert response.headers.get("x-frame-options") == "DENY"
    assert response.headers.get("x-content-type-options") == "nosniff"
    assert response.headers.get("referrer-policy") == "no-referrer"
    csp = response.headers.get("content-security-policy", "")
    assert "default-src 'self'" in csp
    assert "img-src 'self' data: blob:" in csp

    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "Dev123456!" not in env_example
    assert "APD_JWT_SECRET=\n" in env_example or "APD_JWT_SECRET=\r\n" in env_example


def test_cors_allowlist_echoes_only_configured_origins() -> None:
    """出站跨域仅在白名单内回显，未列入的 Origin 不获得 CORS 授权。"""
    from fastapi.testclient import TestClient

    from apd.runtime.api import app as api_app

    api_app.state.allowed_origins = ("http://allowed.example",)
    try:
        client = TestClient(api_app)
        allowed = client.get("/healthz", headers={"Origin": "http://allowed.example"})
        assert allowed.headers.get("access-control-allow-origin") == "http://allowed.example"
        denied = client.get("/healthz", headers={"Origin": "http://evil.example"})
        assert "access-control-allow-origin" not in denied.headers
    finally:
        api_app.state.allowed_origins = ()


# ---------------------------------------------------------------------------
# 蓝队：鉴权与令牌校验防线
# ---------------------------------------------------------------------------


def test_jwt_rejects_none_algorithm_and_wrong_secret() -> None:
    """alg=none 与错误密钥签发的令牌必须被拒绝。"""
    service = JwtService(AuthSettings())
    now = int(datetime.now(UTC).timestamp())
    base = {
        "iss": AuthSettings().jwt_issuer,
        "aud": AuthSettings().access_audience,
        "typ": "access",
        "sub": str(uuid.uuid4()),
        "sid": "s",
        "ver": 1,
        "iat": now,
        "exp": now + 3600,
    }
    none_token = jwt.encode(base, key=None, algorithm="none")
    with pytest.raises(ApdContractError) as exc_none:
        service.decode_access_token(none_token)
    assert exc_none.value.code == ErrorCode.AUTH_REQUIRED

    wrong_token = jwt.encode(base, "attacker-guessed-secret-of-adequate-length", algorithm="HS256")
    with pytest.raises(ApdContractError) as exc_wrong:
        service.decode_access_token(wrong_token)
    assert exc_wrong.value.code == ErrorCode.AUTH_REQUIRED


def test_cross_company_rbac_denied_and_masked_as_not_found() -> None:
    """公司级 OPERATOR 读他公司数据必须被拒（并伪装成 404 防枚举）。"""
    now = datetime.now(UTC)
    scoped = _actor(
        "op-a",
        grants=[RoleGrant(grant_id="g-a", role=RoleCode.OPERATOR, company_id="comp-a")],
    )
    decision = authorize(
        scoped,
        AccessContext(
            permission=Permission.COMPANY_DATA_READ,
            company_id="comp-b",
            now=now,
        ),
    )
    assert not decision.allowed
    assert decision.error_code == ErrorCode.RESOURCE_NOT_FOUND


# ---------------------------------------------------------------------------
# 蓝队：上传与解析防线（路径穿越 / 后缀伪造 / 宏 / 压缩包炸弹 / 越界）
# ---------------------------------------------------------------------------


def test_media_type_and_filename_validation_rejects_containers_macros_and_mismatch() -> None:
    """邮件/压缩包容器、宏扩展名、扩展名与 MIME 不一致必须被拒绝。"""
    blocked_cases = [
        ("application/zip", "archive.zip"),
        ("application/x-tar", "bundle.tar"),
        ("application/pdf", "macro.docm"),
        ("application/pdf", "evil.pdf.exe"),
        ("message/rfc822", "mail.eml"),
        ("application/vnd.ms-outlook", "mail.msg"),
        ("application/x-7z-compressed", "bomb.7z"),
    ]
    for media_type, filename in blocked_cases:
        with pytest.raises(ApdContractError) as exc:
            normalize_media_type_and_validate_filename(media_type, filename, "doc-ref")
        assert exc.value.code == ErrorCode.UPLOAD_FORMAT


def test_media_type_validation_accepts_matching_pdf_filename() -> None:
    """正常匹配的 PDF 上传应通过（确保校验没有误杀合法文件）。"""
    assert (
        normalize_media_type_and_validate_filename("application/pdf", "report.pdf", "doc-ref")
        == "application/pdf"
    )


def test_assembled_document_rejects_macro_office_and_fake_signatures() -> None:
    """OOXML 内含 vbaProject.bin、伪 PDF/PNG 魔数必须被拒绝。"""
    docx = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", "<w:document/>")
        zf.writestr("word/vbaProject.bin", b"MZ-macro")
    with pytest.raises(ApdContractError) as exc:
        validate_assembled_document_bytes(
            buf.getvalue(),
            media_type=docx,
            doc_id="doc-1",
        )
    assert exc.value.code == ErrorCode.UPLOAD_FORMAT

    with pytest.raises(ApdContractError) as exc_pdf:
        validate_assembled_document_bytes(
            b"not-a-real-pdf-content",
            media_type="application/pdf",
            doc_id="doc-2",
        )
    assert exc_pdf.value.code == ErrorCode.UPLOAD_FORMAT

    with pytest.raises(ApdContractError) as exc_png:
        validate_assembled_document_bytes(
            b"\x89PNG-but-fake",
            media_type="image/png",
            doc_id="doc-3",
        )
    assert exc_png.value.code == ErrorCode.UPLOAD_FORMAT


def test_content_range_boundary_and_length_are_enforced() -> None:
    """Content-Range 起点/终点/总长与实际字节长度必须严格一致。"""
    total = 100
    part_size = 8
    with pytest.raises(ApdContractError):
        parse_content_range_header(
            f"bytes 0-{total - 1}/{total}",
            part_no=1,
            total_size=total,
            part_size_bytes=part_size,
            actual_body_len=total - 1,
            doc_id="doc-1",
        )
    # 非法区间（起点越界）也必须被拒绝。
    with pytest.raises(ApdContractError):
        parse_content_range_header(
            f"bytes 999-{total - 1}/{total}",
            part_no=1,
            total_size=total,
            part_size_bytes=part_size,
            actual_body_len=1,
            doc_id="doc-1",
        )


# ---------------------------------------------------------------------------
# 蓝队：注入 / SSRF / 脱敏防线
# ---------------------------------------------------------------------------


def test_sort_spec_rejects_sql_injection_attempts() -> None:
    """排序字段采用白名单，注入负载必须被拒绝。"""
    from apd.contracts.api import resolve_sort_spec

    with pytest.raises(ApdContractError) as exc:
        resolve_sort_spec("/batches", "status; DROP TABLE upload_batches;--")
    assert exc.value.code == ErrorCode.REQ_INVALID


def test_opaque_id_rejects_traversal_and_expression_sequences() -> None:
    """OpaqueId 拒绝路径穿越、URL、表达式与脚本片段。"""
    from apd.contracts.base import validate_opaque_id

    for bad in ["../x", "a/b", "a\\b", "x$(cmd)", "<script>", "javascript:alert(1)", "http://x"]:
        with pytest.raises(ValueError):
            validate_opaque_id(bad)


def test_model_gateway_url_allowlist_blocks_ssrf() -> None:
    """出站模型 URL 必须受 scheme + 主机名白名单约束（云元数据地址等被拒绝）。"""
    with pytest.raises(ApdContractError) as exc:
        _validate_target_url(RuntimeSettings(external_model_url="http://169.254.169.254/latest/meta-data"))
    assert exc.value.code == ErrorCode.POLICY_EGRESS_DENIED

    with pytest.raises(ApdContractError) as exc_ftp:
        _validate_target_url(RuntimeSettings(external_model_url="ftp://evil.invalid/x"))
    assert exc_ftp.value.code == ErrorCode.POLICY_EGRESS_DENIED

    allowed = _validate_target_url(RuntimeSettings(external_model_url="http://127.0.0.1:9/x"))
    assert allowed == "http://127.0.0.1:9/x"


def test_audit_context_sanitization_strips_credential_keys() -> None:
    """写入审计上下文前必须剥除凭据/令牌等敏感键，避免二次泄漏。"""
    from apd.auth.envelope import sanitize_audit_context

    cleaned = sanitize_audit_context(
        {
            "permission": "company_data.read",
            "password": "s3cret",
            "access_token": "jwt",
            "nested": {"credential": "x", "ok": "kept"},
        }
    )
    assert "password" not in cleaned
    assert "access_token" not in cleaned
    assert "credential" not in cleaned["nested"]
    assert cleaned["permission"] == "company_data.read"
    assert cleaned["nested"]["ok"] == "kept"
