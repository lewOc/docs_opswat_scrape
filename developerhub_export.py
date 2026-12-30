#!/usr/bin/env python3
"""Export DeveloperHub documentation pages to an organised local tree.

Public projects can be discovered and downloaded without authentication.
Unless --public-only is set, DEVELOPERHUB_TOKEN enables account-wide discovery
and authenticated page exports with a public fallback for individual pages.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import fnmatch
import hashlib
import http.client
import json
import os
import re
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen


API_ROOT = "https://api.developerhub.io"
USER_AGENT = "developerhub-export/1.0"
RETRYABLE_STATUSES = {408, 425, 429, 500, 502, 503, 504}


class ExportError(RuntimeError):
    """A recoverable or fatal export error with a useful message."""


class HTTPStatusError(ExportError):
    def __init__(self, url: str, status: int, body: bytes = b"") -> None:
        detail = body[:300].decode("utf-8", errors="replace").strip()
        super().__init__(f"HTTP {status} for {url}" + (f": {detail}" if detail else ""))
        self.url = url
        self.status = status
        self.body = body


class ThrottledClient:
    def __init__(
        self,
        token: str | None,
        delay: float,
        timeout: float,
        retries: int,
    ) -> None:
        self.token = token
        self.delay = max(0.0, delay)
        self.timeout = timeout
        self.retries = retries
        self._throttle_lock = threading.Lock()
        self._last_request = 0.0
        self._cancelled = threading.Event()

    def cancel(self) -> None:
        """Wake retry waits so an interrupted export can stop promptly."""
        self._cancelled.set()

    def _wait(self, seconds: float, message: str) -> None:
        seconds = max(0.0, seconds)
        print(message, file=sys.stderr, flush=True)
        deadline = time.monotonic() + seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            if self._cancelled.wait(min(60.0, remaining)):
                raise ExportError("Request cancelled")
            remaining = deadline - time.monotonic()
            if remaining > 0:
                print(
                    f"Still waiting before retry; {remaining:.0f}s remaining...",
                    file=sys.stderr,
                    flush=True,
                )

    @staticmethod
    def _retry_after(value: str | None, fallback: float) -> float:
        if not value:
            return fallback
        try:
            return max(0.0, float(value))
        except ValueError:
            try:
                retry_at = parsedate_to_datetime(value)
                return max(0.0, retry_at.timestamp() - time.time())
            except (TypeError, ValueError, OverflowError):
                return fallback

    def _throttle(self) -> None:
        if self.delay <= 0:
            return
        with self._throttle_lock:
            remaining = self.delay - (time.monotonic() - self._last_request)
            if remaining > 0:
                time.sleep(remaining)
            self._last_request = time.monotonic()

    def get_bytes(
        self,
        url: str,
        *,
        accept: str = "application/json",
        authenticated: bool = False,
    ) -> tuple[bytes, dict[str, str]]:
        headers = {"Accept": accept, "User-Agent": USER_AGENT}
        if authenticated:
            if not self.token:
                raise ExportError(f"Authentication is required for {url}")
            headers["Authorization"] = f"Bearer {self.token}"

        last_error: Exception | None = None
        for attempt in range(self.retries + 1):
            if self._cancelled.is_set():
                raise ExportError("Request cancelled")
            self._throttle()
            request = Request(url, headers=headers, method="GET")
            try:
                with urlopen(request, timeout=self.timeout) as response:
                    return response.read(), {k.lower(): v for k, v in response.headers.items()}
            except HTTPError as exc:
                body = exc.read()
                last_error = HTTPStatusError(url, exc.code, body)
                if exc.code not in RETRYABLE_STATUSES or attempt >= self.retries:
                    raise last_error
                fallback = min(30.0, 2**attempt)
                wait = self._retry_after(exc.headers.get("Retry-After"), fallback)
                self._wait(
                    wait,
                    f"HTTP {exc.code} for {url}; retrying in {wait:.0f}s "
                    f"(attempt {attempt + 2}/{self.retries + 1})...",
                )
            except URLError as exc:
                last_error = ExportError(f"Network error for {url}: {exc.reason}")
                if attempt >= self.retries:
                    raise last_error
                wait = min(30.0, 2**attempt)
                self._wait(
                    wait,
                    f"{last_error}; retrying in {wait:.0f}s "
                    f"(attempt {attempt + 2}/{self.retries + 1})...",
                )
            except (TimeoutError, ConnectionError, http.client.HTTPException, OSError) as exc:
                last_error = ExportError(f"Network error for {url}: {exc}")
                if attempt >= self.retries:
                    raise last_error
                wait = min(30.0, 2**attempt)
                self._wait(
                    wait,
                    f"{last_error}; retrying in {wait:.0f}s "
                    f"(attempt {attempt + 2}/{self.retries + 1})...",
                )
        raise last_error or ExportError(f"Request failed for {url}")

    def get_json(self, url: str, *, authenticated: bool = False) -> Any:
        body, _ = self.get_bytes(url, authenticated=authenticated)
        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            raise ExportError(f"Invalid JSON from {url}: {exc}") from exc


class LandingLinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return
        for name, value in attrs:
            if name.lower() == "href" and value:
                self.hrefs.append(value)


@dataclass(frozen=True)
class ProjectLocator:
    host: str
    path: str


@dataclass
class PageRecord:
    project_id: int | str | None
    project_title: str
    project_slug: str
    project_host: str | None
    project_path: str | None
    version_id: int | str | None
    version_name: str
    version_slug: str
    documentation_id: int | str | None
    documentation_title: str
    documentation_slug: str
    page_id: int | str
    page_title: str
    page_slug: str
    listed: bool | None
    relative_path: Path


def first_value(mapping: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def safe_component(value: Any, fallback: str) -> str:
    text = str(value or "").strip()
    text = text.replace("/", "-").replace("\\", "-")
    text = re.sub(r"[\x00-\x1f\x7f:*?\"<>|]", "-", text)
    text = re.sub(r"\s+", "-", text)
    text = re.sub(r"-+", "-", text).strip(" .-")
    if text in {"", ".", ".."}:
        text = fallback
    return text[:180]


def normalise_web_path(path: str | None) -> str:
    cleaned = "/" + (path or "").strip().strip("/")
    return cleaned if cleaned != "" else "/"


def public_project_url(locator: ProjectLocator) -> str:
    return (
        f"{API_ROOT}/api/public/project/{quote(locator.host, safe='')}?"
        + urlencode({"path": normalise_web_path(locator.path)})
    )


def load_public_project(client: ThrottledClient, locator: ProjectLocator) -> dict[str, Any]:
    payload = client.get_json(public_project_url(locator))
    if not isinstance(payload, dict) or not payload.get("id"):
        raise ExportError(f"No project returned for {locator.host}{locator.path}")
    return payload


def load_public_version(client: ThrottledClient, version: dict[str, Any]) -> dict[str, Any]:
    # The project response can omit page indexes for non-default versions.
    if version.get("loaded") is not False:
        return version
    version_id = quote(str(version["id"]), safe="")
    details = client.get_json(f"{API_ROOT}/api/public/version/{version_id}")
    if not isinstance(details, dict) or details.get("id") != version["id"] or not details.get("loaded"):
        raise ExportError(f"Could not load public version {version_id}")
    return {**version, **details}


def discover_landing_locators(
    client: ThrottledClient,
    root: ProjectLocator,
) -> tuple[dict[str, Any], list[ProjectLocator]]:
    root_project = load_public_project(client, root)
    landing = root_project.get("landingPage") or {}
    html = landing.get("customHtml")
    if not html and landing.get("enabled") and landing.get("enableCustom"):
        # Some project responses include only the landing page settings.
        project_id = quote(str(root_project["id"]), safe="")
        content = client.get_json(f"{API_ROOT}/api/public/landing-page/{project_id}")
        if not isinstance(content, dict) or not content.get("customHtml"):
            raise ExportError(
                "Missing custom landing page HTML. Use --project-path to select a project directly."
            )
        html = content["customHtml"]
    parser = LandingLinkParser()
    parser.feed(html or "")

    prefix = normalise_web_path(root.path).rstrip("/") + "/"
    locators = {root}
    for href in parser.hrefs:
        parsed = urlsplit(href)
        if parsed.scheme and parsed.scheme not in {"http", "https"}:
            continue
        if parsed.netloc and parsed.netloc.lower() != root.host.lower():
            continue
        raw_path = parsed.path
        if not raw_path.startswith("/"):
            raw_path = "/" + raw_path
        path = normalise_web_path(raw_path)
        if path.startswith(prefix):
            locators.add(ProjectLocator(root.host, path))
    return root_project, sorted(locators, key=lambda item: item.path)


def list_payload(payload: Any, *keys: str) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if not isinstance(payload, dict):
        return []
    for key in keys:
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
        if isinstance(value, dict):
            nested = list_payload(value, *keys)
            if nested:
                return nested
    return []


def authenticated_projects(client: ThrottledClient) -> list[dict[str, Any]]:
    payload = client.get_json(f"{API_ROOT}/api/all", authenticated=True)
    projects = list_payload(payload, "projects", "items", "data", "results")
    if not projects and isinstance(payload, dict) and payload.get("id"):
        projects = [payload]
    if not projects:
        raise ExportError("The authenticated /api/all response contained no projects")
    return projects


def project_locator(project: dict[str, Any]) -> ProjectLocator | None:
    url = first_value(project, "url", "projectUrl", "project_url")
    if isinstance(url, str) and url.startswith(("http://", "https://")):
        parsed = urlsplit(url)
        return ProjectLocator(parsed.netloc, normalise_web_path(parsed.path))

    host = first_value(project, "customDomain", "custom_domain", "domain")
    subdomain = first_value(project, "subdomain")
    if not host and subdomain:
        subdomain = str(subdomain)
        host = subdomain if "." in subdomain else f"{subdomain}.developerhub.io"
    if not host:
        return None
    basepath = first_value(project, "basepath", "basePath", "path", default="")
    return ProjectLocator(str(host), normalise_web_path(str(basepath or "")))


def merge_project_details(client: ThrottledClient, project: dict[str, Any]) -> dict[str, Any]:
    project_id = project.get("id")
    if not project_id:
        return project
    try:
        details = client.get_json(
            f"{API_ROOT}/api/project/{quote(str(project_id), safe='')}",
            authenticated=True,
        )
        if isinstance(details, dict):
            return {**project, **details}
    except ExportError as exc:
        print(f"warning: could not load project {project_id} details: {exc}", file=sys.stderr)
    return project


def internal_project_tree(
    client: ThrottledClient,
    project: dict[str, Any],
    version_patterns: list[str],
    all_versions: bool,
    include_unpublished: bool,
) -> dict[str, Any]:
    project_id = project.get("id")
    if not project_id:
        raise ExportError("An authenticated project did not contain an id")
    versions = version_list(project)
    if not versions:
        versions_payload = client.get_json(
            f"{API_ROOT}/api/project/{quote(str(project_id), safe='')}/version",
            authenticated=True,
        )
        versions = list_payload(versions_payload, "versions", "items", "data", "results")
    selected_versions = select_versions(
        {**project, "versions": versions},
        version_patterns,
        all_versions,
        include_unpublished,
    )
    loaded_versions: list[dict[str, Any]] = []
    for version in selected_versions:
        version_id = version.get("id")
        if not version_id:
            continue
        try:
            details = client.get_json(
                f"{API_ROOT}/api/version/{quote(str(version_id), safe='')}",
                authenticated=True,
            )
            loaded_versions.append({**version, **details} if isinstance(details, dict) else version)
        except ExportError as exc:
            print(f"warning: could not load version {version_id}: {exc}", file=sys.stderr)
    return {**project, "versions": loaded_versions, "_tree_mode": "authenticated"}


def version_list(project: dict[str, Any]) -> list[dict[str, Any]]:
    versions = first_value(project, "publicVersions", "versions", default=[])
    return [item for item in versions if isinstance(item, dict)]


def documentation_list(version: dict[str, Any]) -> list[dict[str, Any]]:
    docs = first_value(
        version,
        "publicDocumentations",
        "documentations",
        "docs",
        default=[],
    )
    return [item for item in docs if isinstance(item, dict)]


def index_list(documentation: dict[str, Any]) -> list[dict[str, Any]]:
    indexes = first_value(
        documentation,
        "publicIndxes",
        "indxes",
        "indexes",
        "indices",
        default=[],
    )
    return [item for item in indexes if isinstance(item, dict)]


def version_order(version: dict[str, Any]) -> tuple[int, int]:
    order = first_value(version, "ordr", "order")
    try:
        return (0, int(order))
    except (TypeError, ValueError):
        try:
            return (1, -int(version.get("id") or 0))
        except (TypeError, ValueError):
            return (2, 0)


def select_versions(
    project: dict[str, Any],
    patterns: list[str],
    all_versions: bool,
    include_unpublished: bool,
) -> list[dict[str, Any]]:
    versions = version_list(project)
    if not include_unpublished:
        explicit_public = [
            version
            for version in versions
            if first_value(version, "published", "isPublished", "public") is True
        ]
        explicit_private = [
            version
            for version in versions
            if first_value(version, "published", "isPublished", "public") is False
        ]
        if explicit_public or explicit_private:
            versions = explicit_public
    if patterns:
        versions = [
            version
            for version in versions
            if any(
                fnmatch.fnmatchcase(
                    str(first_value(version, "slug", "name", default="")), pattern
                )
                for pattern in patterns
            )
        ]
    versions.sort(key=version_order)
    if all_versions or patterns:
        return versions
    return versions[:1]


def matches_project(project: dict[str, Any], patterns: list[str]) -> bool:
    if not patterns:
        return True
    values = [
        str(first_value(project, "slug", default="")),
        str(first_value(project, "title", "name", default="")),
        str(first_value(project, "basepath", "basePath", default="")),
    ]
    return any(fnmatch.fnmatchcase(value, pattern) for value in values for pattern in patterns)


def parent_segments(item: dict[str, Any], by_id: dict[Any, dict[str, Any]]) -> list[str]:
    segments: list[str] = []
    seen: set[Any] = set()
    parent = first_value(item, "parentIndx", "parentIndex", "parent")
    while parent:
        if not isinstance(parent, dict):
            parent = by_id.get(parent)
            if not parent:
                break
        parent_id = parent.get("id")
        marker = parent_id if parent_id is not None else id(parent)
        if marker in seen:
            break
        seen.add(marker)
        page = parent.get("page") if isinstance(parent.get("page"), dict) else {}
        label = first_value(page, "slug", "title") or first_value(parent, "slug", "title")
        if label:
            segments.append(safe_component(label, f"index-{parent_id or 'unknown'}"))
        next_parent = first_value(parent, "parentIndx", "parentIndex", "parent")
        if next_parent is None and parent_id in by_id:
            stored = by_id[parent_id]
            next_parent = first_value(stored, "parentIndx", "parentIndex", "parent")
        parent = next_parent
    segments.reverse()
    return segments


def ensure_documentation_indexes(
    client: ThrottledClient,
    documentation: dict[str, Any],
) -> dict[str, Any]:
    if index_list(documentation) or not client.token or not documentation.get("id"):
        return documentation
    doc_id = quote(str(documentation["id"]), safe="")
    payload = client.get_json(
        f"{API_ROOT}/api/documentation/{doc_id}/index",
        authenticated=True,
    )
    indexes = list_payload(payload, "indxes", "indexes", "indices", "items", "data")
    return {**documentation, "indxes": indexes}


def page_records_for_project(
    client: ThrottledClient,
    project: dict[str, Any],
    locator: ProjectLocator | None,
    version_patterns: list[str],
    all_versions: bool,
    include_unpublished: bool,
) -> list[PageRecord]:
    project_id = project.get("id")
    project_title = str(first_value(project, "title", "name", default=f"project-{project_id}"))
    project_slug = safe_component(
        first_value(project, "slug", default=project_title),
        f"project-{project_id or 'unknown'}",
    )
    records: list[PageRecord] = []

    for version in select_versions(project, version_patterns, all_versions, include_unpublished):
        version_id = version.get("id")
        version_name = str(first_value(version, "name", "title", "slug", default=version_id))
        version_slug = safe_component(
            first_value(version, "slug", "name", default=version_name),
            f"version-{version_id or 'unknown'}",
        )
        docs = documentation_list(version)
        docs.sort(key=lambda doc: version_order(doc))
        for raw_doc in docs:
            try:
                doc = ensure_documentation_indexes(client, raw_doc)
            except ExportError as exc:
                print(
                    f"warning: could not load indexes for documentation {raw_doc.get('id')}: {exc}",
                    file=sys.stderr,
                )
                doc = raw_doc
            doc_id = doc.get("id")
            doc_title = str(first_value(doc, "title", "name", default=doc_id))
            doc_slug = safe_component(
                first_value(doc, "slug", "title", default=doc_title),
                f"documentation-{doc_id or 'unknown'}",
            )
            indexes = index_list(doc)
            by_id = {index.get("id"): index for index in indexes if index.get("id") is not None}
            indexes.sort(key=version_order)
            for index in indexes:
                page = index.get("page")
                if not isinstance(page, dict) or page.get("id") is None:
                    continue
                page_id = page["id"]
                page_title = str(first_value(page, "title", "name", default=page_id))
                page_slug = safe_component(
                    first_value(page, "slug", "title", default=page_title),
                    f"page-{page_id}",
                )
                nested = parent_segments(index, by_id)
                relative = Path(project_slug, version_slug, doc_slug, *nested, page_slug + ".md")
                records.append(
                    PageRecord(
                        project_id=project_id,
                        project_title=project_title,
                        project_slug=project_slug,
                        project_host=locator.host if locator else None,
                        project_path=locator.path if locator else None,
                        version_id=version_id,
                        version_name=version_name,
                        version_slug=version_slug,
                        documentation_id=doc_id,
                        documentation_title=doc_title,
                        documentation_slug=doc_slug,
                        page_id=page_id,
                        page_title=page_title,
                        page_slug=page_slug,
                        listed=page.get("listed"),
                        relative_path=relative,
                    )
                )
    return records


def make_paths_unique(records: list[PageRecord]) -> None:
    used: dict[str, int | str] = {}
    for record in records:
        key = str(record.relative_path).lower()
        existing = used.get(key)
        if existing is not None and existing != record.page_id:
            record.relative_path = record.relative_path.with_name(
                f"{record.relative_path.stem}--{record.page_id}.md"
            )
            key = str(record.relative_path).lower()
        used[key] = record.page_id


def download_page(
    client: ThrottledClient,
    record: PageRecord,
    output_root: Path,
    overwrite: bool,
) -> dict[str, Any]:
    destination = output_root / record.relative_path
    public_url = f"{API_ROOT}/api/public/page/{quote(str(record.page_id), safe='')}?format=markdown"
    authenticated_url = (
        f"{API_ROOT}/api/page/{quote(str(record.page_id), safe='')}/export?format=markdown"
    )
    source_url = public_url
    status = "downloaded"

    if destination.is_file() and destination.stat().st_size > 0 and not overwrite:
        data = destination.read_bytes()
        status = "skipped"
    else:
        if client.token:
            # The public endpoint has a much tighter rate limit than the editor API.
            # Prefer the authenticated export when a token was deliberately supplied.
            source_url = authenticated_url
            try:
                data, _ = client.get_bytes(
                    authenticated_url,
                    accept="text/markdown;charset=utf-8",
                    authenticated=True,
                )
            except HTTPStatusError as exc:
                if exc.status not in {401, 403, 404}:
                    raise
                source_url = public_url
                data, _ = client.get_bytes(public_url, accept="text/markdown;charset=utf-8")
        else:
            data, _ = client.get_bytes(public_url, accept="text/markdown;charset=utf-8")
        if not data.strip():
            raise ExportError(f"Empty Markdown response for page {record.page_id}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as handle:
            handle.write(data)
            temporary = Path(handle.name)
        os.replace(temporary, destination)

    digest = hashlib.sha256(data).hexdigest()
    return {
        "status": status,
        "project_id": record.project_id,
        "project_title": record.project_title,
        "project_slug": record.project_slug,
        "version_id": record.version_id,
        "version_name": record.version_name,
        "version_slug": record.version_slug,
        "documentation_id": record.documentation_id,
        "documentation_title": record.documentation_title,
        "documentation_slug": record.documentation_slug,
        "page_id": record.page_id,
        "page_title": record.page_title,
        "page_slug": record.page_slug,
        "listed": record.listed,
        "path": str(record.relative_path),
        "source_url": source_url,
        "bytes": len(data),
        "sha256": digest,
    }


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def write_manifest(path: Path, entries: Iterable[dict[str, Any]]) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        for entry in sorted(entries, key=lambda item: item.get("path", "")):
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    os.replace(temporary, path)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Export DeveloperHub documentation pages as Markdown.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--output", type=Path, default=Path("developerhub-export"))
    parser.add_argument("--root-host", default="www.opswat.com")
    parser.add_argument("--root-path", default="/docs")
    parser.add_argument(
        "--project-path",
        action="append",
        default=[],
        help="Export an explicit path on --root-host; repeatable. Skips landing-page discovery.",
    )
    parser.add_argument(
        "--project",
        action="append",
        default=[],
        help="Project slug/title/basepath glob to include; repeatable.",
    )
    parser.add_argument(
        "--version",
        action="append",
        default=[],
        help="Version slug glob to include; repeatable. Defaults to the first published version in site order.",
    )
    parser.add_argument("--all-versions", action="store_true")
    parser.add_argument("--include-unpublished", action="store_true")
    parser.add_argument(
        "--public-only",
        action="store_true",
        help="Ignore DEVELOPERHUB_TOKEN and discover only projects linked from the public landing page.",
    )
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--delay", type=float, default=0.10, help="Minimum seconds between API requests.")
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--retries", type=int, default=5)
    parser.add_argument(
        "--progress-interval",
        type=float,
        default=30.0,
        help="Print a heartbeat after this many seconds without a completed page.",
    )
    parser.add_argument(
        "--checkpoint-every",
        type=int,
        default=100,
        help="Update manifests after this many completed pages. Zero disables checkpoints.",
    )
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--limit-pages",
        type=int,
        default=0,
        help="Limit total pages; useful for testing. Zero means unlimited.",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    token = None if args.public_only else os.environ.get("DEVELOPERHUB_TOKEN")
    client = ThrottledClient(token, args.delay, args.timeout, args.retries)
    output_root = args.output.expanduser().resolve()

    discovery_errors: list[dict[str, str]] = []
    explicit_paths = [normalise_web_path(path) for path in args.project_path]
    projects: list[tuple[dict[str, Any], ProjectLocator | None]] = []

    if token:
        # Use the editor API for project discovery when credentials are available.
        print("Discovering authenticated projects...", file=sys.stderr, flush=True)
        summaries = authenticated_projects(client)
        for position, project_summary in enumerate(summaries, start=1):
            locator = project_locator(project_summary)
            if explicit_paths and (
                not locator
                or locator.host.lower() != args.root_host.lower()
                or normalise_web_path(locator.path) not in explicit_paths
            ):
                continue
            if not matches_project(project_summary, args.project):
                continue
            label = first_value(project_summary, "title", "name", "id")
            print(
                f"[{position}/{len(summaries)}] Loading project: {label}",
                file=sys.stderr,
                flush=True,
            )
            project = merge_project_details(client, project_summary)
            if not matches_project(project, args.project):
                continue
            locator = project_locator(project)
            try:
                tree = internal_project_tree(
                    client,
                    project,
                    args.version,
                    args.all_versions,
                    args.include_unpublished,
                )
                projects.append((tree, locator))
            except ExportError as exc:
                discovery_errors.append({"project": str(label), "error": str(exc)})
                print(f"warning: {exc}", file=sys.stderr, flush=True)
    else:
        root = ProjectLocator(args.root_host, normalise_web_path(args.root_path))
        root_project = None
        if explicit_paths:
            locators = [ProjectLocator(args.root_host, path) for path in explicit_paths]
        else:
            root_project, locators = discover_landing_locators(client, root)

        for position, locator in enumerate(locators, start=1):
            print(
                f"[{position}/{len(locators)}] Loading public project: "
                f"{locator.host}{locator.path}",
                file=sys.stderr,
                flush=True,
            )
            try:
                if locator == root and root_project is not None:
                    project = root_project
                else:
                    project = load_public_project(client, locator)
                if not matches_project(project, args.project):
                    continue
                versions = select_versions(
                    project, args.version, args.all_versions, args.include_unpublished
                )
                loaded = []
                for version in versions:
                    try:
                        loaded.append(load_public_version(client, version))
                    except ExportError as exc:
                        discovery_errors.append(
                            {"project": locator.path, "version": str(version.get("id")), "error": str(exc)}
                        )
                        print(f"warning: {exc}", file=sys.stderr, flush=True)
                projects.append(({**project, "publicVersions": loaded}, locator))
            except ExportError as exc:
                discovery_errors.append(
                    {"project": f"{locator.host}{locator.path}", "error": str(exc)}
                )
                print(f"warning: {exc}", file=sys.stderr, flush=True)

    records: list[PageRecord] = []
    project_summaries: list[dict[str, Any]] = []
    for position, (project, locator) in enumerate(projects, start=1):
        print(
            f"[{position}/{len(projects)}] Loading page index: "
            f"{first_value(project, 'title', 'name', 'id')}",
            file=sys.stderr,
            flush=True,
        )
        selected = select_versions(
            project,
            args.version,
            args.all_versions,
            args.include_unpublished,
        )
        project_records = page_records_for_project(
            client,
            project,
            locator,
            args.version,
            args.all_versions,
            args.include_unpublished,
        )
        records.extend(project_records)
        project_summaries.append(
            {
                "id": project.get("id"),
                "title": first_value(project, "title", "name"),
                "slug": project.get("slug"),
                "host": locator.host if locator else None,
                "path": locator.path if locator else None,
                "versions": [
                    {
                        "id": version.get("id"),
                        "name": first_value(version, "name", "title"),
                        "slug": version.get("slug"),
                    }
                    for version in selected
                ],
                "page_count": len(project_records),
            }
        )

    make_paths_unique(records)
    records.sort(key=lambda record: str(record.relative_path))
    if args.limit_pages > 0:
        records = records[: args.limit_pages]

    summary = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "api_root": API_ROOT,
        "authenticated_discovery": bool(token),
        "projects": project_summaries,
        "project_count": len(projects),
        "page_count": len(records),
        "discovery_errors": discovery_errors,
        "status": "running",
        "completed": 0,
        "remaining": len(records),
        "downloaded": 0,
        "skipped": 0,
        "failed": 0,
    }

    print(f"Discovered {len(projects)} project(s) and {len(records)} page(s).")
    if args.dry_run:
        for project in project_summaries:
            print(f"{project['title']}: {project['page_count']} page(s)")
        return 0
    if not records:
        raise ExportError("No documentation pages matched the selected filters")

    output_root.mkdir(parents=True, exist_ok=True)
    write_json(output_root / "export-summary.json", summary)

    results: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    total = len(records)

    def checkpoint(status: str = "running") -> None:
        completed_count = len(results) + len(errors)
        summary["status"] = status
        summary["completed"] = completed_count
        summary["remaining"] = total - completed_count
        summary["downloaded"] = sum(item["status"] == "downloaded" for item in results)
        summary["skipped"] = sum(item["status"] == "skipped" for item in results)
        summary["failed"] = len(errors)
        write_json(output_root / "export-summary.json", summary)
        write_manifest(output_root / "manifest.jsonl", results)
        if errors:
            write_manifest(output_root / "errors.jsonl", errors)

    executor = concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers))
    pending = {
        executor.submit(download_page, client, record, output_root, args.overwrite): record
        for record in records
    }
    completed = 0
    last_checkpoint = 0
    try:
        while pending:
            done, _ = concurrent.futures.wait(
                pending,
                timeout=max(0.1, args.progress_interval),
                return_when=concurrent.futures.FIRST_COMPLETED,
            )
            if not done:
                print(
                    f"[{completed}/{total}] waiting for {len(pending)} page request(s); "
                    "the exporter is still running...",
                    file=sys.stderr,
                    flush=True,
                )
                continue

            for future in done:
                record = pending.pop(future)
                completed += 1
                try:
                    result = future.result()
                    results.append(result)
                    print(
                        f"[{completed}/{total}] {result['status']}: {result['path']}",
                        flush=True,
                    )
                except Exception as exc:  # Continue the bulk run and report every failed page.
                    error = {
                        "page_id": record.page_id,
                        "page_title": record.page_title,
                        "path": str(record.relative_path),
                        "error": str(exc),
                    }
                    errors.append(error)
                    print(
                        f"[{completed}/{total}] error: {record.relative_path}: {exc}",
                        file=sys.stderr,
                        flush=True,
                    )

            if (
                args.checkpoint_every > 0
                and completed - last_checkpoint >= args.checkpoint_every
            ):
                checkpoint()
                last_checkpoint = completed
    except BaseException as exc:
        client.cancel()
        for future in pending:
            future.cancel()
        try:
            checkpoint("interrupted" if isinstance(exc, KeyboardInterrupt) else "failed")
        except Exception as checkpoint_error:
            print(f"warning: could not write checkpoint: {checkpoint_error}", file=sys.stderr)
        executor.shutdown(wait=False, cancel_futures=True)
        raise
    else:
        executor.shutdown(wait=True)

    checkpoint("finished")
    if not errors and (output_root / "errors.jsonl").exists():
        (output_root / "errors.jsonl").unlink()

    print(
        f"Finished: {summary['downloaded']} downloaded, {summary['skipped']} skipped, "
        f"{summary['failed']} failed. Output: {output_root}"
    )
    return 1 if errors else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("error: interrupted by user", file=sys.stderr)
        raise SystemExit(130)
    except ExportError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(2)
