from __future__ import annotations

import email.message
import io
import json
import socket
import ssl
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import generate

ROOT = Path(__file__).resolve().parent


class _FakeResponse:
    def __init__(self, status: int, body: bytes, headers: dict[str, str] | None = None):
        self.status = status
        self._body = body
        self.headers = email.message.Message()
        for key, value in (headers or {}).items():
            self.headers[key] = value

    def read(self, amt: int | None = None) -> bytes:
        return self._body if amt is None else self._body[:amt]

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


def _http_error(url: str, code: int, headers: dict[str, str] | None = None) -> urllib.error.HTTPError:
    hdrs = email.message.Message()
    for key, value in (headers or {}).items():
        hdrs[key] = value
    return urllib.error.HTTPError(url, code, f"HTTP {code}", hdrs, io.BytesIO(b""))


class _FakeOpener:
    def __init__(self, handler):
        self._handler = handler
        self.requests: list[urllib.request.Request] = []

    def open(self, req: urllib.request.Request, timeout: int = 15):
        self.requests.append(req)
        return self._handler(req)


class HostedMcpVerificationTest(unittest.TestCase):
    def test_rejects_plain_html_200(self) -> None:
        opener = _FakeOpener(
            lambda req: _FakeResponse(
                200,
                b"<!doctype html><html><body>Hello</body></html>",
                {"Content-Type": "text/html; charset=utf-8"},
            )
        )
        self.assertFalse(
            generate.hosted_mcp_url_is_live(
                "https://example.mcp.acedata.cloud/mcp", {}, opener=opener
            )
        )

    def test_rejects_non_mcp_json_200(self) -> None:
        opener = _FakeOpener(
            lambda req: _FakeResponse(
                200,
                b'{"status": "ok"}',
                {"Content-Type": "application/json"},
            )
        )
        self.assertFalse(
            generate.hosted_mcp_url_is_live(
                "https://example.mcp.acedata.cloud/mcp", {}, opener=opener
            )
        )

    def test_accepts_valid_jsonrpc_initialize_200_json_and_sse(self) -> None:
        json_body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "protocolVersion": "2025-03-26",
                    "serverInfo": {"name": "demo", "version": "1.0"},
                },
            }
        ).encode("utf-8")
        json_opener = _FakeOpener(
            lambda req: _FakeResponse(200, json_body, {"Content-Type": "application/json"})
        )
        self.assertTrue(
            generate.hosted_mcp_url_is_live(
                "https://demo.mcp.acedata.cloud/mcp", {}, opener=json_opener
            )
        )

        sse_body = b"event: message\ndata: " + json_body + b"\n\n"
        sse_opener = _FakeOpener(
            lambda req: _FakeResponse(200, sse_body, {"Content-Type": "text/event-stream"})
        )
        self.assertTrue(
            generate.hosted_mcp_url_is_live(
                "https://demo.mcp.acedata.cloud/mcp", {}, opener=sse_opener
            )
        )

    def test_accepts_401_with_same_origin_mcp_oauth_metadata_without_credentials(self) -> None:
        endpoint = "https://suno.mcp.acedata.cloud/mcp"
        meta_url = "https://suno.mcp.acedata.cloud/.well-known/oauth-protected-resource"

        def handler(req: urllib.request.Request):
            self.assertNotIn("Authorization", req.headers)
            if req.full_url == endpoint:
                raise _http_error(
                    endpoint,
                    401,
                    {
                        "WWW-Authenticate": (
                            'Bearer error="invalid_token", '
                            f'resource_metadata="{meta_url}"'
                        )
                    },
                )
            if req.full_url == meta_url:
                return _FakeResponse(
                    200,
                    json.dumps(
                        {
                            "resource": endpoint,
                            "authorization_servers": ["https://auth.acedata.cloud"],
                        }
                    ).encode("utf-8"),
                    {"Content-Type": "application/json"},
                )
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        opener = _FakeOpener(handler)
        self.assertTrue(generate.hosted_mcp_url_is_live(endpoint, {}, opener=opener))
        self.assertEqual([r.full_url for r in opener.requests], [endpoint, meta_url])

    def test_rejects_cross_origin_oauth_metadata_without_fetching_it(self) -> None:
        endpoint = "https://suno.mcp.acedata.cloud/mcp"
        evil_meta = "https://evil.example.com/.well-known/oauth-protected-resource"

        def handler(req: urllib.request.Request):
            if req.full_url == endpoint:
                raise _http_error(
                    endpoint,
                    401,
                    {"WWW-Authenticate": f'Bearer resource_metadata="{evil_meta}"'},
                )
            raise AssertionError("Cross-origin metadata URL must not be fetched")

        opener = _FakeOpener(handler)
        self.assertFalse(generate.hosted_mcp_url_is_live(endpoint, {}, opener=opener))
        self.assertEqual(len(opener.requests), 1)

    def test_rejects_generic_401_403_404_405_redirect_tls_and_dns_errors(self) -> None:
        url = "https://claude.mcp.acedata.cloud/mcp"
        for code in (302, 401, 403, 404, 405, 410):
            opener = _FakeOpener(lambda req, c=code: (_ for _ in ()).throw(_http_error(url, c)))
            self.assertFalse(
                generate.hosted_mcp_url_is_live(url, {}, opener=opener),
                f"Expected HTTP {code} to be rejected",
            )

        tls_opener = _FakeOpener(
            lambda req: (_ for _ in ()).throw(
                urllib.error.URLError(ssl.SSLCertVerificationError("self-signed certificate"))
            )
        )
        self.assertFalse(generate.hosted_mcp_url_is_live(url, {}, opener=tls_opener))

        dns_opener = _FakeOpener(
            lambda req: (_ for _ in ()).throw(
                urllib.error.URLError(socket.gaierror("nodename nor servname provided"))
            )
        )
        self.assertFalse(generate.hosted_mcp_url_is_live(url, {}, opener=dns_opener))

    def test_no_redirect_handler_refuses_redirects(self) -> None:
        handler = generate._NoRedirectHandler()
        req = urllib.request.Request("https://a.mcp.acedata.cloud/mcp")
        self.assertIsNone(
            handler.redirect_request(req, None, 302, "Found", {}, "https://other.example.com/mcp")
        )

    def test_raises_transient_error_on_5xx_and_timeout(self) -> None:
        url = "https://suno.mcp.acedata.cloud/mcp"
        for code in (500, 502, 503, 504):
            opener = _FakeOpener(lambda req, c=code: (_ for _ in ()).throw(_http_error(url, c)))
            with self.assertRaises(generate.TransientHostedMcpCheckError):
                generate.hosted_mcp_url_is_live(url, {}, opener=opener)

        timeout_opener = _FakeOpener(
            lambda req: (_ for _ in ()).throw(TimeoutError("timed out"))
        )
        with self.assertRaises(generate.TransientHostedMcpCheckError):
            generate.hosted_mcp_url_is_live(url, {}, opener=timeout_opener)

    def test_main_preserves_existing_readme_on_transient_5xx(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ws = tmp_path / "ws"
            mcp_dir = ws / "MCPs" / "suno"
            mcp_dir.mkdir(parents=True)
            (ws / "MCPs" / "sync.yaml").write_text("mappings:\n  suno:\n    repo: AceDataCloud/SunoMCP\n")
            (mcp_dir / "pyproject.toml").write_text(
                '[project]\nname = "mcp-suno"\ndescription = "Suno MCP"\n'
            )
            (mcp_dir / "server.json").write_text(
                json.dumps({"remotes": [{"type": "streamable-http", "url": "https://suno.mcp.acedata.cloud/mcp"}]})
            )
            readme_path = tmp_path / "README.md"
            sentinel = "# Existing profile content\n"
            readme_path.write_text(sentinel)

            with (
                mock.patch.object(generate, "OUTPUT_PATH", readme_path),
                mock.patch.object(generate, "pypi_package_exists", return_value=True),
                mock.patch.object(
                    generate,
                    "hosted_mcp_url_is_live",
                    side_effect=generate.TransientHostedMcpCheckError("HTTP 503"),
                ),
                mock.patch.dict("os.environ", {"GITHUB_TOKEN": ""}, clear=False),
                mock.patch("sys.argv", ["generate.py", "--workspace", str(ws)]),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    generate.main()
            self.assertEqual(ctx.exception.code, 1)
            self.assertEqual(readme_path.read_text(), sentinel)


class DiscoveryAndRenderingTest(unittest.TestCase):
    def test_discover_mcp_servers_keeps_only_active_hosted_servers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            mcps = ws / "MCPs"
            (mcps / "scripts").mkdir(parents=True)
            (mcps / "sync.yaml").write_text(
                "mappings:\n"
                "  suno:\n    repo: AceDataCloud/SunoMCP\n"
                "  claude:\n    repo: AceDataCloud/ClaudeMCP\n"
                "  sora:\n    repo: AceDataCloud/SoraMCP\n"
                "  hcaptcha:\n    repo: AceDataCloud/HCaptchaMCP\n"
            )
            (mcps / "scripts" / "mcp_catalog.json").write_text(
                json.dumps(
                    {
                        "services": {
                            "suno": {"status": "active"},
                            "claude": {"status": "active", "registry": {"local_only": True}},
                            "sora": {"status": "retired"},
                            "hcaptcha": {"status": "active"},
                        }
                    }
                )
            )
            for name, pkg, remotes in [
                ("suno", "mcp-suno", [{"type": "streamable-http", "url": "https://suno.mcp.acedata.cloud/mcp"}]),
                ("claude", "mcp-claude", None),
                ("sora", "mcp-sora", [{"type": "streamable-http", "url": "https://sora.mcp.acedata.cloud/mcp"}]),
                ("hcaptcha", "mcp-hcaptcha", None),
            ]:
                sub = mcps / name
                sub.mkdir(parents=True)
                (sub / "pyproject.toml").write_text(
                    f'[project]\nname = "{pkg}"\ndescription = "{name} desc"\n'
                )
                if remotes is not None:
                    (sub / "server.json").write_text(json.dumps({"remotes": remotes}))

            discovered = generate.discover_mcp_servers(ws)
            self.assertEqual([s["dir_name"] for s in discovered], ["SunoMCP"])
            self.assertEqual(discovered[0]["url"], "https://suno.mcp.acedata.cloud/mcp")

    def test_render_readme_omits_unhosted_mcp_and_fixes_links_and_categories(self) -> None:
        services = [
            {"alias": "claude", "display_name": "Claude AI", "category": "AI Chat"},
            {"alias": "openai", "display_name": "OpenAI generation", "category": "AI Chat"},
            {"alias": "dreamina", "display_name": "Dreamina", "category": "AI Video"},
            {"alias": "fish", "display_name": "Fish voice generation", "category": "AI Audio"},
            {"alias": "tripo", "display_name": "Tripo 3D", "category": "AI 3D"},
            {"alias": "serp", "display_name": "Search Engine", "category": "Web & Data"},
        ]
        mcps = [
            {
                "dir_name": "SunoMCP",
                "package_name": "mcp-suno",
                "description": "Suno music generation",
                "url": "https://suno.mcp.acedata.cloud/mcp",
            },
            {
                "dir_name": "ClaudeMCP",
                "package_name": "mcp-claude",
                "description": "Local stdio Claude MCP",
                "url": "",
            },
        ]
        apis = [
            {"dir_name": "ClaudeAPI", "label": "Claude API", "url": "https://github.com/AceDataCloud/ClaudeAPI"},
            {"dir_name": "ShortURLAPI", "label": generate.split_camel_case("ShortURLAPI"), "url": "https://github.com/AceDataCloud/ShortURLAPI"},
        ]
        rendered = generate.tag_profile_links(generate.render_readme([], services, mcps, [], apis))

        self.assertIn("SunoMCP", rendered)
        self.assertNotIn("ClaudeMCP", rendered)
        self.assertNotIn("| — |", rendered)
        self.assertIn("| LLM Chat | Claude, GPT / GPT Image |", rendered)
        self.assertIn("| Video Generation | Dreamina |", rendered)
        self.assertIn("| Music & Audio | Fish Audio |", rendered)
        self.assertIn("| 3D Generation | Tripo 3D |", rendered)
        self.assertIn("[Claude API](https://github.com/AceDataCloud/ClaudeAPI)", rendered)
        self.assertIn("[Short URL API](https://github.com/AceDataCloud/ShortURLAPI)", rendered)
        self.assertIn("- MCP servers for Copilot, Claude, Cursor, VS Code, and other AI assistants", rendered)
        self.assertEqual(rendered.count("https://studio.acedata.cloud?utm_source=github"), 2)
        self.assertNotIn("hub.acedata.cloud", rendered)
        self.assertNotIn("dify.acedata.cloud", rendered)
        self.assertIn("https://discord.gg/f9GRuKCmRc", rendered)
        self.assertNotIn("discord.gg/aedatacloud", rendered)

    def test_committed_profile_and_system_prompt_invariants(self) -> None:
        profile = (ROOT / "profile" / "README.md").read_text(encoding="utf-8")

        for forbidden in (
            "ClaudeMCP",
            "DiscordBotMCP",
            "DreaminaMCP",
            "HCaptchaMCP",
            "Image2TextMCP",
            "LocalizationMCP",
            "RecaptchaMCP",
            "TurnstileMCP",
            "SoraMCP",
            "SoraCli",
            "SoraAPI",
            "DigitalHumanAPI",
            "DeepSeekAPI",
            "| — |",
            "dify.acedata.cloud",
            "hub.acedata.cloud",
            "discord.gg/aedatacloud",
            "DALL·E / Sora",
            "Short URLAPI",
        ):
            self.assertNotIn(forbidden, profile)

        # Distinguish API, MCP clients, and hosted MCPs clearly
        self.assertIn("[Claude API](https://github.com/AceDataCloud/ClaudeAPI)", profile)
        self.assertIn("Claude, Grok", profile)
        self.assertIn("MCP servers for Copilot, Claude, Cursor, VS Code", profile)
        self.assertIn("![Ace Data Cloud](https://cdn.acedata.cloud/logo.png/thumb_450x_)", profile)
        self.assertIn("https://studio.acedata.cloud?utm_source=github", profile)
        self.assertIn("https://discord.gg/f9GRuKCmRc", profile)

        mcp_section = profile.split("## MCP Servers", 1)[1].split("## CLI Tools", 1)[0]
        mcp_rows = [
            line
            for line in mcp_section.splitlines()
            if line.startswith("| [") and "https://github.com/AceDataCloud/" in line
        ]
        self.assertEqual(len(mcp_rows), 27)
        for row in mcp_rows:
            self.assertIn(".acedata.cloud/mcp)", row)

        for forbidden_prompt in ("hub.acedata.cloud", "dify.acedata.cloud", "discord.gg/aedatacloud", "DALL·E / Sora"):
            self.assertNotIn(forbidden_prompt, generate.SYSTEM_PROMPT)


if __name__ == "__main__":
    unittest.main()
