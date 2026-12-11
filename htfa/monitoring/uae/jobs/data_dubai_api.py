"""Bounded, rate-limited Data Dubai CSV acquisition. No publication or logging of rows."""
from __future__ import annotations

import csv
import hashlib
import json
import os
import sqlite3
import tempfile
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import requests

from .refresh_policy import retry_delay
from .verify_data_dubai_access import BASE_URLS, DATASETS, HEALTH_PATH, TOKEN_PATH

# The existing DED aggregator prefers the legal-form descriptor, not the
# commerce-register type. Preserve both so the old aggregation is unchanged.
FIELDS = {name: tuple(fields) for name, (_, _, fields) in DATASETS.items()}
FIELDS["ded"] += ("legal_type_desc_en",)
DATE_FIELDS = {"ded": "issue_date", "dld": "instance_date", "dubai_customs_air": "createddate"}


class ApiError(RuntimeError):
    pass


class ApiClient:
    def __init__(self, session, *, environment, identifier="", client_id="", client_secret="", access_token=""):
        if environment not in BASE_URLS or not (
            access_token.strip() if environment == "PROD" else all((identifier, client_id, client_secret))
        ):
            raise ApiError("Missing environment-specific Data Dubai configuration")
        self.session = session
        self.environment = environment
        self.access_token = access_token.strip() if environment == "PROD" else ""
        self.base = BASE_URLS[environment]
        self.identifier = identifier
        self.client_id = client_id
        self.client_secret = client_secret
        self.token = None
        self.expires = 0.0
        self.last_request = 0.0

    @classmethod
    def from_environment(cls, session):
        return cls(session, environment=os.environ.get("DATA_DUBAI_ENV", "STG"),
                   identifier=os.environ.get("DATA_DUBAI_IDENTIFIER", ""),
                   client_id=os.environ.get("DATA_DUBAI_API_KEY", ""),
                   client_secret=os.environ.get("DATA_DUBAI_API_SECRET", ""),
                   access_token=os.environ.get("DATA_DUBAI_PROD_ACCESS_TOKEN", ""))

    def _request(self, method, path, **kwargs):
        # A production credential is shared across all dataset scans. Keep a
        # conservative inter-request interval and a bounded cumulative cooldown.
        interval = 3.0 if self.environment == "PROD" else 1.1
        retry_budget = 300.0
        for attempt in range(5):
            time.sleep(max(0.0, interval - (time.monotonic() - self.last_request)))
            self.last_request = time.monotonic()
            try:
                response = self.session.request(method, self.base + path,
                    timeout=30, allow_redirects=False, **kwargs)
            except requests.RequestException as exc:
                if attempt >= 2:
                    raise ApiError(f"Data Dubai network failure ({type(exc).__name__})") from None
                time.sleep(2 ** attempt)
                continue
            if response.status_code in {429, 500, 502, 503, 504} and attempt < 4:
                delay = retry_delay(response.headers.get("Retry-After", ""), attempt,
                                    now=datetime.now(timezone.utc), budget_seconds=retry_budget)
                if delay is None:
                    raise ApiError(f"Data Dubai HTTP {response.status_code}: retry interval exceeds request budget")
                retry_budget -= delay
                time.sleep(delay)
                continue
            if response.status_code != 200:
                if response.status_code == 429:
                    # Report only safe numeric quota metadata, never body,
                    # credentials, request URL or arbitrary response headers.
                    hints = []
                    for name in ("Retry-After", "X-RateLimit-Limit",
                                 "X-RateLimit-Remaining", "X-RateLimit-Reset",
                                 "RateLimit-Limit", "RateLimit-Remaining", "RateLimit-Reset"):
                        value = str(response.headers.get(name, "")).strip()
                        if value.isascii() and value.isdecimal() and len(value) <= 15:
                            hints.append(f"{name}={value}")
                    suffix = "; " + ", ".join(hints) if hints else "; quota/reset not advertised"
                    raise ApiError("Data Dubai HTTP 429" + suffix)
                raise ApiError(f"Data Dubai HTTP {response.status_code}")
            try:
                body = response.json(parse_float=Decimal)
            except ValueError:
                raise ApiError("Data Dubai returned invalid JSON") from None
            if not isinstance(body, dict) or body.get("success") is False or any(
                body.get(k) for k in ("Exception", "exception", "fault", "error")
            ):
                raise ApiError("Data Dubai returned an error envelope")
            return body
        raise ApiError("Data Dubai request retry budget exhausted")

    def authenticate(self):
        if self.environment == "PROD":
            self.token = self.access_token
            self.expires = float("inf")
            return
        payload = self._request("POST", TOKEN_PATH,
            headers={"x-DDA-SecurityApplicationIdentifier": self.identifier, "Content-Type": "application/json"},
            json={"grant_type": "client_credentials", "client_id": self.client_id, "client_secret": self.client_secret})
        token = payload.get("access_token")
        if not isinstance(token, str) or not token:
            raise ApiError("Data Dubai token missing")
        try:
            expires = int(payload.get("expires_in", 3600))
        except (ValueError, TypeError):
            raise ApiError("Invalid token lifetime") from None
        if expires <= 0:
            raise ApiError("Invalid token lifetime")
        self.token = token
        self.expires = time.monotonic() + min(3000, max(1, expires - 60))
        health = self._request("GET", HEALTH_PATH, headers=self._headers())
        if health.get("status") != "success":
            raise ApiError("Data Dubai health check failed")

    def _headers(self):
        if self.environment == "PROD":
            return {"x-gateway-apikey": self.token, "Accept": "application/json"}
        return {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}

    def page(self, source, *, page, page_size=1000, order_by=None, order_dir="asc", filter_expr=None):
        route, key, _ = DATASETS[source]
        if not 1 <= page_size <= 1000 or page < 1 or order_dir not in {"asc", "desc"}:
            raise ValueError("Invalid page parameters")
        order_by = order_by or key
        if order_by not in FIELDS[source]:
            raise ValueError("Invalid sort column")
        if not self.token or time.monotonic() >= self.expires:
            self.authenticate()
        if self.environment == "PROD":
            # Documented limit/offset; project required attributes locally.
            params = {"limit": page_size, "offset": (page - 1) * page_size,
                      "order_by": order_by, "order_dir": order_dir}
        else:
            params = {"page": page, "pageSize": page_size, "order_by": order_by,
                      "order_dir": order_dir, "column": ",".join(FIELDS[source])}
        if filter_expr is not None:
            params["filter"] = filter_expr
        if self.environment == "PROD":
            rows = self._production_rows(route, params)
        else:
            rows = self._request("GET", "/open/" + route, headers=self._headers(), params=params).get("results")
        if not isinstance(rows, list) or len(rows) > page_size:
            raise ApiError("Invalid Data Dubai results page")
        for row in rows:
            if not isinstance(row, dict) or any(field not in row for field in FIELDS[source]):
                raise ApiError("Missing required Data Dubai fields")
            if row[key] in (None, "") or any(isinstance(row[field], (list, dict)) for field in FIELDS[source]):
                raise ApiError("Invalid Data Dubai primary key or scalar field")
        return [{field: row[field] for field in FIELDS[source]} for row in rows]

    def _production_rows(self, route, params):
        """Keep the original logical offset even when a timed-out page is split."""
        try:
            payload = self._request("GET", "/open/" + route, headers=self._headers(), params=params)
            rows = payload.get("results")
            if not isinstance(rows, list) or len(rows) > params["limit"]:
                raise ApiError("Invalid Data Dubai results page")
            return rows
        except ApiError as exc:
            if not str(exc).startswith("Data Dubai network failure") or params["limit"] <= 10:
                raise
        size = params["limit"]
        half = size // 2
        first = self._production_rows(route, dict(params, limit=half))
        if len(first) != half:
            return first
        return first + self._production_rows(
            route, dict(params, offset=params["offset"] + half, limit=size - half)
        )


def _digest(rows):
    return hashlib.sha256(json.dumps(rows, sort_keys=True, default=str,
                                     ensure_ascii=False).encode()).hexdigest()


def download_csv(client, source, destination, *, page_size=1000, max_pages=2000,
                 sample_pages=None, order_dir="asc", filter_expr=None):
    """Stream to a temporary file; reject duplicate keys, capped scans and changed endpoints.

    Full mode requires an explicit empty terminal page and stable first/last
    pages. These checks are necessary but do not establish authoritative total
    row count or production readiness. Sample mode never claims completeness.
    """
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not 1 <= max_pages <= 20000 or (sample_pages is not None and not 1 <= sample_pages <= max_pages):
        raise ValueError("Invalid scan budget")
    key = DATASETS[source][1]
    query = {"filter_expr": filter_expr} if filter_expr is not None else {}
    total = 0
    terminal = False
    first_digest = last_digest = None
    last_page = 0
    with tempfile.TemporaryDirectory(prefix=".data-dubai-", dir=destination.parent) as scratch:
        staged = Path(scratch) / "snapshot.csv"
        with sqlite3.connect(Path(scratch) / "keys.sqlite") as keys, staged.open("w", encoding="utf-8", newline="") as out:
            keys.execute("CREATE TABLE seen (key TEXT PRIMARY KEY) WITHOUT ROWID")
            writer = csv.DictWriter(out, fieldnames=FIELDS[source], extrasaction="ignore")
            writer.writeheader()
            for page in range(1, (sample_pages or max_pages) + 1):
                rows = client.page(source, page=page, page_size=page_size, order_dir=order_dir, **query)
                if page % 100 == 0:
                    print(json.dumps({"source": source, "scan_pages": page, "rows_before_page": total}), flush=True)
                if not rows:
                    terminal = True
                    break
                if first_digest is None:
                    first_digest = _digest(rows)
                last_digest, last_page = _digest(rows), page
                try:
                    keys.executemany("INSERT INTO seen VALUES (?)", [(str(row[key]),) for row in rows])
                    keys.commit()
                except sqlite3.IntegrityError:
                    raise ApiError("Duplicate primary key across or within pages") from None
                writer.writerows(rows)
                total += len(rows)
                if (sample_pages is None and len(rows) < page_size
                        and getattr(client, "environment", None) == "PROD"):
                    # Test the exact next offset, not the next nominal page:
                    # a server-side limit cap can otherwise silently skip records.
                    if client.page(source, page=total + 1, page_size=1, order_dir=order_dir, **query):
                        raise ApiError("Nonempty exact offset after short page")
            if not total:
                raise ApiError("No Data Dubai records")
            if sample_pages is None:
                if not terminal:
                    raise ApiError("Scan page budget exhausted before empty terminal page")
                for page, expected in ((1, first_digest), (last_page, last_digest)):
                    rows = client.page(source, page=page, page_size=page_size, order_dir=order_dir, **query)
                    if _digest(rows) != expected:
                        raise ApiError("Snapshot changed during scan")
                if client.page(source, page=last_page + 1, page_size=page_size, order_dir=order_dir, **query):
                    raise ApiError("Terminal page changed during scan")
        os.replace(staged, destination)
    return {"source": source, "rows": total, "pages": last_page, "page_size": page_size,
            "sample_only": sample_pages is not None, "terminal_empty_page": terminal,
            "publication_permitted": False}
