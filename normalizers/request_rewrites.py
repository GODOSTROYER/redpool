# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Asama Inc.

"""Request rewrite rules: map client request paths to backend paths and response URI rewrites.

Vendor-specific modules (e.g. normalizers/systems/pci_devices/hpe.py) register rules
so that when a client requests a canonical path (e.g. Systems/1/PCIeDevices), the proxy
can fetch a different backend path (e.g. Chassis/{id}/PCIeDevices) and rewrite all URIs in
the response so the client sees the canonical path. This keeps URL routing and rewrite
logic in the normalizer module structure instead of proxy.py.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Any, Callable, List, Optional, Protocol, Tuple
from urllib.parse import unquote_plus

from redpool.responses import header_safe, redfish_error_body

from .vendor_id import canonical_server_vendor


class InvalidRewriteResponse(ValueError):
    """A backend response cannot represent the requested resource."""


class FetchOriginal(Enum):
    """The hook verified a native resource at the original request path."""

    FETCH = auto()


FETCH_ORIGINAL = FetchOriginal.FETCH


def rewrite_response_body(
    data: Any,
    from_prefix: str,
    to_prefix: str,
) -> Any:
    """Recursively rewrite prefixes, keeping continuation queries opaque."""
    if isinstance(data, dict):
        rewritten = {}
        for key, value in data.items():
            if (
                isinstance(key, str)
                and key.endswith("@odata.nextLink")
                and isinstance(value, str)
            ):
                # A token may itself contain the backend path.
                path, sep, query = value.partition("?")
                rewritten[key] = path.replace(from_prefix, to_prefix) + sep + query
            else:
                rewritten[key] = rewrite_response_body(value, from_prefix, to_prefix)
        return rewritten
    if isinstance(data, list):
        return [rewrite_response_body(item, from_prefix, to_prefix) for item in data]
    if isinstance(data, str) and from_prefix in data:
        return data.replace(from_prefix, to_prefix)
    return data


def sdk_page_query(query: str) -> str:
    """The Redfish SDK collapses // across the whole URL, including tokens."""
    return query.replace("//", "%2F%2F")


def filter_page_query(query: str) -> str:
    """Remove local options without changing opaque tokens or their order."""
    parts = []
    for part in query.partition("#")[0].split("&"):
        key, _, value = part.partition("=")
        key = unquote_plus(key)
        if not part or key in ("$select", "$expand"):
            continue
        # JSON is already the proxy's representation. Requesting it doesn't
        # indicate a continuation or constrain collection membership.
        if key == "$format":
            media_type = unquote_plus(value).partition(";")[0].strip().lower()
            if media_type in ("json", "application/json"):
                continue
        parts.append(part)
    # A lone numeric cache buster is not a cursor. Never strip it from
    # a multi-part continuation where the controller may need every byte.
    if len(parts) == 1:
        key, _, value = parts[0].partition("=")
        if unquote_plus(key).lower() in ("_", "cachebust", "cachebuster"):
            value = unquote_plus(value)
            if value.isascii() and value.isdecimal():
                return ""
    return "&".join(parts)


@dataclass
class RewriteFailure:
    """First failed required read on this controller during one GET attempt."""

    status: int | None = None
    headers: dict[str, str] = field(default_factory=dict)

    def record(self, status: int, response: Any = None) -> None:
        """Snapshot only retry guidance. The caller still owns the response."""
        if self.status is not None or not (
            status in (401, 403, 429) or 500 <= status < 600
        ):
            return
        self.status = status
        getter = getattr(response, "getheader", None)
        if not callable(getter):
            return
        for name in ("Retry-After", "WWW-Authenticate"):
            if name == "WWW-Authenticate" and status not in (401, 403):
                continue
            value = getter(name) or getter(name.lower())
            if isinstance(value, str) and (safe := header_safe(value)):
                self.headers[name] = safe

    def as_error(self) -> tuple[dict[str, Any], int, dict[str, str]]:
        """A required controller read failed or could not identify a safe route."""
        body = redfish_error_body("A required backend resource was unavailable.")
        return body, self.status or 502, self.headers


class PrepareGet(Protocol):
    def __call__(
        self, client: Any, path: str, *, page_query: str, failure: RewriteFailure
    ) -> tuple[tuple[str, str, str], Any] | None: ...


@dataclass(frozen=True)
class RewriteCall:
    """What the proxy resolved for one rewritten request, passed to the rule hooks."""

    client: Any
    path: str
    backend_path: str
    from_prefix: str
    to_prefix: str
    page_query: str = ""
    failure: RewriteFailure = field(default_factory=RewriteFailure, compare=False)

    @property
    def is_page(self) -> bool:
        return bool(self.page_query)


@dataclass(frozen=True)
class RequestRewriteRule:
    """Concrete request rewrite rule.

    Optional hooks allow vendor-specific logic without proxy knowing the vendor:
    - resolve_backend: (client, path) -> (backend_path, from_prefix, to_prefix); overrides default when present.
    - on_backend_error: (call, status) -> (body, status) or None. On a 404
      for a different backend path, FETCH_ORIGINAL requests one native GET.
    - after_200_merge: (call, body) -> body (merge/enrich before rewrite).
    - should_normalize_single: (path, backend_path) -> bool (whether to run single-resource normalizer).
    - allow_fallback: retry the original URL if the rule cannot serve a response.
      Disable to preserve unhandled failures from the resolved backend.
    - forward_page_query: forward opaque continuation parameters. Keep
      $select, $expand and JSON $format local so hooks receive complete documents.
      Hooks see the forwarded query without the leading '?' in call.page_query.
    - prepare_get: resolve the backend with its filtered page query. A probe
      of that exact URL may hand its response to the proxy, which releases it.
      Record failed required reads in failure, also available as call.failure.
      Return None if no route can be used safely. The proxy reports that
      failure with the same retry handling as an unsuccessful GET.
    """

    vendor: str
    matches: Callable[[str], bool]
    get_backend_path: Callable[[str], str]
    get_response_rewrite: Callable[[str], Tuple[str, str]]
    resolve_backend: Optional[Callable[[Any, str], Tuple[str, str, str]]] = None
    on_backend_error: Optional[
        Callable[[RewriteCall, int], Tuple[Any, int] | FetchOriginal | None]
    ] = None
    after_200_merge: Optional[Callable[[RewriteCall, Any], Any]] = None
    should_normalize_single: Optional[Callable[[str, str], bool]] = None
    allow_fallback: bool = True
    forward_page_query: bool = False
    prepare_get: Optional[PrepareGet] = None

    def resolve(self, client: Any, path: str) -> Tuple[str, str, str]:
        """Look up a backend without transferring any response to the caller."""
        if self.resolve_backend is not None and client is not None:
            return self.resolve_backend(client, path)
        return self.get_backend_path(path), *self.get_response_rewrite(path)

    def page_query(self, query: str) -> str:
        """Preserve opaque continuation tokens exactly as the client sent them."""
        return filter_page_query(query) if self.forward_page_query else ""

    def resolve_error(
        self, call: RewriteCall, status: int
    ) -> tuple[Any, int, dict[str, str]] | FetchOriginal | None:
        """A missing route may need a dependency that failed before or during the hook."""
        failure = call.failure
        result = None
        if self.on_backend_error is not None and not (
            status == 404 and failure.status is not None
        ):
            decision = self.on_backend_error(call, status)
            if isinstance(decision, FetchOriginal):
                if failure.status is None:
                    return decision
            else:
                result = decision
        if status == 404 and failure.status is not None:
            if result is None:
                return failure.as_error()
            if result[1] == failure.status:
                return (*result, failure.headers)
        return (*result, {}) if result is not None else None


_rules: List[RequestRewriteRule] = []


def register_request_rewrite(rule: RequestRewriteRule) -> None:
    """Register a request rewrite rule (called from vendor modules at import time)."""
    _rules.append(rule)


def match_request_rewrite(vendor: str, path: str) -> RequestRewriteRule | None:
    """Find the rule before making any request with an authenticated client."""
    if not _rules:
        # Import full chassis tree too: HPE and Lenovo Ports rules and other rules register
        # from chassis modules, not only from ``systems`` (e.g. pci_devices/hpe.py alone
        # would populate _rules and skip chassis forever).
        import importlib

        importlib.import_module("normalizers.systems")
        importlib.import_module("normalizers.chassis")
    vendor = canonical_server_vendor(vendor)
    for rule in _rules:
        if canonical_server_vendor(rule.vendor) != vendor:
            continue
        if rule.matches(path):
            return rule
    return None


def get_request_rewrite(
    vendor: str,
    path: str,
    client: Any = None,
) -> Optional[Tuple[str, str, str, RequestRewriteRule]]:
    """Return (backend_path, from_prefix, to_prefix, rule) for a path lookup."""
    rule = match_request_rewrite(vendor, path)
    if rule is None:
        return None
    return (*rule.resolve(client, path), rule)
