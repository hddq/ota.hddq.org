from __future__ import annotations

import io
import json
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import requests

from ota.builder import (
    ModuleConfig,
    RemoteRangeFile,
    load_config,
    open_remote_zip,
    parse_module_prop,
    read_module_prop_from_zip,
    resolve_module,
    select_zip_asset,
    write_dist,
)


def _make_module_zip(module_prop: str, extra_bytes: int = 0) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        if extra_bytes > 0:
            zf.writestr("payload.bin", b"A" * extra_bytes, compress_type=zipfile.ZIP_STORED)
        zf.writestr("module.prop", module_prop)
    return buf.getvalue()


class _RangeServer:
    def __init__(self, payload: bytes, support_range: bool = True) -> None:
        self.payload = payload
        self.support_range = support_range
        self.bytes_served = 0
        self.requests_count = 0
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                parent.requests_count += 1
                rng = self.headers.get("Range")
                if parent.support_range and rng and rng.startswith("bytes="):
                    start_s, end_s = rng[len("bytes=") :].split("-", 1)
                    start = int(start_s)
                    end = int(end_s) if end_s else len(parent.payload) - 1
                    chunk = parent.payload[start : end + 1]
                    parent.bytes_served += len(chunk)
                    self.send_response(206)
                    self.send_header(
                        "Content-Range",
                        f"bytes {start}-{end}/{len(parent.payload)}",
                    )
                    self.send_header("Content-Length", str(len(chunk)))
                    self.end_headers()
                    self.wfile.write(chunk)
                else:
                    parent.bytes_served += len(parent.payload)
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(parent.payload)))
                    self.end_headers()
                    self.wfile.write(parent.payload)

            def log_message(self, format: str, *args: object) -> None:
                return

        self._httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._httpd.server_port}/module.zip"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self) -> _RangeServer:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def test_parse_module_prop() -> None:
    text = """
    # comment
    id=softkeystore
    version=0.2.0
    versionCode=2
    description=a=b=c
    """
    props = parse_module_prop(text)
    assert props == {
        "id": "softkeystore",
        "version": "0.2.0",
        "versionCode": "2",
        "description": "a=b=c",
    }


def test_read_module_prop_uses_range_requests_without_full_download() -> None:
    prop = "id=big\nversion=1.2.3\nversionCode=42\n"
    payload = _make_module_zip(prop, extra_bytes=512 * 1024)

    with _RangeServer(payload, support_range=True) as srv, requests.Session() as sess:
        stream = open_remote_zip(sess, srv.url)
        assert isinstance(stream, RemoteRangeFile)
        stream.close()

        srv.bytes_served = 0
        props = read_module_prop_from_zip(sess, srv.url)

    assert props["version"] == "1.2.3"
    assert props["versionCode"] == "42"
    assert srv.bytes_served < len(payload) // 2


def test_read_module_prop_fallback_without_range_support() -> None:
    prop = "id=small\nversion=0.1.0\nversionCode=1\n"
    payload = _make_module_zip(prop)

    with _RangeServer(payload, support_range=False) as srv, requests.Session() as sess:
        props = read_module_prop_from_zip(sess, srv.url)

    assert props["version"] == "0.1.0"
    assert props["versionCode"] == "1"


def test_load_config_and_validation(tmp_path: Path) -> None:
    cfg_file = tmp_path / "modules.yml"
    cfg_file.write_text(
        """
base_url: "https://ota.hddq.org/"
modules:
  - id: "softkeystore"
    repo: "hddq/softkeystore"
    zip_pattern: "softkeystore-*.zip"
    changelog: "CHANGELOG.md"
""",
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    assert cfg.base_url == "https://ota.hddq.org"
    assert len(cfg.modules) == 1
    assert cfg.modules[0].id == "softkeystore"
    assert cfg.modules[0].changelog == "CHANGELOG.md"


def test_select_zip_asset_errors_on_ambiguous_match() -> None:
    release = {
        "tag_name": "v1.0.0",
        "assets": [
            {"name": "a.zip", "browser_download_url": "https://example.com/a.zip"},
            {"name": "b.zip", "browser_download_url": "https://example.com/b.zip"},
        ],
    }
    with pytest.raises(ValueError, match="Expected 1 asset"):
        select_zip_asset(release, "*.zip", "hddq/example")


def test_resolve_and_write_dist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prop = "id=softkeystore\nversion=0.2.0\nversionCode=2\n"
    payload = _make_module_zip(prop)

    with _RangeServer(payload, support_range=True) as srv, requests.Session() as sess:
        monkeypatch.setattr(
            "ota.builder.fetch_latest_release",
            lambda *a, **kw: {
                "tag_name": "v0.2.0",
                "body": "## 0.2.0\n- New OTA\n",
                "assets": [
                    {"name": "SHA256SUMS.txt", "browser_download_url": "https://example.com/s"},
                    {"name": "softkeystore-0.2.0.zip", "browser_download_url": srv.url},
                ],
            },
        )
        mod = resolve_module(
            sess,
            "https://ota.hddq.org",
            ModuleConfig(
                id="softkeystore",
                repo="hddq/softkeystore",
                zip_pattern="softkeystore-*.zip",
            ),
        )

    out = tmp_path / "dist"
    write_dist([mod], out)

    update_json = json.loads((out / "softkeystore" / "update.json").read_text(encoding="utf-8"))
    assert update_json == {
        "version": "0.2.0",
        "versionCode": 2,
        "zipUrl": srv.url,
        "changelog": "https://ota.hddq.org/softkeystore/changelog.md",
    }
    assert (out / "softkeystore" / "changelog.md").read_text(encoding="utf-8") == (
        "## 0.2.0\n- New OTA\n"
    )
    assert "/*/update.json" in (out / "_headers").read_text(encoding="utf-8")
