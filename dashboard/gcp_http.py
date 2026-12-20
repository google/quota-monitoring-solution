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

"""Shared GCP ADC ``AuthorizedSession`` factory for dashboard HTTP adapters.

Pure transport helper with zero FastAPI/Starlette imports so both
:mod:`dashboard.authz` and :mod:`dashboard.monitoring_alerts` configure
OAuth2 token auto-refresh, quota-project headers, and connection pooling
consistently.
"""

from __future__ import annotations

import google.auth
import requests
from google.auth.transport import requests as google_requests
from requests.adapters import HTTPAdapter

CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"


def build_authorized_session(
    *,
    quota_project: str = "",
    pool_size: int = 20,
) -> requests.Session:
    """Create a pooled ``AuthorizedSession`` backed by Application Default Credentials."""
    creds, _ = google.auth.default(scopes=[CLOUD_PLATFORM_SCOPE])
    if quota_project and hasattr(creds, "with_quota_project"):
        creds = creds.with_quota_project(quota_project)
    session = google_requests.AuthorizedSession(creds)
    adapter = HTTPAdapter(pool_connections=pool_size, pool_maxsize=pool_size)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session
