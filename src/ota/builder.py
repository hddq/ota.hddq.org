from __future__ import annotations

import fnmatch
import io
import json
import os
import re
import shutil
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests
import yaml

GITHUB_API = "https://api.github.com"
CONTENT_RANGE_RE = re.compile(r"^bytes\s+\d+-\d+/(\d+)$")
REQUEST_TIMEOUT = 30
CHUNK_SIZE = 65536

HEADERS_FILE_CONTENT = """/*/update.json
  Content-Type: application/json; charset=utf-8
  Cache-Control: public, max-age=300

/*/changelog.md
  Content-Type: text/markdown; charset=utf-8
  Cache-Control: public, max-age=300
"""


@dataclass(frozen=True)
class ModuleConfig:
    id: str
    repo: str
    zip_pattern: str = "*.zip"
    changelog: str | None = None
    changelog_url: str | None = None
    include_prereleases: bool = False


@dataclass(frozen=True)
class OtaConfig:
    base_url: str
    modules: list[ModuleConfig]


@dataclass(frozen=True)
class ResolvedModule:
    id: str
    repo: str
    tag: str
    version: str
    version_code: int
    zip_url: str
    changelog_url: str
    changelog_text: str | None

    def to_update_json(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "versionCode": self.version_code,
            "zipUrl": self.zip_url,
            "changelog": self.changelog_url,
        }


def load_config(path: Path) -> OtaConfig:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid config in {path}: expected a mapping")

    base_url = str(raw.get("base_url", "")).strip().rstrip("/")
    if not base_url:
        raise ValueError(f"Missing 'base_url' in {path}")

    raw_modules = raw.get("modules")
    if not isinstance(raw_modules, list) or not raw_modules:
        raise ValueError(f"Missing or empty 'modules' list in {path}")

    modules: list[ModuleConfig] = []
    seen_ids: set[str] = set()
    for entry in raw_modules:
        if not isinstance(entry, dict):
            raise ValueError(f"Invalid module entry in {path}: {entry!r}")
        module_id = str(entry.get("id", "")).strip()
        repo = str(entry.get("repo", "")).strip()
        if not module_id or "/" in module_id:
            raise ValueError(f"Invalid module id: {module_id!r}")
        if module_id in seen_ids:
            raise ValueError(f"Duplicate module id: {module_id!r}")
        if not repo or repo.count("/") != 1:
            raise ValueError(f"Invalid GitHub repo '{repo}' for module '{module_id}'")
        seen_ids.add(module_id)

        changelog = entry.get("changelog")
        changelog_url = entry.get("changelog_url")
        if changelog is not None and changelog_url is not None:
            raise ValueError(
                f"Module '{module_id}' cannot specify both 'changelog' and 'changelog_url'"
            )

        modules.append(
            ModuleConfig(
                id=module_id,
                repo=repo,
                zip_pattern=str(entry.get("zip_pattern", "*.zip")),
                changelog=str(changelog) if changelog is not None else None,
                changelog_url=str(changelog_url) if changelog_url is not None else None,
                include_prereleases=bool(entry.get("include_prereleases", False)),
            )
        )

    return OtaConfig(base_url=base_url, modules=modules)


def parse_module_prop(text: str) -> dict[str, str]:
    props: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        props[key.strip()] = value.strip()
    return props


class RemoteRangeFile:
    """Seekable read-only file backed by cached HTTP Range requests."""

    def __init__(
        self,
        session: requests.Session,
        url: str,
        size: int,
        chunk_size: int = CHUNK_SIZE,
    ) -> None:
        self._session = session
        self._url = url
        self._size = size
        self._chunk_size = chunk_size
        self._pos = 0
        self._chunks: dict[int, bytes] = {}
        self.range_requests = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            new_pos = offset
        elif whence == io.SEEK_CUR:
            new_pos = self._pos + offset
        elif whence == io.SEEK_END:
            new_pos = self._size + offset
        else:
            raise ValueError(f"Invalid whence: {whence}")
        if new_pos < 0:
            raise ValueError(f"Negative seek position: {new_pos}")
        self._pos = min(new_pos, self._size)
        return self._pos

    def _get_chunk(self, chunk_index: int) -> bytes:
        cached = self._chunks.get(chunk_index)
        if cached is not None:
            return cached

        start = chunk_index * self._chunk_size
        end = min(start + self._chunk_size - 1, self._size - 1)
        resp = self._session.get(
            self._url,
            headers={"Range": f"bytes={start}-{end}"},
            timeout=REQUEST_TIMEOUT,
        )
        if resp.status_code != 206:
            raise RuntimeError(
                f"Expected 206 Partial Content for {self._url} ({start}-{end}), "
                f"got {resp.status_code}"
            )
        self.range_requests += 1
        data = resp.content
        self._chunks[chunk_index] = data
        return data

    def read(self, size: int | None = -1) -> bytes:
        if self._pos >= self._size:
            return b""
        remaining = self._size - self._pos
        to_read = remaining if size is None or size < 0 else min(size, remaining)
        if to_read == 0:
            return b""

        out = bytearray()
        while len(out) < to_read:
            chunk_index = self._pos // self._chunk_size
            chunk_offset = self._pos % self._chunk_size
            chunk = self._get_chunk(chunk_index)
            take = min(to_read - len(out), len(chunk) - chunk_offset)
            if take <= 0:
                break
            out.extend(chunk[chunk_offset : chunk_offset + take])
            self._pos += take
        return bytes(out)

    def close(self) -> None:
        self._chunks.clear()


def open_remote_zip(session: requests.Session, url: str) -> RemoteRangeFile | io.BytesIO:
    """Open a remote zip via Range requests, falling back to full download if unsupported."""
    resp = session.get(url, headers={"Range": "bytes=0-0"}, timeout=REQUEST_TIMEOUT)
    if resp.status_code == 206:
        match = CONTENT_RANGE_RE.match(resp.headers.get("Content-Range", ""))
        if match:
            total_size = int(match.group(1))
            return RemoteRangeFile(session, resp.url, total_size)
    if resp.status_code == 200:
        return io.BytesIO(resp.content)
    resp.raise_for_status()
    raise RuntimeError(f"Unexpected status {resp.status_code} for {url}")


def read_module_prop_from_zip(session: requests.Session, url: str) -> dict[str, str]:
    stream = open_remote_zip(session, url)
    try:
        with zipfile.ZipFile(stream) as zf:
            names = zf.namelist()
            target = next((n for n in names if n.lstrip("./") == "module.prop"), None)
            if target is None:
                raise ValueError(f"module.prop not found in {url}")
            text = zf.read(target).decode("utf-8", errors="replace")
            return parse_module_prop(text)
    finally:
        stream.close()


def _github_headers(
    token: str | None, accept: str = "application/vnd.github+json"
) -> dict[str, str]:
    headers = {
        "Accept": accept,
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "ota.hddq.org",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def fetch_latest_release(
    session: requests.Session,
    repo: str,
    *,
    include_prereleases: bool = False,
    token: str | None = None,
) -> dict[str, Any]:
    headers = _github_headers(token)
    if not include_prereleases:
        resp = session.get(
            f"{GITHUB_API}/repos/{repo}/releases/latest",
            headers=headers,
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        return resp.json()

    resp = session.get(
        f"{GITHUB_API}/repos/{repo}/releases",
        params={"per_page": 20},
        headers=headers,
        timeout=REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    for release in resp.json():
        if not release.get("draft"):
            return release
    raise ValueError(f"No published releases found for {repo}")


def fetch_repo_file(
    session: requests.Session,
    repo: str,
    tag: str,
    path: str,
    *,
    token: str | None = None,
) -> str:
    resp = session.get(
        f"{GITHUB_API}/repos/{repo}/contents/{path.lstrip('/')}",
        params={"ref": tag},
        headers=_github_headers(token, accept="application/vnd.github.raw+json"),
        timeout=REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    return resp.text


def select_zip_asset(release: dict[str, Any], zip_pattern: str, repo: str) -> dict[str, Any]:
    assets = release.get("assets") or []
    matches = [a for a in assets if fnmatch.fnmatch(a.get("name", ""), zip_pattern)]
    if len(matches) != 1:
        names = [a.get("name", "") for a in assets]
        raise ValueError(
            f"Expected 1 asset matching '{zip_pattern}' in {repo} ({release.get('tag_name')}), "
            f"found {len(matches)}: {names}"
        )
    return matches[0]


def resolve_module(
    session: requests.Session,
    base_url: str,
    module: ModuleConfig,
    *,
    token: str | None = None,
) -> ResolvedModule:
    release = fetch_latest_release(
        session,
        module.repo,
        include_prereleases=module.include_prereleases,
        token=token,
    )
    tag = str(release["tag_name"])
    asset = select_zip_asset(release, module.zip_pattern, module.repo)
    zip_url = str(asset["browser_download_url"])

    # Use a plain session without GitHub auth headers when reading public asset URLs.
    props = read_module_prop_from_zip(session, zip_url)
    version = props.get("version", "").strip()
    version_code_raw = props.get("versionCode", "").strip()
    if not version or not version_code_raw:
        raise ValueError(
            f"module.prop in {zip_url} is missing 'version' or 'versionCode': {props!r}"
        )
    try:
        version_code = int(version_code_raw)
    except ValueError as exc:
        raise ValueError(
            f"Invalid versionCode '{version_code_raw}' in {zip_url}"
        ) from exc

    if module.changelog_url is not None:
        changelog_url = module.changelog_url
        changelog_text: str | None = None
    elif module.changelog is not None:
        changelog_url = f"{base_url}/{module.id}/changelog.md"
        changelog_text = fetch_repo_file(
            session, module.repo, tag, module.changelog, token=token
        )
    else:
        changelog_url = f"{base_url}/{module.id}/changelog.md"
        changelog_text = str(release.get("body") or "")

    return ResolvedModule(
        id=module.id,
        repo=module.repo,
        tag=tag,
        version=version,
        version_code=version_code,
        zip_url=zip_url,
        changelog_url=changelog_url,
        changelog_text=changelog_text,
    )


def resolve_all(
    config: OtaConfig,
    *,
    module_filter: str | None = None,
    token: str | None = None,
    session: requests.Session | None = None,
) -> list[ResolvedModule]:
    selected = config.modules
    if module_filter:
        selected = [
            m for m in config.modules if module_filter in (m.id, m.repo)
        ]
        if not selected:
            raise ValueError(f"No module matches filter '{module_filter}'")

    own_session = session is None
    sess = session or requests.Session()
    try:
        return [
            resolve_module(sess, config.base_url, mod, token=token)
            for mod in selected
        ]
    finally:
        if own_session:
            sess.close()


def write_dist(modules: list[ResolvedModule], output_dir: Path) -> None:
    if output_dir.exists():
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    (output_dir / "_headers").write_text(HEADERS_FILE_CONTENT, encoding="utf-8")

    for mod in modules:
        mod_dir = output_dir / mod.id
        mod_dir.mkdir(parents=True, exist_ok=True)
        (mod_dir / "update.json").write_text(
            json.dumps(mod.to_update_json(), indent=2) + "\n",
            encoding="utf-8",
        )
        if mod.changelog_text is not None:
            body = mod.changelog_text.rstrip()
            (mod_dir / "changelog.md").write_text(
                (body + "\n") if body else "",
                encoding="utf-8",
            )


def get_github_token() -> str | None:
    return os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or None
