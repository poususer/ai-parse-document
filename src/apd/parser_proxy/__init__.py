"""External parser proxy package (zero-egress guard + approved commercial API client)."""

from apd.parser_proxy.app import create_parser_proxy_app, create_parser_proxy_router
from apd.parser_proxy.config import ParserProxySettings, get_parser_proxy_settings
from apd.parser_proxy.service import ParserProxyService
from apd.parser_proxy.vendors import ExternalParserVendor, HttpExternalParserVendor

__all__ = [
    "ExternalParserVendor",
    "HttpExternalParserVendor",
    "ParserProxyService",
    "ParserProxySettings",
    "create_parser_proxy_app",
    "create_parser_proxy_router",
    "get_parser_proxy_settings",
]
