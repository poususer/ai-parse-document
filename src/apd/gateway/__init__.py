"""Governed ModelGateway package: prompt registry, strict JSON schema, transport, masking."""

from apd.gateway.prompts import (
    InMemoryPromptRegistry,
    PostgresPromptRegistry,
    PromptDefinition,
    PromptRegistry,
    assemble_structured_prompt,
    compute_prompt_digest,
    escape_untrusted_text,
    register_default_prompts,
)
from apd.gateway.schema import ModelSchemaValidationError, parse_and_validate_model_output
from apd.gateway.service import (
    GovernedModelGateway,
    InMemoryModelCallRecorder,
    ModelCallRecord,
    ModelCallRecorder,
    PostgresModelCallRecorder,
)
from apd.gateway.transport import (
    CallableModelTransport,
    HttpModelTransport,
    ModelTransport,
    ModelTransportResponse,
)

__all__ = [
    "CallableModelTransport",
    "GovernedModelGateway",
    "HttpModelTransport",
    "InMemoryModelCallRecorder",
    "InMemoryPromptRegistry",
    "ModelCallRecord",
    "ModelCallRecorder",
    "ModelSchemaValidationError",
    "ModelTransport",
    "ModelTransportResponse",
    "PostgresModelCallRecorder",
    "PostgresPromptRegistry",
    "PromptDefinition",
    "PromptRegistry",
    "assemble_structured_prompt",
    "compute_prompt_digest",
    "escape_untrusted_text",
    "parse_and_validate_model_output",
    "register_default_prompts",
]
