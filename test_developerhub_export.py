import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import developerhub_export as exporter


class FakeResponse:
    def __init__(self, body: bytes) -> None:
        self.body = body
        self.headers: dict[str, str] = {}

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self) -> bytes:
        return self.body


class RecordingClient:
    def __init__(self, token: str | None) -> None:
        self.token = token
        self.calls: list[tuple[str, bool]] = []

    def get_bytes(
        self,
        url: str,
        *,
        accept: str = "application/json",
        authenticated: bool = False,
    ) -> tuple[bytes, dict[str, str]]:
        self.calls.append((url, authenticated))
        return b"# Exported\n", {}


def sample_record() -> exporter.PageRecord:
    return exporter.PageRecord(
        project_id=1,
        project_title="Project",
        project_slug="project",
        project_host="docs.example.com",
        project_path="/docs",
        version_id=2,
        version_name="v1",
        version_slug="v1",
        documentation_id=3,
        documentation_title="Guide",
        documentation_slug="guide",
        page_id=4,
        page_title="Page",
        page_slug="page",
        listed=True,
        relative_path=Path("project/v1/guide/page.md"),
    )


class ExporterTests(unittest.TestCase):
    def test_public_export_loads_only_requested_version_and_preserves_tree(self) -> None:
        project = {
            "id": 42,
            "slug": "metadefender-core",
            "publicVersions": [
                {"id": 1, "slug": "v1", "loaded": False},
                {"id": 2, "slug": "v2", "loaded": False},
            ],
        }
        version = {
            "id": 1,
            "loaded": True,
            "publicDocumentations": [{
                "id": 3,
                "slug": "guide",
                "publicIndxes": [
                    {"id": 4, "title": "Setup"},
                    {"id": 5, "parentIndx": 4, "page": {"id": 6, "slug": "install"}},
                ],
            }],
        }
        with tempfile.TemporaryDirectory() as directory:
            args = [
                "developerhub_export.py", "--public-only", "--project-path", "/docs/mdcore",
                "--version", "v1", "--output", directory,
            ]
            with (
                patch("sys.argv", args),
                patch.object(exporter.ThrottledClient, "get_json", side_effect=[project, version]) as fetch,
                patch.object(exporter.ThrottledClient, "get_bytes", return_value=(b"# Install", {})),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(exporter.main(), 0)

            self.assertEqual(fetch.call_count, 2)
            fetch.assert_called_with(f"{exporter.API_ROOT}/api/public/version/1")
            root = Path(directory)
            entry = json.loads((root / "manifest.jsonl").read_text())
            self.assertEqual(Path(entry["path"]), Path("metadefender-core/v1/guide/Setup/install.md"))
            self.assertEqual((root / entry["path"]).read_bytes(), b"# Install")
            self.assertEqual(json.loads((root / "export-summary.json").read_text())["downloaded"], 1)

    def test_discovery_loads_separate_public_landing_page(self) -> None:
        root = exporter.ProjectLocator("www.opswat.com", "/docs")
        client = exporter.ThrottledClient(None, delay=0, timeout=1, retries=0)
        project = {"id": 42, "landingPage": {"enabled": True, "enableCustom": True}}
        content = {
            "customHtml": (
                '<a href="docs/mdcore">Core</a>'
                '<a href="/docs/mdcore/">Duplicate</a>'
                '<a href="https://www.opswat.com/docs/mdcloud">Cloud</a>'
                '<a href="https://other.example/docs/other">Other</a>'
                '<a href="/support">Support</a>'
            )
        }
        with patch.object(client, "get_json", side_effect=[project, content]) as fetch:
            _, locators = exporter.discover_landing_locators(client, root)

        self.assertEqual([item.path for item in locators], ["/docs", "/docs/mdcloud", "/docs/mdcore"])
        fetch.assert_called_with(f"{exporter.API_ROOT}/api/public/landing-page/42")

    def test_discovery_keeps_inline_landing_page(self) -> None:
        root = exporter.ProjectLocator("www.opswat.com", "/docs")
        client = exporter.ThrottledClient(None, delay=0, timeout=1, retries=0)
        project = {"id": 42, "landingPage": {"customHtml": '<a href="/docs/mdcore">Core</a>'}}
        with patch.object(client, "get_json", return_value=project) as fetch:
            _, locators = exporter.discover_landing_locators(client, root)

        self.assertEqual([item.path for item in locators], ["/docs", "/docs/mdcore"])
        fetch.assert_called_once_with(exporter.public_project_url(root))

    def test_missing_landing_page_content_suggests_explicit_path(self) -> None:
        root = exporter.ProjectLocator("www.opswat.com", "/docs")
        client = exporter.ThrottledClient(None, delay=0, timeout=1, retries=0)
        project = {"id": 42, "landingPage": {"enabled": True, "enableCustom": True}}
        with patch.object(client, "get_json", side_effect=[project, {}]):
            with self.assertRaisesRegex(exporter.ExportError, "--project-path"):
                exporter.discover_landing_locators(client, root)

    def test_retry_after_429_is_observable_and_retried(self) -> None:
        url = "https://example.test/page"
        limited = HTTPError(
            url,
            429,
            "Too Many Requests",
            {"Retry-After": "0"},
            io.BytesIO(b"limited"),
        )
        client = exporter.ThrottledClient(None, delay=0, timeout=1, retries=1)

        with patch.object(exporter, "urlopen", side_effect=[limited, FakeResponse(b"ok")]):
            body, _ = client.get_bytes(url)

        self.assertEqual(body, b"ok")

    def test_token_prefers_authenticated_page_export(self) -> None:
        client = RecordingClient("token")
        with tempfile.TemporaryDirectory() as directory:
            result = exporter.download_page(
                client,  # type: ignore[arg-type]
                sample_record(),
                Path(directory),
                overwrite=False,
            )

        self.assertEqual(len(client.calls), 1)
        self.assertTrue(client.calls[0][1])
        self.assertIn("/api/page/4/export", client.calls[0][0])
        self.assertEqual(result["status"], "downloaded")

    def test_no_token_uses_public_page_export(self) -> None:
        client = RecordingClient(None)
        with tempfile.TemporaryDirectory() as directory:
            exporter.download_page(
                client,  # type: ignore[arg-type]
                sample_record(),
                Path(directory),
                overwrite=False,
            )

        self.assertEqual(len(client.calls), 1)
        self.assertFalse(client.calls[0][1])
        self.assertIn("/api/public/page/4", client.calls[0][0])


if __name__ == "__main__":
    unittest.main()
