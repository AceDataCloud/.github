#!/usr/bin/env python3
"""Auto-generate AceDataCloud organization profile README.

Collects metadata from multiple sources and renders a deterministic organization
profile README. An optional LLM path is kept for experimentation.

Data sources:
  - GitHub API               (all public repos: name, description, stars, topics)
  - service_api_mapping.json  (service catalog from PlatformBackend submodule)
  - MCP*/pyproject.toml       (MCP server package names and descriptions)

Environment variables:
    GITHUB_TOKEN             - GitHub token for listing org repos
    ACEDATACLOUD_OPENAI_KEY  - Optional API key for the legacy --use-llm mode
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

try:
    import certifi
except ImportError:  # pragma: no cover - optional runtime dependency
    certifi = None

SCRIPT_DIR = Path(__file__).resolve().parent
OUTPUT_PATH = SCRIPT_DIR / "profile" / "README.md"

OPENAI_BASE_URL = "https://api.acedata.cloud/v1"
OPENAI_MODEL = "gpt-4.1-mini"


def build_ssl_context() -> ssl.SSLContext:
    """Create an SSL context that works reliably on local macOS Python installs."""
    if certifi is not None:
        return ssl.create_default_context(cafile=certifi.where())
    return ssl.create_default_context()


SSL_CONTEXT = build_ssl_context()


def fetch_github_repos(token: str) -> list[dict]:
    """Fetch all public non-archived non-fork repos from AceDataCloud org."""
    headers = {
        "Accept": "application/vnd.github.v3+json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "AceDataCloud-Profile-Generator",
    }
    all_repos: list[dict] = []
    page = 1
    while True:
        url = (
            f"https://api.github.com/orgs/AceDataCloud/repos"
            f"?per_page=100&page={page}&type=public"
        )
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=30, context=SSL_CONTEXT) as resp:
            data = json.loads(resp.read())
        for repo in data:
            if repo.get("archived") or repo.get("fork"):
                continue
            all_repos.append(
                {
                    "name": repo["name"],
                    "description": repo.get("description") or "",
                    "html_url": repo["html_url"],
                    "homepage": repo.get("homepage") or "",
                    "stars": repo.get("stargazers_count", 0),
                    "topics": repo.get("topics", []),
                    "language": repo.get("language") or "",
                }
            )
        if len(data) < 100:
            break
        page += 1
    return sorted(all_repos, key=lambda r: r["name"])


SKIP_ALIASES = {
    "aichat",
    "shorturl",
    "localization",
    "midjourney",
    "sora",
    "deepseek",
    "digitalhuman",
    "face",
    "face-change",
    "webextrator",
    "dreamina",
    "hailuo",
    "maestro",
    "hcaptcha",
    "recaptcha",
    "turnstile",
    "image2text",
    "identity",
}
SKIP_CATEGORIES = {"CAPTCHA", "Proxy", "Identity"}
SKIP_TYPES = {"Dataset", "Deployment", "Proxy", "Introduction", "Agent"}
SKIP_TAGS = {"captcha", "proxy", "identity"}

# Aliases excluded from the public org profile (retired, withdrawn, or not featured).
# Filtered in all discover_* helpers so scheduled refreshes never re-add them.
EXCLUDE_ALIASES = {
    "midjourney",
    "sora",
    "deepseek",
    "digitalhuman",
    "face",
    "face-change",
    "webextrator",
    "dreamina",
    "hailuo",
    "maestro",
    "shorturl",
    "localization",
    "hcaptcha",
    "recaptcha",
    "turnstile",
    "image2text",
    "identity",
}

# Map tag values to canonical category names
TAG_TO_CATEGORY = {
    "aichat": "AI Chat",
    "aiimage": "AI Image",
    "aivideo": "AI Video",
    "ai-video": "AI Video",
    "aiaudio": "AI Audio",
    "ai3d": "AI 3D",
}


def _derive_category(svc: dict) -> str:
    """Derive category from explicit field or tags."""
    cat = svc.get("category", "")
    if cat:
        return cat
    for tag in svc.get("tags", []):
        if tag in TAG_TO_CATEGORY:
            return TAG_TO_CATEGORY[tag]
    return "Web & Data"


def _derive_display_name(svc: dict) -> str:
    """Derive display name from explicit field or alias."""
    name = svc.get("display_name", "")
    if name:
        return name
    alias = svc.get("alias", "")
    return alias.replace("-", " ").title()


def load_service_mapping(workspace_root: Path) -> list[dict]:
    """Load the public service catalog from service_api_mapping.json.

    Pre-filters to only include user-facing AI/data services with APIs.
    """
    mapping_path = (
        workspace_root / "PlatformBackend" / "cost" / "service_api_mapping.json"
    )
    if not mapping_path.exists():
        print(f"Warning: {mapping_path} not found", file=sys.stderr)
        return []
    with open(mapping_path) as f:
        services = json.load(f)
    result = []
    for svc in services:
        if svc.get("private"):
            continue
        if svc.get("type", "") in SKIP_TYPES:
            continue
        alias = svc.get("alias", "")
        if alias in SKIP_ALIASES:
            continue
        category = _derive_category(svc)
        if category in SKIP_CATEGORIES:
            continue
        tags = set(svc.get("tags") or [])
        if tags & SKIP_TAGS:
            continue
        raw_apis = svc.get("apis", [])
        if not raw_apis:
            continue
        apis = []
        for a in raw_apis:
            apis.append(
                {
                    "name": a.get("name", ""),
                    "path": a.get("path", ""),
                    "stage": a.get("stage", ""),
                }
            )
        result.append(
            {
                "alias": alias,
                "display_name": _derive_display_name(svc),
                "type": svc.get("type", ""),
                "tags": list(tags),
                "category": category,
                "apis": apis,
            }
        )
    return sorted(result, key=lambda s: s.get("rank", 0))


def _load_sync_yaml(monorepo_dir: Path) -> dict[str, str]:
    """Load sync.yaml from a monorepo dir, returning {subdir: github_repo_name}."""
    sync_path = monorepo_dir / "sync.yaml"
    if not sync_path.exists():
        return {}
    try:
        import yaml
    except ImportError:
        # Fallback: parse simple YAML manually
        mapping: dict[str, str] = {}
        current_key = ""
        with open(sync_path) as f:
            for line in f:
                stripped = line.strip()
                if stripped.startswith("repo:"):
                    repo_full = stripped.split(":", 1)[1].strip()
                    mapping[current_key] = repo_full.split("/")[-1]
                elif (
                    not stripped.startswith("-")
                    and stripped.endswith(":")
                    and not stripped.startswith("mappings")
                ):
                    current_key = stripped.rstrip(":")
        return mapping

    with open(sync_path) as f:
        data = yaml.safe_load(f)
    mappings = data.get("mappings", {})
    return {subdir: info["repo"].split("/")[-1] for subdir, info in mappings.items()}


def _load_tomllib():
    """Import tomllib (3.11+) or tomli fallback."""
    try:
        if sys.version_info >= (3, 11):
            import tomllib

            return tomllib
        try:
            import tomllib  # type: ignore[import]

            return tomllib
        except ImportError:
            import tomli as tomllib  # type: ignore[import,no-redef]

            return tomllib
    except ImportError:
        return None


def _read_hosted_url(mcp_dir: Path) -> str:
    """Return the hosted streamable-http MCP URL from server.json, or "" if absent."""
    server_json = mcp_dir / "server.json"
    if not server_json.exists():
        return ""
    try:
        with open(server_json, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return ""
    remotes = data.get("remotes", [])
    for remote in remotes:
        if remote.get("type") == "streamable-http" and remote.get("url"):
            return remote["url"]
    for remote in remotes:
        if remote.get("url"):
            return remote["url"]
    return ""


def _load_mcp_catalog(mcps_dir: Path) -> dict[str, dict]:
    """Load MCPs/scripts/mcp_catalog.json service metadata when present."""
    catalog_path = mcps_dir / "scripts" / "mcp_catalog.json"
    if not catalog_path.exists():
        return {}
    try:
        with open(catalog_path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    services = data.get("services")
    return services if isinstance(services, dict) else {}


def discover_mcp_servers(workspace_root: Path) -> list[dict]:
    """Discover hosted active MCP servers from MCPs/*/pyproject.toml or legacy MCP*/."""
    tomllib = _load_tomllib()
    if tomllib is None:
        print("Warning: tomllib/tomli not available", file=sys.stderr)
        return []

    servers = []

    # New monorepo layout: MCPs/<name>/pyproject.toml
    mcps_dir = workspace_root / "MCPs"
    if mcps_dir.is_dir():
        repo_names = _load_sync_yaml(mcps_dir)
        catalog = _load_mcp_catalog(mcps_dir)
        for subdir in sorted(mcps_dir.iterdir()):
            pyproject = subdir / "pyproject.toml"
            if not subdir.is_dir() or not pyproject.exists():
                continue
            if subdir.name in EXCLUDE_ALIASES:
                continue
            entry = catalog.get(subdir.name, {})
            if entry.get("status") == "retired":
                continue
            if (entry.get("registry") or {}).get("local_only") is True:
                continue
            hosted_url = _read_hosted_url(subdir)
            if not hosted_url:
                continue
            with open(pyproject, "rb") as f:
                data = tomllib.load(f)
            project = data.get("project", {})
            pkg_name = project.get("name", "")
            desc = project.get("description", "")
            if not pkg_name:
                continue
            for prefix in ("MCP Server for ", "MCP Server of "):
                if desc.startswith(prefix):
                    desc = desc[len(prefix) :]
                    break
            for suffix in (" via AceDataCloud API", " via Ace Data Cloud API"):
                if desc.endswith(suffix):
                    desc = desc[: -len(suffix)]
                    break
            # Use sync.yaml mapping for GitHub repo name, fallback to subdir name
            github_repo = repo_names.get(subdir.name, subdir.name)
            servers.append(
                {
                    "alias": subdir.name,
                    "dir_name": github_repo,
                    "package_name": pkg_name,
                    "description": desc,
                    "url": hosted_url,
                }
            )
        if servers:
            return servers

    # Legacy layout: MCP<Name>/pyproject.toml (individual submodules)
    for mcp_dir in sorted(workspace_root.glob("MCP*")):
        pyproject = mcp_dir / "pyproject.toml"
        if not pyproject.exists():
            continue
        hosted_url = _read_hosted_url(mcp_dir)
        if not hosted_url:
            continue
        with open(pyproject, "rb") as f:
            data = tomllib.load(f)
        project = data.get("project", {})
        pkg_name = project.get("name", "")
        desc = project.get("description", "")
        if not pkg_name:
            continue
        for prefix in ("MCP Server for ", "MCP Server of "):
            if desc.startswith(prefix):
                desc = desc[len(prefix) :]
                break
        for suffix in (" via AceDataCloud API", " via Ace Data Cloud API"):
            if desc.endswith(suffix):
                desc = desc[: -len(suffix)]
                break
        servers.append(
            {
                "dir_name": mcp_dir.name,
                "package_name": pkg_name,
                "description": desc,
                "url": hosted_url,
            }
        )
    return servers


def discover_cli_tools(workspace_root: Path) -> list[dict]:
    """Discover CLI tools from Clis/*/pyproject.toml (monorepo)."""
    tomllib = _load_tomllib()
    if tomllib is None:
        return []

    clis_dir = workspace_root / "Clis"
    if not clis_dir.is_dir():
        return []

    repo_names = _load_sync_yaml(clis_dir)
    tools = []
    for subdir in sorted(clis_dir.iterdir()):
        pyproject = subdir / "pyproject.toml"
        if not subdir.is_dir() or not pyproject.exists():
            continue
        if subdir.name in EXCLUDE_ALIASES:
            continue
        with open(pyproject, "rb") as f:
            data = tomllib.load(f)
        project = data.get("project", {})
        pkg_name = project.get("name", "")
        desc = project.get("description", "")
        if not pkg_name:
            continue
        for prefix in ("CLI tool for ", "CLI for "):
            if desc.startswith(prefix):
                desc = desc[len(prefix) :]
                break
        for suffix in (" via AceDataCloud API", " via Ace Data Cloud API"):
            if desc.endswith(suffix):
                desc = desc[: -len(suffix)]
                break
        github_repo = repo_names.get(subdir.name, subdir.name)
        tools.append(
            {
                "alias": subdir.name,
                "dir_name": github_repo,
                "package_name": pkg_name,
                "description": desc,
            }
        )
    return tools


def pypi_package_exists(name: str, cache: dict[str, bool]) -> bool:
    """Return True if a PyPI package exists. Cached. Network failures default to True
    so we don't accidentally drop valid rows when offline."""
    if not name:
        return False
    if name in cache:
        return cache[name]
    url = f"https://pypi.org/pypi/{name}/json"
    headers = {"User-Agent": "AceDataCloud-Profile-Generator"}
    try:
        req = urllib.request.Request(url, headers=headers, method="HEAD")
        with urllib.request.urlopen(req, timeout=15, context=SSL_CONTEXT) as resp:
            exists = 200 <= resp.status < 300
    except urllib.error.HTTPError as e:
        exists = e.code != 404
    except Exception as e:
        print(f"  Warning: PyPI check failed for {name}: {e}", file=sys.stderr)
        exists = True
    cache[name] = exists
    return exists


class TransientHostedMcpCheckError(RuntimeError):
    """Raised when a hosted MCP probe fails with a transient 5xx or timeout."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so MCP probes never follow cross-origin redirects."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_MCP_INITIALIZE_PAYLOAD = json.dumps(
    {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {
                "name": "acedatacloud-profile-generator",
                "version": "1.0",
            },
        },
    }
).encode("utf-8")


def _origin_tuple(url: str) -> tuple[str, str, int]:
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    port = parts.port or (443 if scheme == "https" else 80)
    return (scheme, host, port)


def _is_valid_mcp_initialize_response(content_type: str, body: bytes) -> bool:
    """Verify a 200 OK body contains an actual MCP JSON-RPC initialize result."""
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    if ctype not in ("application/json", "text/event-stream"):
        return False
    text = body.decode("utf-8", errors="replace").strip()
    if not text:
        return False

    candidates: list[str] = []
    if ctype == "application/json":
        candidates.append(text)
    else:
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("data:"):
                payload = stripped[5:].strip()
                if payload:
                    candidates.append(payload)

    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        if data.get("jsonrpc") != "2.0":
            continue
        result = data.get("result")
        if isinstance(result, dict) and (
            isinstance(result.get("protocolVersion"), str)
            or isinstance(result.get("serverInfo"), dict)
        ):
            return True
    return False


def _verify_mcp_oauth_challenge(
    endpoint_url: str,
    www_authenticate: str,
    opener: urllib.request.OpenerDirector,
) -> bool:
    """Verify a 401 challenge advertises same-origin MCP OAuth protected-resource metadata."""
    if not www_authenticate or "bearer" not in www_authenticate.lower():
        return False
    match = re.search(r'resource_metadata="([^"]+)"', www_authenticate)
    if not match:
        return False
    metadata_url = match.group(1).strip()
    meta_parts = urlsplit(metadata_url)
    if meta_parts.scheme.lower() != "https" or not meta_parts.hostname:
        return False
    endpoint_origin = _origin_tuple(endpoint_url)
    if _origin_tuple(metadata_url) != endpoint_origin:
        return False

    meta_req = urllib.request.Request(
        metadata_url,
        headers={
            "User-Agent": "AceDataCloud-Profile-Generator",
            "Accept": "application/json",
        },
        method="GET",
    )
    try:
        with opener.open(meta_req, timeout=15) as resp:
            if resp.status != 200:
                return False
            data = json.loads(resp.read(65536).decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as e:
        if 500 <= e.code < 600:
            raise TransientHostedMcpCheckError(
                f"Transient HTTP {e.code} fetching OAuth metadata {metadata_url}"
            ) from e
        return False
    except urllib.error.URLError as e:
        if isinstance(e.reason, (ssl.SSLError, socket.gaierror)):
            return False
        raise TransientHostedMcpCheckError(
            f"Transient network error fetching OAuth metadata {metadata_url}: {e}"
        ) from e
    except (TimeoutError, socket.timeout) as e:
        raise TransientHostedMcpCheckError(
            f"Timeout fetching OAuth metadata {metadata_url}: {e}"
        ) from e
    except (ValueError, OSError):
        return False

    if not isinstance(data, dict):
        return False
    resource = data.get("resource")
    if not isinstance(resource, str) or not resource.startswith("https://"):
        return False
    if _origin_tuple(resource) != endpoint_origin:
        return False
    auth_servers = data.get("authorization_servers")
    if not isinstance(auth_servers, list) or not any(
        isinstance(server, str) and server.startswith("https://")
        for server in auth_servers
    ):
        return False
    return True


def hosted_mcp_url_is_live(
    url: str,
    cache: dict[str, bool],
    opener: urllib.request.OpenerDirector | None = None,
) -> bool:
    """Return True only when an HTTPS MCP endpoint provides MCP-specific live evidence.

    Accepts:
      - HTTP 200 with a valid JSON-RPC 2.0 MCP initialize result (JSON or SSE), OR
      - HTTP 401 Bearer challenge whose same-origin OAuth protected-resource metadata
        resolves over HTTPS with a matching resource and HTTPS authorization_servers.

    Rejects plain HTML 200, generic 403/404/405/410, redirects, invalid TLS certs
    (e.g. self-signed default ingress certs), and DNS NXDOMAIN.
    Raises TransientHostedMcpCheckError on upstream 5xx or network timeouts so the
    caller preserves the existing profile instead of certifying an unverified URL.
    """
    if not url or not url.startswith("https://"):
        return False
    parts = urlsplit(url)
    if not parts.hostname:
        return False
    if url in cache:
        return cache[url]

    if opener is None:
        opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=SSL_CONTEXT),
            _NoRedirectHandler(),
        )

    req = urllib.request.Request(
        url,
        data=_MCP_INITIALIZE_PAYLOAD,
        headers={
            "User-Agent": "AceDataCloud-Profile-Generator",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
        method="POST",
    )
    try:
        with opener.open(req, timeout=15) as resp:
            if resp.status != 200:
                live = False
            else:
                live = _is_valid_mcp_initialize_response(
                    resp.headers.get("Content-Type", ""),
                    resp.read(65536),
                )
    except urllib.error.HTTPError as e:
        if e.code == 401:
            live = _verify_mcp_oauth_challenge(
                url,
                e.headers.get("WWW-Authenticate", ""),
                opener,
            )
        elif 500 <= e.code < 600:
            raise TransientHostedMcpCheckError(
                f"Transient HTTP {e.code} checking hosted MCP endpoint {url}"
            ) from e
        else:
            live = False
    except urllib.error.URLError as e:
        if isinstance(e.reason, (ssl.SSLError, socket.gaierror)):
            live = False
        else:
            raise TransientHostedMcpCheckError(
                f"Transient network error checking hosted MCP endpoint {url}: {e}"
            ) from e
    except ssl.SSLError:
        live = False
    except (TimeoutError, socket.timeout) as e:
        raise TransientHostedMcpCheckError(
            f"Timeout checking hosted MCP endpoint {url}: {e}"
        ) from e

    cache[url] = live
    return live


def filter_existing(
    items: list[dict],
    repo_names: set[str],
    repo_key: str,
    pypi_key: str | None,
    label: str,
    pypi_cache: dict[str, bool],
    url_key: str | None = None,
    url_cache: dict[str, bool] | None = None,
) -> list[dict]:
    """Drop items whose GitHub repo, PyPI package, or hosted URL is missing/unavailable.
    If repo_names is empty (no GitHub data fetched), no GitHub-side filtering happens."""
    kept: list[dict] = []
    if url_cache is None:
        url_cache = {}
    for item in items:
        name = item.get(repo_key, "")
        if repo_names and name not in repo_names:
            print(
                f"  Skipping {label}: GitHub repo AceDataCloud/{name} not found",
                file=sys.stderr,
            )
            continue
        if pypi_key:
            pkg = item.get(pypi_key, "")
            if pkg and not pypi_package_exists(pkg, pypi_cache):
                print(
                    f"  Skipping {label}: PyPI package {pkg} not found",
                    file=sys.stderr,
                )
                continue
        if url_key:
            hosted_url = item.get(url_key, "")
            if not hosted_url or not hosted_mcp_url_is_live(hosted_url, url_cache):
                print(
                    f"  Skipping {label}: hosted MCP URL unavailable ({hosted_url or 'missing'})",
                    file=sys.stderr,
                )
                continue
        kept.append(item)
    return kept


def discover_api_repos(workspace_root: Path) -> list[dict]:
    """Discover API doc repos from APIs/*/README.md (monorepo)."""
    apis_dir = workspace_root / "APIs"
    if not apis_dir.is_dir():
        return []

    repo_names = _load_sync_yaml(apis_dir)
    repos = []
    for subdir in sorted(apis_dir.iterdir()):
        if not subdir.is_dir() or not (subdir / "README.md").exists():
            continue
        if subdir.name in EXCLUDE_ALIASES:
            continue
        github_repo = repo_names.get(subdir.name, subdir.name)
        label = split_camel_case(github_repo)
        repos.append(
            {
                "alias": subdir.name,
                "dir_name": github_repo,
                "label": label,
                "url": f"https://github.com/AceDataCloud/{github_repo}",
            }
        )
    return repos


# Map Nexior CAPABILITY_ICONS keys (studio.acedata.cloud) to canonical service aliases.
STUDIO_CAPABILITY_TO_ALIAS = {
    "chatgpt": "openai",
    "openaiimage": "gpt-image-2-5",
    "grok": "grok",
    "gemini": "gemini",
    "claude": "claude",
    "glm": "glm",
    "kimi": "kimi",
    "mimo": "mimo",
    "suno": "suno",
    "luma": "luma",
    "kling": "kling",
    "veo": "veo",
    "flux": "flux",
    "hailuo": "hailuo",
    "minimax": "minimax",
    "nanobanana": "nano-banana",
    "seedream": "seedream",
    "qwenimage": "qwen-image",
    "seedance": "seedance",
    "maestro": "maestro",
    "wan": "wan",
    "producer": "producer",
    "acemusic": "acemusic",
    "serp": "serp",
    "fish": "fish",
    "webextrator": "webextrator",
}

SKILL_TO_SERVICE_ALIAS = {
    "ace-music": "acemusic",
    "acedatacloud": "acedatacloud",
    "ai-chat": "aichat",
    "dreamina-video": "dreamina",
    "face-transform": "face",
    "fish-audio": "fish",
    "flux-image": "flux",
    "google-search": "serp",
    "gpt-image-2-5": "gpt-image-2-5",
    "grok-video": "grok",
    "hailuo-video": "hailuo",
    "happyhorse-video": "happyhorse",
    "kling-video": "kling",
    "luma-video": "luma",
    "maestro-video": "maestro",
    "minimax-video": "minimax",
    "nano-banana-image": "nano-banana",
    "producer-music": "producer",
    "qwen-image": "qwen-image",
    "seedance-video": "seedance",
    "seedream-image": "seedream",
    "short-url": "shorturl",
    "suno-music": "suno",
    "tripo-3d": "tripo",
    "veo-video": "veo",
    "wan-video": "wan",
    "webextrator": "webextrator",
}

SKILL_CATEGORY_MAP = {
    "ai-chat": "LLM Chat",
    "google-search": "Web & Data",
    "webextrator": "Web & Data",
    "short-url": "Web & Data",
    "gpt-image-2-5": "Image Generation",
    "flux-image": "Image Generation",
    "qwen-image": "Image Generation",
    "seedream-image": "Image Generation",
    "nano-banana-image": "Image Generation",
    "face-transform": "Image Generation",
    "luma-video": "Video Generation",
    "veo-video": "Video Generation",
    "kling-video": "Video Generation",
    "hailuo-video": "Video Generation",
    "minimax-video": "Video Generation",
    "grok-video": "Video Generation",
    "happyhorse-video": "Video Generation",
    "seedance-video": "Video Generation",
    "maestro-video": "Video Generation",
    "dreamina-video": "Video Generation",
    "wan-video": "Video Generation",
    "ace-music": "Music & Audio",
    "suno-music": "Music & Audio",
    "producer-music": "Music & Audio",
    "fish-audio": "Music & Audio",
    "tripo-3d": "3D Generation",
    "acedatacloud": "Account & Platform",
}

SKILL_CATEGORY_ORDER = [
    "LLM Chat",
    "Image Generation",
    "Video Generation",
    "Music & Audio",
    "3D Generation",
    "Web & Data",
    "Account & Platform",
]

# Concise customer-facing overrides for Skills whose SKILL.md first sentence is
# overly long or mentions internal routing/variant names.
SKILL_DESCRIPTION_OVERRIDES = {
    "gpt-image-2-5": "Generate and edit images with GPT Image 2.5 and 2.6.",
    "fish-audio": "Synthesize speech, browse saved voices, and clone authorized reference audio.",
    "suno-music": "Generate songs and lyrics, extend tracks, create covers, and separate vocal stems.",
}

EXCLUDE_SKILLS = {
    "sora-video",
    "midjourney-image",
    "face-transform",
    "webextrator",
    "dreamina-video",
    "hailuo-video",
    "maestro-video",
    "short-url",
    "ace-recharge-card",
    "capability-spotlight-video",
    "cos-upload",
    "content-fanout",
    "gpt-image-2",
    "apple-notes",
    "onepage-pdf",
    "turnstile",
}

API_ALIAS_CATEGORY = {
    "aichat": "LLM Chat",
    "claude": "LLM Chat",
    "gemini": "LLM Chat",
    "glm": "LLM Chat",
    "grok": "LLM Chat",
    "kimi": "LLM Chat",
    "mimo": "LLM Chat",
    "openai": "LLM Chat",
    "face": "Image Generation",
    "flux": "Image Generation",
    "nanobanana": "Image Generation",
    "qwen-image": "Image Generation",
    "seedream": "Image Generation",
    "dreamina": "Video Generation",
    "hailuo": "Video Generation",
    "happyhorse": "Video Generation",
    "kling": "Video Generation",
    "luma": "Video Generation",
    "maestro": "Video Generation",
    "minimax": "Video Generation",
    "seedance": "Video Generation",
    "veo": "Video Generation",
    "wan": "Video Generation",
    "acemusic": "Music & Audio",
    "fish": "Music & Audio",
    "producer": "Music & Audio",
    "suno": "Music & Audio",
    "tripo": "3D Generation",
    "serp": "Web & Data",
    "shorturl": "Web & Data",
    "webextrator": "Web & Data",
    "localization": "Web & Data",
    "identity": "Verification & Utility",
    "hcaptcha": "Verification & Utility",
    "image2text": "Verification & Utility",
    "recaptcha": "Verification & Utility",
    "turnstile": "Verification & Utility",
}

API_CATEGORY_ORDER = [
    "LLM Chat",
    "Image Generation",
    "Video Generation",
    "Music & Audio",
    "3D Generation",
    "Web & Data",
    "Verification & Utility",
]

DEVELOPER_ADVANTAGES = [
    ("Unified Access", "One API key for multiple AI providers and model families"),
    ("OpenAI-Compatible Gateway", "Drop-in `/v1/chat/completions` and `/v1/responses` integration"),
    ("Multimodal Coverage", "Production-ready APIs for chat, image, video, music, 3D, and search"),
    ("Global Onboarding", "Multilingual documentation and quickstart guides for global developers"),
    ("Agent & MCP Ecosystem", "Hosted HTTPS MCP servers and Agent Skills for Claude, Copilot, Codex, Cursor, and VS Code"),
    ("Unified Operations", "Billing, usage tracking, API key scopes, and analytics in one developer platform"),
]


def _load_nexior_brand_icons(workspace_root: Path) -> dict[str, str]:
    """Read official Studio service brand logos from Nexior/src/constants/."""
    const_dir = workspace_root / "Nexior" / "src" / "constants"
    if not const_dir.is_dir():
        return {}
    const_values: dict[str, str] = {}
    for ts_file in sorted(const_dir.glob("*.ts")):
        try:
            text = ts_file.read_text(encoding="utf-8")
        except OSError:
            continue
        for match in re.finditer(
            r"""export\s+const\s+([A-Z0-9_]+)\s*=\s*['"](https://[^'"]+)['"]""",
            text,
        ):
            const_values[match.group(1)] = match.group(2)

    cap_path = const_dir / "capabilities.ts"
    studio_raw: dict[str, str] = {}
    if cap_path.exists():
        cap_text = cap_path.read_text(encoding="utf-8")
        block_match = re.search(
            r"export\s+const\s+CAPABILITY_ICONS[^=]*=\s*\{(.*?)\};",
            cap_text,
            re.S,
        )
        if block_match:
            for line in block_match.group(1).splitlines():
                entry = re.match(r"\s*([a-zA-Z0-9_]+)\s*:\s*([A-Z0-9_]+)", line)
                if entry and entry.group(2) in const_values:
                    studio_raw[entry.group(1)] = const_values[entry.group(2)]
    if "CHAT_MODEL_ICON_GLM" in const_values:
        studio_raw["glm"] = const_values["CHAT_MODEL_ICON_GLM"]

    icons: dict[str, str] = {}
    for cap_key, alias in STUDIO_CAPABILITY_TO_ALIAS.items():
        if cap_key in studio_raw:
            icons[alias] = studio_raw[cap_key]
    return icons


def _fetch_platform_service_icons() -> dict[str, str]:
    """Fetch official service icon_url values from the public Ace Data Cloud catalog API."""
    icons: dict[str, str] = {}
    headers = {
        "User-Agent": "AceDataCloud-Profile-Generator",
        "Accept": "application/json",
    }
    for offset in (0, 100, 200):
        url = f"https://platform.acedata.cloud/api/v1/services/?limit=100&offset={offset}"
        try:
            req = urllib.request.Request(url, headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=15, context=SSL_CONTEXT) as resp:
                data = json.loads(resp.read())
        except Exception as exc:
            print(
                f"  Warning: Platform service icon fetch failed at offset {offset}: {exc}",
                file=sys.stderr,
            )
            break
        items = data.get("items") or []
        for item in items:
            alias = (item.get("alias") or "").strip().lower()
            icon_url = (item.get("icon_url") or "").strip()
            if alias and icon_url.startswith("https://"):
                icons[alias] = icon_url
        if len(items) < 100:
            break
    return icons


def _load_mcp_catalog_icons(workspace_root: Path) -> dict[str, str]:
    """Read verified icon URLs from MCPs/scripts/mcp_catalog.json as a supplement."""
    mcps_dir = workspace_root / "MCPs"
    if not mcps_dir.is_dir():
        return {}
    catalog = _load_mcp_catalog(mcps_dir)
    icons: dict[str, str] = {}
    for key, entry in catalog.items():
        if not isinstance(entry, dict):
            continue
        icon_url = ((entry.get("registry") or {}).get("icon") or {}).get("src") or ""
        if not icon_url and isinstance(entry.get("runtime_icon"), dict):
            icon_url = entry["runtime_icon"].get("src") or ""
        if isinstance(icon_url, str) and icon_url.startswith("https://"):
            icons[key.lower()] = icon_url
    return icons


def load_service_icons(
    workspace_root: Path,
    fetch_remote_api: bool = True,
) -> dict[str, str]:
    """Load verified per-service brand logo URLs.

    Priority:
      1. Nexior/src/constants/ (Studio CAPABILITY_ICONS & chat brand logos)
      2. Public Platform services catalog API (icon_url)
      3. MCPs/scripts/mcp_catalog.json (registry/runtime icons)
    """
    icons: dict[str, str] = {}
    icons.update(_load_mcp_catalog_icons(workspace_root))
    if fetch_remote_api:
        icons.update(_fetch_platform_service_icons())
    # Studio (Nexior) icons take highest precedence for shared services.
    icons.update(_load_nexior_brand_icons(workspace_root))
    return icons


def resolve_service_icon(alias: str, icons: dict[str, str]) -> str:
    """Resolve a canonical brand icon URL for a service/MCP/CLI/API/Skill alias."""
    key = (alias or "").strip().lower()
    if not key or not icons:
        return ""
    candidates = [key]
    aliases_map = {
        "nanobanana": ["nano-banana"],
        "nano-banana": ["nanobanana"],
        "face": ["face-change"],
        "face-change": ["face"],
        "adc": ["acedatacloud"],
        "gpt-image-2-5": ["openai"],
    }
    if key in SKILL_TO_SERVICE_ALIAS:
        mapped = SKILL_TO_SERVICE_ALIAS[key]
        if mapped not in candidates:
            candidates.append(mapped)
    for extra in list(candidates):
        for alt in aliases_map.get(extra, []):
            if alt not in candidates:
                candidates.append(alt)
    for cand in candidates:
        if cand in icons:
            return icons[cand]
    return ""


def format_brand_cell(label: str, icon_url: str) -> str:
    """Render a uniform 18x18 brand logo immediately left of a service title/link."""
    if not icon_url:
        return label
    return f'<img src="{icon_url}" width="18" height="18" align="absmiddle" alt="" /> {label}'


def _parse_skill_frontmatter(skill_md: Path) -> dict[str, object]:
    """Parse name, description, and whether connections: is declared in SKILL.md."""
    try:
        text = skill_md.read_text(encoding="utf-8")
    except OSError:
        return {}
    match = re.match(r"^---\s*\n(.*?)\n---", text, re.S)
    if not match:
        return {}
    fm = match.group(1)
    name_match = re.search(r"^name:\s*(.+)$", fm, re.M)
    name = (
        name_match.group(1).strip().strip("\"'")
        if name_match
        else skill_md.parent.name
    )
    has_connections = bool(re.search(r"^connections:", fm, re.M))

    desc = ""
    desc_match = re.search(r"^description:\s*(.*)$", fm, re.M)
    if desc_match:
        val = desc_match.group(1).strip()
        if val in ("|", ">", "|-", ">-"):
            buf: list[str] = []
            for line in fm[desc_match.end() :].splitlines():
                if not line:
                    continue
                if line.startswith("  ") or line.startswith("\t"):
                    buf.append(line.strip())
                else:
                    break
            desc = " ".join(buf)
        else:
            desc = val.strip("\"'")

    # Keep a crisp action sentence for scannable table cells.
    sentences = re.split(r"(?<=[.!?])\s+", desc, maxsplit=2) if desc else []
    first_sentence = sentences[0].strip() if sentences else ""
    if (
        len(sentences) > 1
        and first_sentence.lower().endswith("by ace data cloud.")
    ):
        first_sentence = sentences[1].strip()
    first_sentence = first_sentence.replace("|", "/")
    if len(first_sentence) > 115:
        clipped = first_sentence[:112]
        if " " in clipped:
            clipped = clipped.rsplit(" ", 1)[0]
        first_sentence = clipped.rstrip(" ,;:-") + "..."

    return {
        "name": name,
        "description": first_sentence,
        "has_connections": has_connections,
    }


def discover_agent_skills(workspace_root: Path) -> tuple[list[dict], int]:
    """Discover published AceDataCloud Agent Skills from Skills/skills/*/SKILL.md.

    Returns (service_skills, extra_skills_count) where service_skills are the core
    public AceDataCloud AI/API service skills and extra_skills_count counts additional
    connector/publishing/utility skills available in AceDataCloud/Skills.
    """
    skills_dir = workspace_root / "Skills" / "skills"
    if not skills_dir.is_dir():
        return [], 0

    service_skills: list[dict] = []
    extra_count = 0
    for subdir in sorted(skills_dir.iterdir()):
        skill_md = subdir / "SKILL.md"
        if not subdir.is_dir() or not skill_md.exists():
            continue
        meta = _parse_skill_frontmatter(skill_md)
        if not meta:
            continue
        slug = subdir.name
        if slug in EXCLUDE_SKILLS:
            continue
        if meta.get("has_connections") and slug != "acedatacloud":
            extra_count += 1
            continue
        category = SKILL_CATEGORY_MAP.get(slug)
        if not category:
            extra_count += 1
            continue
        service_skills.append(
            {
                "slug": slug,
                "name": str(meta.get("name") or slug),
                "alias": SKILL_TO_SERVICE_ALIAS.get(slug, slug),
                "category": category,
                "description": SKILL_DESCRIPTION_OVERRIDES.get(
                    slug, str(meta.get("description") or "")
                ),
                "url": f"https://github.com/AceDataCloud/Skills/tree/main/skills/{slug}",
            }
        )

    order_index = {cat: idx for idx, cat in enumerate(SKILL_CATEGORY_ORDER)}
    service_skills.sort(
        key=lambda item: (order_index.get(item["category"], 99), item["slug"])
    )
    return service_skills, extra_count

def call_llm(system_prompt: str, user_prompt: str, api_key: str) -> str:
    """Call the OpenAI-compatible API at api.acedata.cloud."""
    url = f"{OPENAI_BASE_URL}/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }
    payload = {
        "model": OPENAI_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.3,
        "max_tokens": 8192,
    }

    print(f"\n{'=' * 60}", file=sys.stderr)
    print("LLM REQUEST", file=sys.stderr)
    print(f"{'=' * 60}", file=sys.stderr)
    print(f"  URL:         {url}", file=sys.stderr)
    print(f"  Model:       {OPENAI_MODEL}", file=sys.stderr)
    print(f"  Temperature: {payload['temperature']}", file=sys.stderr)
    print(f"  Max tokens:  {payload['max_tokens']}", file=sys.stderr)
    print(f"\n  System prompt ({len(system_prompt)} chars):", file=sys.stderr)
    print(
        f"  {system_prompt[:500]}{'...' if len(system_prompt) > 500 else ''}",
        file=sys.stderr,
    )
    print(f"\n  User prompt ({len(user_prompt)} chars):", file=sys.stderr)
    print(
        f"  {user_prompt[:2000]}{'...' if len(user_prompt) > 2000 else ''}",
        file=sys.stderr,
    )
    print(f"{'=' * 60}", file=sys.stderr)

    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=120, context=SSL_CONTEXT) as resp:
        data = json.loads(resp.read())

    content = data["choices"][0]["message"]["content"].strip()
    usage = data.get("usage", {})

    print(f"\n{'=' * 60}", file=sys.stderr)
    print("LLM RESPONSE", file=sys.stderr)
    print(f"{'=' * 60}", file=sys.stderr)
    if usage:
        print(
            f"  Prompt tokens:     {usage.get('prompt_tokens', 'N/A')}", file=sys.stderr
        )
        print(
            f"  Completion tokens: {usage.get('completion_tokens', 'N/A')}",
            file=sys.stderr,
        )
        print(
            f"  Total tokens:      {usage.get('total_tokens', 'N/A')}", file=sys.stderr
        )
    print(f"  Response length:   {len(content)} chars", file=sys.stderr)
    print("\n  Full response:", file=sys.stderr)
    print(content, file=sys.stderr)
    print(f"{'=' * 60}\n", file=sys.stderr)

    return content


SERVICE_CATEGORY_ORDER = [
    "AI Chat",
    "AI Image",
    "AI Video",
    "AI Audio",
    "AI 3D",
    "Web & Data",
]

SERVICE_CATEGORY_LABELS = {
    "AI Chat": "LLM Chat",
    "AI Image": "Image Generation",
    "AI Video": "Video Generation",
    "AI Audio": "Music & Audio",
    "AI 3D": "3D Generation",
    "Web & Data": "Web Search",
}

FEATURED_REPO_ORDER = [
    ".github",
    "Docs",
    "MCPs",
    "Clis",
    "APIs",
    "Skills",
    "Nexior",
    "FacilitatorX402",
]

FEATURED_REPO_PURPOSE = {
    ".github": "Organization profile and GitHub entry point for Ace Data Cloud's AI API and MCP ecosystem",
    "Docs": "Global API documentation, quickstart guides, and OpenAPI references for Ace Data Cloud services",
    "MCPs": "Monorepo for all MCP (Model Context Protocol) servers — image, video, music, search, and more",
    "Clis": "Monorepo for all CLI tools — generate images, videos, and music from the terminal",
    "APIs": "Monorepo for all API documentation repositories",
    "Skills": "Agent Skills repository for Claude Code, GitHub Copilot, Gemini CLI, OpenHands, Roo Code, and other coding agents",
    "Nexior": "Consumer AI application for chat, image generation, video generation, and music creation",
    "FacilitatorX402": "X402 payment facilitator for AI API billing with Solana USDC and Base USDC support",
}

LIVE_SERVICES = [
    (
        "Developer Platform",
        "https://platform.acedata.cloud",
        "API keys, docs, billing, analytics",
    ),
    ("API Gateway", "https://api.acedata.cloud", "OpenAI-compatible REST API endpoint"),
    (
        "Nexior",
        "https://studio.acedata.cloud",
        "Consumer app - chat, generate images, video, music",
    ),
    (
        "Documentation",
        "https://docs.acedata.cloud",
        "Quickstart guides and API references",
    ),
    ("Status", "https://status.acedata.cloud", "Real-time service health monitoring"),
    ("Roadmap", "https://roadmap.acedata.cloud", "Public feature roadmap"),
]

AGENT_SURFACES = [
    (
        "Agent Skills",
        "https://github.com/AceDataCloud/Skills",
        "18 reusable skills for 15+ coding agents including Claude Code, GitHub Copilot, Gemini CLI, OpenHands, Roo Code, and TRAE",
    ),
    (
        "VS Code MCP Extension",
        "https://github.com/AceDataCloud/VSCodeMCP",
        "Marketplace-ready VS Code extension bundling 11 hosted and local MCP server integrations for Copilot Chat",
    ),
]


def clean_brand_name(display_name: str) -> str:
    """Normalize service names for the public category table."""
    replacements = {
        "OpenAI generation": "GPT / GPT Image",
        "Gemini AI": "Gemini",
        "Claude AI": "Claude",
        "ByteDance Seedream Image Generation": "Seedream",
        "ByteDance Seedance Video Generation": "Seedance",
        "Nano Banana Image Generation": "NanoBanana",
        "Flux Image Generation": "Flux",
        "Art QR Code Generation": "QR Art",
        "Face Transformation": "Face Transform",
        "Veo Video Generation": "Veo",
        "Kling video generation": "Kling",
        "Tongyi Wansiang Video Generation": "Wan (Alibaba)",
        "Luma Video Generation": "Luma",
        "Hailuo Video Generation": "Hailuo",
        "HappyHorse Video": "HappyHorse",
        "Minimax": "MiniMax",
        "Pixverse AI video generation": "Pixverse",
        "Suno Music Generation": "Suno",
        "Fish voice generation": "Fish Audio",
        "Fish music generation": "Fish Audio",
        "Producer Music Generation": "Producer",
        "Search Engine": "Google SERP",
        "WebExtrator Web Render & Extract": "WebExtrator",
    }
    if display_name in replacements:
        return replacements[display_name]

    name = display_name.replace("Generation", "").replace("generation", "")
    name = name.replace("AI", "").replace("  ", " ").strip(" -")
    return name.strip()


def build_service_rows(services: list[dict]) -> list[tuple[str, str]]:
    """Build service category rows in a stable order."""
    grouped: dict[str, list[str]] = {key: [] for key in SERVICE_CATEGORY_ORDER}
    for service in services:
        category = service.get("category", "Web & Data")
        if category not in grouped:
            continue
        brand = clean_brand_name(service.get("display_name", service.get("alias", "")))
        if brand and brand not in grouped[category]:
            grouped[category].append(brand)

    rows = []
    for category in SERVICE_CATEGORY_ORDER:
        labels = grouped[category]
        if not labels:
            continue
        rows.append((SERVICE_CATEGORY_LABELS[category], ", ".join(labels)))
    return rows


def split_camel_case(name: str) -> str:
    """Convert CamelCase repo names to spaced labels."""
    special_cases = {
        "ACEMusicAPI": "ACE Music API",
        "AiChatAPI": "AI Chat API",
        "GlmAPI": "GLM API",
        "HCaptchaAPI": "hCaptcha API",
        "Image2TextAPI": "Image2Text API",
        "MiMoAPI": "MiMo API",
        "MiniMaxAPI": "MiniMax API",
        "OpenAIAPI": "OpenAI API",
        "ReCaptchaAPI": "reCAPTCHA API",
        "ShortURLAPI": "Short URL API",
        "WebExtratorAPI": "WebExtrator API",
    }
    if name in special_cases:
        return special_cases[name]

    chars: list[str] = []
    for index, char in enumerate(name):
        if index > 0 and char.isupper() and not name[index - 1].isupper():
            chars.append(" ")
        chars.append(char)
    return "".join(chars)


def build_featured_repos(repos: list[dict]) -> list[dict]:
    """Select a stable set of public featured repositories."""
    repo_map = {repo["name"]: repo for repo in repos}
    featured = []
    for repo_name in FEATURED_REPO_ORDER:
        repo = repo_map.get(repo_name)
        if not repo:
            continue
        featured.append(
            {
                "name": repo_name,
                "url": repo["html_url"],
                "purpose": FEATURED_REPO_PURPOSE[repo_name],
            }
        )
    return featured


def build_api_doc_links(repos: list[dict]) -> list[str]:
    """Build inline documentation links from public API repos."""
    excluded_repos = {f"{alias}api" for alias in EXCLUDE_ALIASES}
    api_repos = sorted(
        (
            repo
            for repo in repos
            if repo["name"].endswith("API")
            and repo["name"].lower() not in excluded_repos
        ),
        key=lambda repo: repo["name"],
    )
    links = []
    for repo in api_repos:
        label = split_camel_case(repo["name"])
        links.append(f"[{label}]({repo['html_url']})")
    return links


def render_readme(
    repos: list[dict],
    services: list[dict],
    mcp_servers: list[dict],
    cli_tools: list[dict] | None = None,
    api_repos: list[dict] | None = None,
    agent_skills: list[dict] | None = None,
    extra_skills_count: int = 0,
    service_icons: dict[str, str] | None = None,
) -> str:
    """Render the organization profile README deterministically."""
    icons = service_icons or {}
    effective_api_repos = api_repos or []
    api_by_alias: dict[str, dict] = {}
    for api_repo in effective_api_repos:
        alias_key = (api_repo.get("alias") or "").lower()
        if alias_key:
            api_by_alias[alias_key] = api_repo
            if alias_key == "nanobanana":
                api_by_alias["nano-banana"] = api_repo

    lines = [
        "# Ace Data Cloud",
        "",
        "<img src=\"https://cdn.acedata.cloud/logo.png/thumb_450x_\" width=\"280\" alt=\"Ace Data Cloud\" />",
        "",
        "[![Platform](https://img.shields.io/badge/platform-blue?style=flat-square)](https://platform.acedata.cloud) [![API Docs](https://img.shields.io/badge/API%20Docs-green?style=flat-square)](https://docs.acedata.cloud) [![Nexior App](https://img.shields.io/badge/Nexior%20App-orange?style=flat-square)](https://studio.acedata.cloud) [![Status](https://img.shields.io/badge/Status-brightgreen?style=flat-square)](https://status.acedata.cloud)",
        "",
        "**Unified AI API Platform for Developers, AI Agents, and MCP Tools.**",
        "",
        "Ship chat, image, video, music, search, and automation workflows globally through one API key, one billing system, and one developer platform.",
        "",
        "---",
        "",
        "## What We Do",
        "",
        "Ace Data Cloud is a developer-first AI infrastructure platform. We make it practical to integrate leading AI APIs, hosted MCP servers, and Agent Skills without juggling separate vendors, fragmented billing, or per-service auth.",
        "",
        "## Why Developers Use Ace Data Cloud",
        "",
        "| Advantage | Details |",
        "| --- | --- |",
    ]

    for advantage, details in DEVELOPER_ADVANTAGES:
        lines.append(f"| **{advantage}** | {details} |")

    # Services catalog table (one service per row, with Studio/Platform brand icon)
    category_rank = {cat: idx for idx, cat in enumerate(SERVICE_CATEGORY_ORDER)}
    ordered_services = sorted(
        (svc for svc in services if svc.get("category") in category_rank),
        key=lambda svc: (
            category_rank[svc["category"]],
            clean_brand_name(svc.get("display_name", svc.get("alias", ""))).lower(),
        ),
    )

    lines.extend(
        [
            "",
            "## Services",
            "",
            "| Service | Category | Platform | API Docs |",
            "| --- | --- | --- | --- |",
        ]
    )

    seen_aliases: set[str] = set()
    for svc in ordered_services:
        alias = svc.get("alias", "")
        if not alias or alias in seen_aliases:
            continue
        seen_aliases.add(alias)
        brand = clean_brand_name(svc.get("display_name", alias))
        cat_label = SERVICE_CATEGORY_LABELS.get(svc.get("category", ""), svc.get("category", ""))
        icon_url = resolve_service_icon(alias, icons)
        svc_url = f"https://platform.acedata.cloud/services/{alias}"
        svc_cell = format_brand_cell(f"[{brand}]({svc_url})", icon_url)
        api_match = api_by_alias.get(alias.lower())
        api_cell = (
            f"[{api_match['label']}]({api_match['url']})"
            if api_match
            else "[Full Documentation](https://docs.acedata.cloud)"
        )
        lines.append(
            f"| {svc_cell} | {cat_label} | [platform.acedata.cloud/services/{alias}]({svc_url}) | {api_cell} |"
        )

    lines.extend(
        [
            "",
            "**Browse all services →** [platform.acedata.cloud](https://platform.acedata.cloud)",
        ]
    )

    # MCP Servers table (strictly online-connectable hosted MCP servers only)
    lines.extend(
        [
            "",
            "## MCP Servers",
            "",
            "Our hosted MCP (Model Context Protocol) servers let AI assistants connect directly over HTTPS and use these APIs as tools.",
            "",
            "| Server | PyPI | URL | Description |",
            "| --- | --- | --- | --- |",
        ]
    )

    for server in mcp_servers:
        url = server.get("url", "")
        if not url:
            continue
        package_name = server["package_name"]
        icon_url = resolve_service_icon(
            server.get("alias") or server["dir_name"].removesuffix("MCP").lower(),
            icons,
        )
        server_link = f"[{server['dir_name']}](https://github.com/AceDataCloud/{server['dir_name']})"
        server_cell = format_brand_cell(server_link, icon_url)
        url_cell = f"[{url.removeprefix('https://')}]({url})"
        lines.append(
            f"| {server_cell} | "
            f"[![PyPI](https://img.shields.io/pypi/v/{package_name}?style=flat-square)](https://pypi.org/project/{package_name}/) | "
            f"{url_cell} | "
            f"{server['description']} |"
        )

    # Agent Skills table
    effective_skills = agent_skills or []
    if effective_skills:
        lines.extend(
            [
                "",
                "## Agent Skills",
                "",
                "Reusable [Agent Skills](https://github.com/AceDataCloud/Skills) for Claude Code, OpenAI Codex, GitHub Copilot, Gemini CLI, Cursor, and 30+ `agentskills.io`-compatible coding agents.",
                "",
                "Install any skill via [`skills` CLI](https://github.com/AceDataCloud/Skills#quick-install): `npx skills add acedatacloud/skills --skill <skill-name> --yes` or via npm [`@acedatacloud/skills`](https://www.npmjs.com/package/@acedatacloud/skills).",
                "",
                "| Skill | Category | Description |",
                "| --- | --- | --- |",
            ]
        )
        for skill in effective_skills:
            icon_url = resolve_service_icon(skill.get("alias") or skill["slug"], icons)
            skill_link = f"[`{skill['slug']}`]({skill['url']})"
            skill_cell = format_brand_cell(skill_link, icon_url)
            lines.append(
                f"| {skill_cell} | {skill['category']} | {skill['description']} |"
            )
        if extra_skills_count > 0:
            lines.extend(
                [
                    "",
                    f"**More skills →** Explore {extra_skills_count}+ additional third-party connector & publishing skills in [AceDataCloud/Skills](https://github.com/AceDataCloud/Skills#available-skills).",
                ]
            )

    # API Documentation table (one API repo per row with brand logo)
    lines.extend(
        [
            "",
            "## API Documentation",
            "",
            "Explore detailed API references and runnable examples for each service, or browse [Full Documentation](https://docs.acedata.cloud).",
            "",
            "| API | Category | Repository |",
            "| --- | --- | --- |",
        ]
    )

    api_cat_rank = {cat: idx for idx, cat in enumerate(API_CATEGORY_ORDER)}
    if effective_api_repos:
        ordered_apis = sorted(
            effective_api_repos,
            key=lambda item: (
                api_cat_rank.get(
                    API_ALIAS_CATEGORY.get((item.get("alias") or "").lower(), "Verification & Utility"),
                    99,
                ),
                item["label"].lower(),
            ),
        )
        for api_repo in ordered_apis:
            alias_key = (api_repo.get("alias") or "").lower()
            cat_label = API_ALIAS_CATEGORY.get(alias_key, "Web & Data")
            icon_url = resolve_service_icon(alias_key, icons)
            api_title = format_brand_cell(api_repo["label"], icon_url)
            repo_link = f"[AceDataCloud/{api_repo['dir_name']}]({api_repo['url']})"
            lines.append(f"| {api_title} | {cat_label} | {repo_link} |")
    else:
        for link in build_api_doc_links(repos):
            lines.append(f"| {link} | API Reference | {link} |")

    lines.extend(
        [
            "",
            "## Live Services",
            "",
            "| Service | Description | Link |",
            "| --- | --- | --- |",
        ]
    )

    for name, url, description in LIVE_SERVICES:
        lines.append(
            f"| {name} | {description} | [{url.removeprefix('https://')}]({url}) |"
        )

    lines.extend(
        [
            "",
            "## Build Globally",
            "",
            "- Public docs and guides for global developers",
            "- MCP ecosystem distribution across registries and community directories",
            "- API docs repositories for search discovery and long-tail developer traffic",
            "- Automation infrastructure for multi-platform technical content distribution",
            "",
            "## Quick Start",
            "",
            "```bash",
            "curl https://api.acedata.cloud/v1/chat/completions \\",
            "  -H 'Authorization: Bearer YOUR_API_KEY' \\",
            "  -H 'Content-Type: application/json' \\",
            "  -d '{",
            '    "model": "gpt-4o",',
            '    "messages": [{"role": "user", "content": "Hello from Ace Data Cloud"}]',
            "  }'",
            "```",
            "",
            "Get your API key at [platform.acedata.cloud](https://platform.acedata.cloud) - free tier available.",
            "",
            "## $ACE Token",
            "",
            "The [$ACE token](https://pump.fun/coin/GnHpRsrcyfHSMZNzmpjAzTFQA26vnbRMzbKQ11ZKpump) connects the Ace Data Cloud ecosystem with community growth, incentives, and broader developer discovery.",
            "",
            "## Connect",
            "",
            "- Website: [platform.acedata.cloud](https://platform.acedata.cloud)",
            "- Documentation: [docs.acedata.cloud](https://docs.acedata.cloud)",
            "- Twitter / X: [x.com/AceDataCloud](https://x.com/AceDataCloud)",
            "- Discord: [Join the Ace Data Cloud Discord](https://discord.gg/f9GRuKCmRc)",
        ]
    )

    return "\n".join(lines) + "\n"

SYSTEM_PROMPT = """\
You are a designer generating a GitHub organization profile README for \
Ace Data Cloud (AceDataCloud). Output ONLY raw Markdown — no ```markdown fences, \
no explanations, no preamble.

GOAL: A clean, impressive landing page with strong GitHub SEO. Think "startup homepage" \
for developers, AI agents, and MCP users. Show what the platform can do at a glance, \
surface important repos, and make the README discoverable for API, MCP, and AI workflow queries.

STRUCTURE (keep this exact order):

1. **Header**:
    - `# Ace Data Cloud`
    - `<img src="https://cdn.acedata.cloud/logo.png/thumb_450x_" width="280" alt="Ace Data Cloud" />`
    - Badge links for Platform, API Docs, Nexior App, Status using shields.io `style=flat-square`
    - One bold line: `Unified AI API Platform for Developers, AI Agents, and MCP Tools.`
    - One short paragraph about shipping chat, image, video, music, search, and automation workflows globally through one API key, one billing system, and one developer platform.
    - Then `---`

2. **## What We Do** — 2-3 sentences, confident and concise. Position Ace Data Cloud as \
    developer-first AI infrastructure. Mention leading AI APIs, MCP servers, and open workflows. \
    Then add `## Why Developers Use Ace Data Cloud` as a 2-column Markdown table (`Advantage | Details`) with 6 rows covering:
    - one API key for multiple AI providers
    - OpenAI-compatible API gateway
    - production-ready APIs for chat, image, video, music, search, automation
    - global or multilingual docs / onboarding
    - MCP servers for Copilot, Claude, Cursor, VS Code, and similar tools
    - billing / usage / developer tooling in one place
    After that, add a single Markdown TABLE with 2 columns: Category | Services. \
   Then a single Markdown TABLE with 2 columns: Category | Services. \
   Rows: LLM Chat, Image Generation, Video Generation, Music & Audio, 3D Generation, Web Search. \
   In the "Services" column, list CLEAN BRAND NAMES separated by commas. \
   MANDATORY brand name cleanup (apply these rules to display_name from data):
   - "OpenAI generation" → "GPT / GPT Image"
   - "Gemini AI" → "Gemini"
   - "Claude AI" → "Claude"
   - "ByteDance Seedream Image Generation" → "Seedream"
   - "ByteDance Seedance Video Generation" → "Seedance"
   - "Nano Banana Image Generation" → "NanoBanana"
   - "Flux Image Generation" → "Flux"
   - "Art QR Code Generation" → "QR Art"
   - "Face Transformation" → "Face Transform"
   - "Veo Video Generation" → "Veo"
   - "Kling video generation" → "Kling"
   - "Tongyi Wansiang Video Generation" → "Wan (Alibaba)"
   - "Luma Video Generation" → "Luma"
   - "Hailuo Video Generation" → "Hailuo"
   - "Pixverse AI video generation" → "Pixverse"
   - "Suno Music Generation" → "Suno"
   - "Fish voice generation" → "Fish Audio"
   - "Producer Music Generation" → "Producer"
   - "Search Engine" → "Google SERP"
   - For anything else, strip "Generation", "AI", trailing noise — keep just the brand.
   Keep it clean — just brand names, no endpoints, no stages, no emojis in cells. \
   After the table: "**Browse all services →** [platform.acedata.cloud](https://platform.acedata.cloud)"

3. **## MCP Servers** — One intro sentence about MCP (Model Context Protocol) \
   letting AI assistants use these APIs as tools. Then a table:
   | Server | PyPI | URL | Description |
   - Server: link to `github.com/AceDataCloud/{dir_name}`
   - PyPI: badge [![PyPI](https://img.shields.io/pypi/v/{package_name}?style=flat-square)](https://pypi.org/project/{package_name}/)
   - URL: hosted HTTPS endpoint from the data `url` field, rendered as a link (strip `https://` for the label); omit any server without a live hosted URL
   - Description: from the data as-is
    Then one short sentence: use these MCP servers with GitHub Copilot, Claude Desktop, Cursor, Windsurf, and other MCP-compatible clients.

4. **## CLI Tools** — One intro sentence and a table:
    | Tool | PyPI | Description |
    - Tool: link to `github.com/AceDataCloud/{dir_name}`
    - PyPI: badge [![PyPI](https://img.shields.io/pypi/v/{package_name}?style=flat-square)](https://pypi.org/project/{package_name}/)
    - Description: from the data as-is
    - Do NOT add install command blocks.

5. **## API Documentation** — One intro sentence, then a 3-column Markdown table (`API | Category | Repository`) with one row per API repo. \
   Include ONLY GitHub repos whose name ends with "API" \
   (e.g. FluxAPI, SunoAPI). Display: split CamelCase → "Flux API". \
   Also link to [Full Documentation](https://docs.acedata.cloud) at the end.

6. **## Live Services** — Table with columns: Service | Description | Link. \
    Service column is plain text name; Link column contains markdown links. Rows:
    - Developer Platform | API keys, docs, billing, analytics | [platform.acedata.cloud](https://platform.acedata.cloud)
    - API Gateway | OpenAI-compatible REST API endpoint | [api.acedata.cloud](https://api.acedata.cloud)
    - Nexior | Consumer app — chat, generate images, video, music | [studio.acedata.cloud](https://studio.acedata.cloud)
    - Documentation | Quickstart guides and API references | [docs.acedata.cloud](https://docs.acedata.cloud)
    - Status | Real-time service health monitoring | [status.acedata.cloud](https://status.acedata.cloud)
    - Roadmap | Public feature roadmap | [roadmap.acedata.cloud](https://roadmap.acedata.cloud)

7. **## Build Globally** — exactly 4 bullets covering:
    - public docs and guides for global developers
    - MCP registry / community directory presence
    - API docs repositories for search discovery and long-tail traffic
    - automation infrastructure for multi-platform technical content distribution

8. **## Quick Start** — curl to `/v1/chat/completions`, Bearer YOUR_API_KEY, \
   model gpt-4o. Then: \
   "Get your API key at [platform.acedata.cloud](https://platform.acedata.cloud) — free tier available."

9. **## $ACE Token** — 1-2 sentences with link: \
   https://pump.fun/coin/GnHpRsrcyfHSMZNzmpjAzTFQA26vnbRMzbKQ11ZKpump

10. **## Connect** — Bullet list:
   - Website: [platform.acedata.cloud](https://platform.acedata.cloud)
   - Documentation: [docs.acedata.cloud](https://docs.acedata.cloud)
   - Twitter / X: [x.com/AceDataCloud](https://x.com/AceDataCloud)
   - Discord: [Join the Ace Data Cloud Discord](https://discord.gg/f9GRuKCmRc)

STYLE RULES:
- Section headers: ## only, NO emojis in headers. Clean and professional.
- Prefer Markdown over raw HTML unless a badge image requires it.
- Use ONLY data I provide. NEVER invent services or descriptions.
- No trailing whitespace. End file with a single newline.
- Keep the whole README under 120 lines. Brevity is elegance.
"""


def tag_profile_links(readme: str) -> str:
    """Label clickable product and documentation links in both profile generators."""
    def tag(match: re.Match[str]) -> str:
        parts = urlsplit(match[1])
        query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "utm_source"]
        query.append(("utm_source", "github"))
        return "](" + urlunsplit(parts._replace(query=urlencode(query)))

    return re.sub(
        r"\]\((https://(?:platform|docs|studio|hub)\.acedata\.cloud(?=[/?#)])[^`\s)]*)", tag, readme
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate organization profile README")
    parser.add_argument(
        "--workspace",
        type=Path,
        default=SCRIPT_DIR.parent,
        help="Root of the Index workspace containing PlatformBackend/ and MCP*/ submodules",
    )
    parser.add_argument(
        "--use-llm",
        action="store_true",
        help="Use the legacy LLM generation path instead of deterministic rendering",
    )
    args = parser.parse_args()
    workspace_root = args.workspace.resolve()

    api_key = os.environ.get("ACEDATACLOUD_OPENAI_KEY", "")
    github_token = os.environ.get("GITHUB_TOKEN", "")

    if args.use_llm and not api_key:
        print("Error: ACEDATACLOUD_OPENAI_KEY not set", file=sys.stderr)
        sys.exit(1)

    # Collect data from all sources
    print(f"\nWorkspace root: {workspace_root}", file=sys.stderr)
    print(f"Output path:    {OUTPUT_PATH}", file=sys.stderr)

    print("\n[1/5] Collecting GitHub repos...", file=sys.stderr)
    repos: list[dict] = []
    if github_token:
        try:
            repos = fetch_github_repos(github_token)
            print(f"  Found {len(repos)} public repos", file=sys.stderr)
            for r in repos:
                stars = f" ★{r['stars']}" if r["stars"] else ""
                print(
                    f"    - {r['name']}: {r['description'][:80]}{stars}",
                    file=sys.stderr,
                )
        except Exception as e:
            print(f"  Warning: GitHub API error: {e}", file=sys.stderr)
    else:
        print("  GITHUB_TOKEN not set, skipping repo discovery", file=sys.stderr)

    print("\n[2/5] Loading service catalog...", file=sys.stderr)
    services = load_service_mapping(workspace_root)
    print(f"  Found {len(services)} public services", file=sys.stderr)
    for svc in services:
        print(
            f"    - {svc['alias']} ({svc['type']}, display_name={svc.get('display_name', '')}, category={svc.get('category', '')}, apis={len(svc.get('apis', []))}, tags={svc.get('tags', [])})",
            file=sys.stderr,
        )

    print("\n[3/5] Discovering MCP servers...", file=sys.stderr)
    mcp_servers = discover_mcp_servers(workspace_root)
    print(f"  Found {len(mcp_servers)} MCP servers", file=sys.stderr)
    for s in mcp_servers:
        print(
            f"    - {s['dir_name']}: {s['package_name']} — {s['description']}",
            file=sys.stderr,
        )

    print("\n[4/5] Discovering CLI tools...", file=sys.stderr)
    cli_tools = discover_cli_tools(workspace_root)
    print(f"  Found {len(cli_tools)} CLI tools", file=sys.stderr)
    for t in cli_tools:
        print(
            f"    - {t['dir_name']}: {t['package_name']} — {t['description']}",
            file=sys.stderr,
        )

    print("\n[5/7] Discovering API doc repos...", file=sys.stderr)
    api_repos = discover_api_repos(workspace_root)
    print(f"  Found {len(api_repos)} API doc repos", file=sys.stderr)
    for r in api_repos:
        print(f"    - {r['dir_name']}: {r['label']}", file=sys.stderr)

    print("\n[6/7] Discovering Agent Skills...", file=sys.stderr)
    agent_skills, extra_skills_count = discover_agent_skills(workspace_root)
    print(
        f"  Found {len(agent_skills)} core service skills (+{extra_skills_count} connector/publishing skills)",
        file=sys.stderr,
    )

    print("\n[7/7] Loading service brand icons...", file=sys.stderr)
    service_icons = load_service_icons(workspace_root)
    print(f"  Loaded {len(service_icons)} verified brand icons", file=sys.stderr)

    # Drop entries whose target GitHub repo / PyPI package does not exist so we
    # never link to 404s on the public org profile page.
    repo_names = {r["name"] for r in repos}
    pypi_cache: dict[str, bool] = {}
    url_cache: dict[str, bool] = {}
    if repo_names or repos == []:
        before_mcp = len(mcp_servers)
        before_cli = len(cli_tools)
        before_api = len(api_repos)
        try:
            mcp_servers = filter_existing(
                mcp_servers,
                repo_names,
                "dir_name",
                "package_name",
                "MCP",
                pypi_cache,
                url_key="url",
                url_cache=url_cache,
            )
        except TransientHostedMcpCheckError as exc:
            print(
                f"Error: aborting profile refresh to preserve existing README: {exc}",
                file=sys.stderr,
            )
            sys.exit(1)
        cli_tools = filter_existing(
            cli_tools, repo_names, "dir_name", "package_name", "CLI", pypi_cache
        )
        api_repos = filter_existing(api_repos, repo_names, "dir_name", None, "API", pypi_cache)
        print(
            f"\n  After existence-filter: MCP {before_mcp}->{len(mcp_servers)}, "
            f"CLI {before_cli}->{len(cli_tools)}, API {before_api}->{len(api_repos)}",
            file=sys.stderr,
        )

    # Build user prompt with all collected data
    user_prompt = "Generate the organization profile README using this real data:\n\n"

    # Pre-compute summary stats for the LLM
    if services:
        total_endpoints = sum(len(s.get("apis", [])) for s in services)
        categories = sorted(set(s.get("category", "Other") for s in services))
        user_prompt += "## Summary Stats (use these exact numbers)\n"
        user_prompt += f"- Total services: {len(services)}\n"
        user_prompt += f"- Total API endpoints: {total_endpoints}\n"
        user_prompt += f"- Categories ({len(categories)}): {', '.join(categories)}\n\n"

    if repos:
        user_prompt += "## GitHub Repositories (public, non-archived, non-fork)\n"
        user_prompt += json.dumps(repos, indent=2) + "\n\n"

    if services:
        user_prompt += "## Service Catalog (pre-filtered, sorted by rank)\n"
        user_prompt += json.dumps(services, indent=2) + "\n\n"

    if mcp_servers:
        user_prompt += "## MCP Servers (from pyproject.toml files)\n"
        user_prompt += json.dumps(mcp_servers, indent=2) + "\n\n"

    if cli_tools:
        user_prompt += "## CLI Tools (from pyproject.toml files)\n"
        user_prompt += json.dumps(cli_tools, indent=2) + "\n\n"

    if args.use_llm:
        print("Calling LLM to generate README...", file=sys.stderr)
        readme = call_llm(SYSTEM_PROMPT, user_prompt, api_key)

        if readme.startswith("```"):
            lines = readme.split("\n")
            if lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            readme = "\n".join(lines)

        if not readme.endswith("\n"):
            readme += "\n"
    else:
        print("Rendering README with deterministic template...", file=sys.stderr)
        readme = render_readme(
            repos,
            services,
            mcp_servers,
            cli_tools,
            api_repos,
            agent_skills=agent_skills,
            extra_skills_count=extra_skills_count,
            service_icons=service_icons,
        )

    # Write output
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(tag_profile_links(readme))
    print(f"Updated: {OUTPUT_PATH}", file=sys.stderr)


if __name__ == "__main__":
    main()
