"""Wave 1 native parsing, 10-class routing, visual skip, and credential redaction."""

from apd.parsing.adapter import (
    AuditHook,
    InMemoryObjectStore,
    LocalParserAdapter,
    UnsupportedPackageExpander,
)
from apd.parsing.classifier import (
    PageClassificationResult,
    classify_page_text,
    merge_page_classifications,
    pre_classify_image_metadata,
)
from apd.parsing.common import (
    ImagePreClassifier,
    OcrBackend,
    ParsedOcrElement,
    ParsedOcrPage,
    TD3MrzResult,
    build_table_html,
    compute_mrz_check_digit,
    filter_dl_back_return_address,
    normalize_bbox,
    normalize_rotation,
    parse_and_verify_td3_mrz,
)
from apd.parsing.decoders import (
    AamvaDlBackResult,
    DefaultSpecializedDecoder,
    parse_aamva_pdf417,
)
from apd.parsing.external import ProxyExternalParserAdapter
from apd.parsing.image_parser import SpecializedDecoder
from apd.parsing.office_parser import parse_docx_bytes, parse_xlsx_bytes
from apd.parsing.redaction import (
    ISOLATED_TOKEN,
    REDACTED_TOKEN,
    REDACTION_RULE_VERSION,
    CleanResult,
    CredentialCleaner,
    CredentialIsolationError,
    clean_credentials,
    detect_credentials,
    normalize_separators,
)

__all__ = [
    "ISOLATED_TOKEN",
    "REDACTED_TOKEN",
    "REDACTION_RULE_VERSION",
    "AamvaDlBackResult",
    "AuditHook",
    "CleanResult",
    "CredentialCleaner",
    "CredentialIsolationError",
    "DefaultSpecializedDecoder",
    "ImagePreClassifier",
    "InMemoryObjectStore",
    "LocalParserAdapter",
    "OcrBackend",
    "PageClassificationResult",
    "ParsedOcrElement",
    "ParsedOcrPage",
    "ProxyExternalParserAdapter",
    "SpecializedDecoder",
    "TD3MrzResult",
    "UnsupportedPackageExpander",
    "build_table_html",
    "classify_page_text",
    "clean_credentials",
    "compute_mrz_check_digit",
    "detect_credentials",
    "filter_dl_back_return_address",
    "merge_page_classifications",
    "normalize_bbox",
    "normalize_rotation",
    "normalize_separators",
    "parse_aamva_pdf417",
    "parse_and_verify_td3_mrz",
    "parse_docx_bytes",
    "parse_xlsx_bytes",
    "pre_classify_image_metadata",
]
