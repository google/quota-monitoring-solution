# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Fail-closed CSRF protection for mutating browser requests.

Cookie-authenticated IAP sessions (``auth_source="iap"``) and ambient local dev
sessions (``auth_source="dev"``) are both automatically sent by browsers on
cross-origin requests. Only explicit OIDC ``Authorization: Bearer`` requests
(``auth_source="bearer"``) are exempt from browser CSRF checks.
"""

from __future__ import annotations

import urllib.parse

from fastapi import HTTPException, Request

from .authz import CallerIdentity

CSRF_HEADER_NAME = "x-qms-requested-with"
CSRF_HEADER_VALUE = "fetch"


def _normalize_origin(scheme: str, host: str) -> str:
    """Normalize ``(scheme, host[:port])`` by lowercasing and stripping default ports."""
    clean_scheme = scheme.strip().lower()
    clean_host = host.strip().lower()
    if not clean_scheme or not clean_host:
        return ""
    try:
        parsed = urllib.parse.urlsplit(f"{clean_scheme}://{clean_host}")
    except ValueError:
        return ""
    if (
        parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        return ""
    hostname = parsed.hostname
    if not hostname:
        return ""
    try:
        port = parsed.port
    except ValueError:
        return ""
    if ":" in hostname and not hostname.startswith("["):
        hostname = f"[{hostname}]"
    is_default_port = (clean_scheme == "https" and port == 443) or (
        clean_scheme == "http" and port == 80
    )
    if port is None or is_default_port:
        return f"{clean_scheme}://{hostname}"
    return f"{clean_scheme}://{hostname}:{port}"


def _expected_request_origin(request: Request) -> str:
    """Derive canonical request origin from trusted Cloud Run Host + first X-Forwarded-Proto."""
    raw_proto = request.headers.get("x-forwarded-proto", "")
    first_proto = raw_proto.split(",", 1)[0].strip().lower() if raw_proto else ""
    if first_proto in ("http", "https"):
        scheme = first_proto
    else:
        scope_scheme = str(request.scope.get("scheme") or "").strip().lower()
        if scope_scheme in ("http", "https"):
            scheme = scope_scheme
        else:
            try:
                scheme = request.url.scheme or "https"
            except ValueError:
                return ""
    # Never trust spoofable X-Forwarded-Host; Cloud Run validates the Host header.
    host = request.headers.get("host", "")
    if not host:
        try:
            host = request.url.netloc or ""
        except ValueError:
            return ""
    return _normalize_origin(scheme, host)


def _normalize_origin_header(raw_origin: str) -> str:
    candidate = raw_origin.strip()
    if not candidate or candidate.lower() == "null":
        return ""
    try:
        parsed = urllib.parse.urlsplit(candidate)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return ""
    if parsed.username is not None or parsed.password is not None:
        return ""
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return ""
    return _normalize_origin(parsed.scheme, parsed.netloc)


def verify_write_csrf(request: Request, caller: CallerIdentity) -> None:
    """Reject cross-site or non-AJAX mutating requests unless authenticated via Bearer token."""
    if caller.auth_source == "bearer":
        return

    req_with = (request.headers.get(CSRF_HEADER_NAME) or "").strip()
    if req_with != CSRF_HEADER_VALUE:
        raise HTTPException(
            status_code=403,
            detail="Missing or invalid X-QMS-Requested-With CSRF header.",
        )

    sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sec_fetch_site and sec_fetch_site != "same-origin":
        raise HTTPException(
            status_code=403,
            detail=f"Cross-site write request rejected (Sec-Fetch-Site={sec_fetch_site!r}).",
        )

    raw_origin = request.headers.get("origin")
    if raw_origin is not None:
        normalized_origin = _normalize_origin_header(raw_origin)
        expected_origin = _expected_request_origin(request)
        if not normalized_origin or not expected_origin or normalized_origin != expected_origin:
            raise HTTPException(
                status_code=403,
                detail="Origin mismatch on write request.",
            )
