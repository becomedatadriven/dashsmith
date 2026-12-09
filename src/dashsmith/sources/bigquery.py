"""BigQuery over the REST API (standard SQL), rows as JSON objects, under a per-query bytes-billed cap.

Needs the `bigquery` extra: pip install "dashsmith[bigquery]".
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

from dashsmith.sources.base import QueryError, Source, SourceConfigError, option

API = "https://bigquery.googleapis.com/bigquery/v2"
SCOPES = ["https://www.googleapis.com/auth/bigquery"]


def job_label(value: str) -> str:
    """A BigQuery label value: lowercase letters, digits, - and _, at most 63 characters."""
    return re.sub(r"[^a-z0-9_-]", "_", value.lower())[:63]


def convert(field: dict, value):
    """One cell of a REST response ({"v": ...}) as a JSON value of the field's type."""
    if value is None:
        return None
    if field.get("mode") == "REPEATED":
        return [convert({**field, "mode": "NULLABLE"}, item["v"]) for item in value]
    kind = field["type"]
    if kind in ("RECORD", "STRUCT"):
        return {f["name"]: convert(f, cell["v"]) for f, cell in zip(field["fields"], value["f"], strict=True)}
    if kind in ("INTEGER", "INT64"):
        return int(value)
    if kind in ("FLOAT", "FLOAT64", "NUMERIC", "BIGNUMERIC"):
        return float(value)
    if kind in ("BOOLEAN", "BOOL"):
        return value == "true"
    if kind == "TIMESTAMP":
        return datetime.fromtimestamp(float(value), UTC).isoformat()
    return value


def to_rows(schema: dict, rows: list[dict]) -> list[dict]:
    fields = schema["fields"]
    return [{f["name"]: convert(f, cell["v"]) for f, cell in zip(fields, row["f"], strict=True)} for row in rows]


class BigQuery(Source):
    """Options: credentials_json (a service-account key as a JSON string), project (defaults to the key's
    project_id), location, max_bytes_billed (50 GB: a query over it fails instead of billing more),
    timeout (900 s). Jobs carry the labels app=dashsmith and dataset=<dashboard>_<dataset>."""

    type = "bigquery"
    requires = ("google.oauth2", "bigquery")

    def __init__(self, name: str, credentials: dict, project: str, location: str, max_bytes_billed: int, timeout: int):
        super().__init__(name)
        try:
            import google.auth.transport.requests
            import httpx
            from google.oauth2 import service_account
        except ImportError as exc:  # pragma: no cover - depends on the install
            raise SourceConfigError('BigQuery needs the bigquery extra: pip install "dashsmith[bigquery]"') from exc
        self._request = google.auth.transport.requests.Request
        self._credentials = service_account.Credentials.from_service_account_info(credentials, scopes=SCOPES)
        self.project = project
        self.location = location
        self.max_bytes_billed = max_bytes_billed
        self.timeout = timeout
        self._httpx = httpx
        self._client = httpx.Client(timeout=httpx.Timeout(timeout + 60, connect=10))

    @classmethod
    def from_config(cls, name: str, options: dict[str, Any]) -> BigQuery:
        raw = option(options, "credentials_json", name)
        try:
            credentials = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise SourceConfigError(f"source '{name}': credentials_json is not valid JSON") from exc
        return cls(
            name,
            credentials=credentials,
            project=option(options, "project", name, default=credentials.get("project_id", "")),
            location=option(options, "location", name, default=""),
            max_bytes_billed=option(options, "max_bytes_billed", name, default=50 * 10**9, cast=int),
            timeout=option(options, "timeout", name, default=900, cast=int),
        )

    def _headers(self) -> dict:
        if not self._credentials.valid:
            self._credentials.refresh(self._request())
        return {"Authorization": f"Bearer {self._credentials.token}"}

    def _call(self, method: str, url: str, **kwargs) -> dict:
        try:
            response = self._client.request(method, url, headers=self._headers(), **kwargs)
        except self._httpx.HTTPError as exc:
            raise QueryError(f"BigQuery unreachable: {exc}") from exc
        body = response.json() if response.content else {}
        if response.status_code != 200 or "errorResult" in body.get("status", {}):
            error = body.get("error") or body.get("status", {}).get("errorResult") or {}
            raise QueryError(f"BigQuery: {error.get('message', response.text[:2000])}")
        return body

    def query(self, sql: str, label: str) -> list[dict[str, Any]]:
        return [row for batch in self.stream(sql, label) for row in batch]

    def stream(self, sql: str, label: str, batch_rows: int = 10_000) -> Iterator[list[dict[str, Any]]]:
        """The result page by page, each page at most `batch_rows` rows."""
        request = {
            "query": sql,
            "useLegacySql": False,
            "maximumBytesBilled": str(self.max_bytes_billed),
            "timeoutMs": 60_000,
            "maxResults": batch_rows,
            "labels": {"app": "dashsmith", "dataset": job_label(label)},
        }
        if self.location:
            request["location"] = self.location
        body = self._call("POST", f"{API}/projects/{self.project}/queries", json=request)
        job = body["jobReference"]
        deadline = time.monotonic() + self.timeout
        while True:
            if body.get("jobComplete"):
                if body.get("rows"):
                    yield to_rows(body["schema"], body["rows"])
                if not body.get("pageToken"):
                    return
            elif time.monotonic() > deadline:
                raise QueryError(f"BigQuery job {job['jobId']} still running after {self.timeout}s")
            params = {"location": job.get("location"), "timeoutMs": 60_000, "maxResults": batch_rows}
            if body.get("pageToken"):
                params["pageToken"] = body["pageToken"]
            schema = body.get("schema")
            body = self._call("GET", f"{API}/projects/{self.project}/queries/{job['jobId']}", params=params)
            body.setdefault("schema", schema)

    def close(self) -> None:
        self._client.close()
