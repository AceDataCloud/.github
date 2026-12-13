from __future__ import annotations

import email.message
import io
import json
import re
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
                mock.patch.object(generate, "load_service_icons", return_value={}),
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
    def test_load_nexior_brand_icons_reads_studio_capability_map(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            const_dir = ws / "Nexior" / "src" / "constants"
            const_dir.mkdir(parents=True)
            (const_dir / "chat.ts").write_text(
                "export const CHAT_MODEL_ICON_CLAUDE = 'https://cdn.acedata.cloud/8fnw4v.jpg';\n"
                "export const CHAT_MODEL_ICON_GLM = 'https://cdn.acedata.cloud/jqi3nv.png';\n"
            )
            (const_dir / "suno.ts").write_text(
                "export const SUNO_LOGO = 'https://cdn.acedata.cloud/l3ffw7.jpg';\n"
            )
            (const_dir / "capabilities.ts").write_text(
                "export const CAPABILITY_ICONS = {\n"
                "  claude: CHAT_MODEL_ICON_CLAUDE,\n"
                "  suno: SUNO_LOGO,\n"
                "};\n"
            )
            icons = generate.load_service_icons(ws, fetch_remote_api=False)
            self.assertEqual(icons["claude"], "https://cdn.acedata.cloud/8fnw4v.jpg")
            self.assertEqual(icons["suno"], "https://cdn.acedata.cloud/l3ffw7.jpg")
            self.assertEqual(icons["glm"], "https://cdn.acedata.cloud/jqi3nv.png")

    def test_discover_agent_skills_filters_retired_and_counts_connectors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            skills = ws / "Skills" / "skills"
            for slug, body in [
                (
                    "suno-music",
                    "---\nname: suno-music\ndescription: Suno music by Ace Data Cloud. Generate songs and lyrics.\n---\n",
                ),
                (
                    "sora-video",
                    "---\nname: sora-video\ndescription: Retired Sora skill.\n---\n",
                ),
                (
                    "midjourney-image",
                    "---\nname: midjourney-image\ndescription: Private Midjourney skill.\n---\n",
                ),
                (
                    "github",
                    "---\nname: github\nconnections:\n  - github\ndescription: GitHub connector.\n---\n",
                ),
            ]:
                d = skills / slug
                d.mkdir(parents=True)
                (d / "SKILL.md").write_text(body)

            (skills / "gpt-image-2-5").mkdir(parents=True)
            (skills / "gpt-image-2-5" / "SKILL.md").write_text(
                "---\nname: gpt-image-2-5\n"
                "description: Generate images using Flare or Sunburst including reverse variants.\n---\n"
            )
            (skills / "fish-audio").mkdir(parents=True)
            (skills / "fish-audio" / "SKILL.md").write_text(
                "---\nname: fish-audio\n"
                "description: Very long description that would otherwise be cut in the middle of a word from upstream.\n---\n"
            )
            (skills / "flux-image").mkdir(parents=True)
            (skills / "flux-image" / "SKILL.md").write_text(
                "---\nname: flux-image\n"
                "description: " + ("word " * 30).strip() + ".\n---\n"
            )

            discovered, extra = generate.discover_agent_skills(ws)
            by_slug = {item["slug"]: item["description"] for item in discovered}
            self.assertEqual(
                set(by_slug.keys()),
                {"gpt-image-2-5", "flux-image", "fish-audio", "suno-music"},
            )
            self.assertEqual(
                by_slug["gpt-image-2-5"],
                "Generate and edit images with GPT Image 2.5 and 2.6.",
            )
            self.assertNotIn("Flare", by_slug["gpt-image-2-5"])
            self.assertNotIn("Sunburst", by_slug["gpt-image-2-5"])
            self.assertNotIn("reverse", by_slug["gpt-image-2-5"].lower())
            self.assertNotIn("...", by_slug["fish-audio"])
            self.assertNotIn("...", by_slug["suno-music"])
            # Fallback truncation for long descriptions must never split a word
            self.assertTrue(by_slug["flux-image"].endswith("word..."))
            self.assertEqual(extra, 1)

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

    def test_render_readme_uses_tables_and_studio_brand_icons(self) -> None:
        icons = {
            "claude": "https://cdn.acedata.cloud/8fnw4v.jpg",
            "suno": "https://cdn.acedata.cloud/l3ffw7.jpg",
        }
        services = [
            {"alias": "claude", "display_name": "Claude AI", "category": "AI Chat"},
            {"alias": "suno", "display_name": "Suno Music Generation", "category": "AI Audio"},
        ]
        mcps = [
            {
                "alias": "suno",
                "dir_name": "SunoMCP",
                "package_name": "mcp-suno",
                "description": "Suno music generation",
                "url": "https://suno.mcp.acedata.cloud/mcp",
            },
            {
                "alias": "claude",
                "dir_name": "ClaudeMCP",
                "package_name": "mcp-claude",
                "description": "Local stdio Claude MCP",
                "url": "",
            },
        ]
        skills = [
            {
                "slug": "suno-music",
                "name": "suno-music",
                "alias": "suno",
                "category": "Music & Audio",
                "description": "Generate songs and lyrics.",
                "url": "https://github.com/AceDataCloud/Skills/tree/main/skills/suno-music",
            }
        ]
        apis = [
            {"alias": "claude", "dir_name": "ClaudeAPI", "label": "Claude API", "url": "https://github.com/AceDataCloud/ClaudeAPI"},
            {"alias": "suno", "dir_name": "SunoAPI", "label": "Suno API", "url": "https://github.com/AceDataCloud/SunoAPI"},
        ]
        rendered = generate.tag_profile_links(
            generate.render_readme(
                [],
                services,
                mcps,
                [],
                apis,
                agent_skills=skills,
                extra_skills_count=80,
                service_icons=icons,
            )
        )

        self.assertIn("| Advantage | Details |", rendered)
        self.assertIn("## Services", rendered)
        self.assertIn("| Service | Category | Platform | API Docs |", rendered)
        self.assertIn(
            '<img src="https://cdn.acedata.cloud/8fnw4v.jpg" width="18" height="18" align="absmiddle" alt="" /> [Claude](https://platform.acedata.cloud/services/claude?utm_source=github)',
            rendered,
        )
        self.assertIn("## Agent Skills", rendered)
        self.assertIn("`npx skills add acedatacloud/skills --skill <skill-name> --yes`", rendered)
        self.assertIn(
            '<img src="https://cdn.acedata.cloud/l3ffw7.jpg" width="18" height="18" align="absmiddle" alt="" /> [`suno-music`](https://github.com/AceDataCloud/Skills/tree/main/skills/suno-music)',
            rendered,
        )
        self.assertIn("| API | Category | Repository |", rendered)
        self.assertNotIn("ClaudeMCP", rendered)
        self.assertNotIn("| — |", rendered)
        self.assertNotIn("hub.acedata.cloud", rendered)
        self.assertNotIn("dify.acedata.cloud", rendered)
        self.assertIn("https://discord.gg/f9GRuKCmRc", rendered)

    def test_committed_profile_workflow_and_tables_invariants(self) -> None:
        profile = (ROOT / "profile" / "README.md").read_text(encoding="utf-8")
        workflow = (ROOT / ".github" / "workflows" / "update-profile.yml").read_text(encoding="utf-8")

        # Scheduled workflow must pull both Skills and Nexior submodules
        self.assertIn("Skills", workflow)
        self.assertIn("Nexior", workflow)

        for forbidden in (
            "## CLI Tools",
            "ClaudeMCP",
            "DiscordBotMCP",
            "DreaminaMCP",
            "FaceTransformMCP",
            "HailuoMCP",
            "HCaptchaMCP",
            "Image2TextMCP",
            "LocalizationMCP",
            "MaestroMCP",
            "RecaptchaMCP",
            "ShortURLMCP",
            "TurnstileMCP",
            "WebExtratorMCP",
            "SoraMCP",
            "SoraCli",
            "SoraAPI",
            "DigitalHumanAPI",
            "DeepSeekAPI",
            "FaceAPI",
            "DreaminaAPI",
            "HailuoAPI",
            "MaestroAPI",
            "ShortURLAPI",
            "WebExtratorAPI",
            "HCaptchaAPI",
            "IdentityAPI",
            "Image2TextAPI",
            "LocalizationAPI",
            "ReCaptchaAPI",
            "TurnstileAPI",
            "sora-video",
            "midjourney-image",
            "face-transform",
            "dreamina-video",
            "hailuo-video",
            "maestro-video",
            "short-url",
            "webextrator",
            "| — |",
            "dify.acedata.cloud",
            "hub.acedata.cloud",
            "discord.gg/aedatacloud",
            "DALL·E / Sora",
            "Short URLAPI",
        ):
            self.assertNotIn(forbidden, profile)

        # Compact header logo (280px) and 6 Markdown tables (no CLI Tools section)
        self.assertIn(
            '<img src="https://cdn.acedata.cloud/logo.png/thumb_450x_" width="280" alt="Ace Data Cloud" />',
            profile,
        )
        for header in (
            "| Advantage | Details |",
            "| Service | Category | Platform | API Docs |",
            "| Server | PyPI | URL | Description |",
            "| Skill | Category | Description |",
            "| API | Category | Repository |",
            "| Service | Description | Link |",
        ):
            self.assertIn(header, profile)

        # Verify exact row counts and 100% verified brand icon coverage across all 4 service tables
        def section_rows(heading: str, next_heading: str) -> list[str]:
            block = profile.split(f"## {heading}", 1)[1].split(f"## {next_heading}", 1)[0]
            return [
                ln
                for ln in block.splitlines()
                if ln.startswith('| <img src="https://')
            ]

        self.assertEqual(len(section_rows("Services", "MCP Servers")), 24)
        mcp_rows = section_rows("MCP Servers", "Agent Skills")
        self.assertEqual(len(mcp_rows), 22)
        for row in mcp_rows:
            self.assertIn(".acedata.cloud/mcp)", row)
        self.assertEqual(len(section_rows("Agent Skills", "API Documentation")), 21)
        self.assertEqual(len(section_rows("API Documentation", "Live Services")), 25)

        # Distinguish API, MCP clients, and hosted MCPs clearly
        self.assertIn("[Claude](https://platform.acedata.cloud/services/claude?utm_source=github)", profile)
        self.assertIn("[AceDataCloud/ClaudeAPI](https://github.com/AceDataCloud/ClaudeAPI)", profile)
        self.assertIn("Claude, Copilot, Codex, Cursor, and VS Code", profile)

        # Agent Skills copy must remain customer-facing with no routing jargon or truncated words
        skills_block = profile.split("## Agent Skills", 1)[1].split("## API Documentation", 1)[0]
        for leaked in ("Flare", "Sunburst", "reverse", "fro...", "tra...", "..."):
            self.assertNotIn(leaked, skills_block)
        self.assertIn("Generate and edit images with GPT Image 2.5 and 2.6.", skills_block)
        self.assertIn("Synthesize speech, browse saved voices, and clone authorized reference audio.", skills_block)
        self.assertIn("Generate songs and lyrics, extend tracks, create covers, and separate vocal stems.", skills_block)

        for forbidden_prompt in ("hub.acedata.cloud", "dify.acedata.cloud", "discord.gg/aedatacloud", "DALL·E / Sora"):
            self.assertNotIn(forbidden_prompt, generate.SYSTEM_PROMPT)


if __name__ == "__main__":
    unittest.main()
