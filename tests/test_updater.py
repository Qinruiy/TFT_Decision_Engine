"""Unit tests for tft_assistant.updater and QtUpdateDialog."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
import zipfile

from tft_assistant.updater import (
    TRUSTED_HOSTS,
    TrustedRedirectHandler,
    UntrustedSourceError,
    UpdateCancelledError,
    UpdateError,
    UpdateIntegrityError,
    build_download_candidates,
    compute_file_sha256,
    compute_runtime_fingerprint,
    download_release_zip,
    fetch_latest_release_info,
    launch_updater_script,
    rank_download_candidates,
    select_download_plan,
    stage_and_build_updater_script,
    validate_patch_zip,
    validate_portable_zip,
)


def _make_portable_zip(zip_path: Path, *, prefix: str = "TDE/", exe_bytes: bytes = b"NEW_EXE_V120") -> str:
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{prefix}TDE.exe", exe_bytes)
        zf.writestr(f"{prefix}_internal/new_runtime.dll", b"NEW_DLL")
        zf.writestr(f"{prefix}data/current.json", json.dumps({"patch": "19.3"}))
        zf.writestr(f"{prefix}data/packs/s19/catalog.json", json.dumps({"season": 19}))
        zf.writestr(f"{prefix}README.md", "# TDE v1.2.0\n")
    return compute_file_sha256(zip_path)


class _FakeResponse:
    def __init__(self, data: bytes = b"", *, status: int = 200, content_type: str = "application/zip",
                 delay: float = 0.0, headers: dict | None = None):
        self._stream = io.BytesIO(data)
        self.status = status
        self.headers = {"Content-Type": content_type, "Content-Length": str(len(data))}
        if headers:
            self.headers.update(headers)
        self.delay = delay
        self.read_calls = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, n: int = -1) -> bytes:
        self.read_calls += 1
        if self.delay:
            time.sleep(self.delay)
        return self._stream.read(n)


def _url(req_or_url) -> str:
    return getattr(req_or_url, "full_url", str(req_or_url))


def _patch_open(target, side_effect):
    return patch("tft_assistant.updater._open_url", side_effect=side_effect)


class UpdaterTests(unittest.TestCase):
    def test_build_download_candidates_adds_china_mirrors_for_github(self):
        info = {
            "download_urls": [
                "https://github.com/Nekodake/TFT_Decision_Engine/releases/download/v1.2.0/TDE_Win64_Portable.zip",
                "https://cdn.jsdelivr.net/gh/Nekodake/TFT_Decision_Engine/TDE_Win64_Portable.zip",
            ]
        }
        cands = build_download_candidates(info)
        urls = [u for _, u in cands]
        self.assertEqual(urls[0], "https://cdn.jsdelivr.net/gh/Nekodake/TFT_Decision_Engine/TDE_Win64_Portable.zip")
        self.assertEqual(
            urls[1],
            "https://github.com/Nekodake/TFT_Decision_Engine/releases/download/v1.2.0/TDE_Win64_Portable.zip",
        )
        self.assertTrue(any("gh-proxy.com" in u for u in urls[2:]))
        self.assertTrue(all(u.startswith("https://") for u in urls))
        self.assertEqual(len(urls), len(set(urls)))
        self.assertTrue(all(u.startswith("https://") and u.split("/")[2] in TRUSTED_HOSTS for u in urls))
        # A mixed list containing any untrusted URL must abort instead of silently filtering.
        for bad in (
            "http://insecure.example.com/TDE_Win64_Portable.zip",
            "https://evil.example.com/TDE_Win64_Portable.zip",
        ):
            mixed = {"download_urls": [
                "https://github.com/Nekodake/TFT_Decision_Engine/releases/download/v1.2.0/TDE_Win64_Portable.zip",
                bad,
            ]}
            with self.subTest(bad=bad), self.assertRaises(UntrustedSourceError):
                build_download_candidates(mixed)

    def test_fetch_latest_release_falls_back_to_manifest_when_github_fails(self):
        manifest_payload = {
            "version": "1.3.0",
            "tag": "v1.3.0",
            "notes": "新增自动更新",
            "size": 12345678,
            "sha256": "a" * 64,
            "pan_url": "https://pan.example.com/s/tde",
            "download_urls": ["https://github.com/Nekodake/TFT_Decision_Engine/releases/download/v1.3.0/TDE_Win64_Portable.zip"],
        }

        def fake_get(url, timeout=4.0):
            if "api.github.com" in url:
                return None
            if "fastly.jsdelivr.net" in url:
                return manifest_payload
            return None

        with patch("tft_assistant.updater._http_get_json", side_effect=fake_get):
            info = fetch_latest_release_info(current_version="1.2.0")
        self.assertIsNotNone(info)
        self.assertEqual(info["tag"], "v1.3.0")
        self.assertEqual(info["pan_url"], "https://pan.example.com/s/tde")
        self.assertEqual(info["sha256"], "a" * 64)
        self.assertTrue(info["is_newer"])

    def test_manifest_fetch_does_not_swallow_untrusted_redirect(self):
        with patch("tft_assistant.updater._open_url", side_effect=UntrustedSourceError("拒绝不受信任的重定向")):
            with self.assertRaises(UntrustedSourceError):
                fetch_latest_release_info(current_version="1.2.0")

    def test_validate_portable_zip_rejects_zip_slip_and_bad_layout(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            good = root / "good.zip"
            _make_portable_zip(good)
            self.assertEqual(validate_portable_zip(good), "TDE")

            flat = root / "flat.zip"
            _make_portable_zip(flat, prefix="")
            self.assertEqual(validate_portable_zip(flat), "")

            slip = root / "slip.zip"
            with zipfile.ZipFile(slip, "w") as zf:
                zf.writestr("TDE/TDE.exe", b"x")
                zf.writestr("TDE/_internal/a.dll", b"x")
                zf.writestr("../evil.cmd", b"echo bad")
            with self.assertRaises(UpdateError):
                validate_portable_zip(slip)

            incomplete = root / "incomplete.zip"
            with zipfile.ZipFile(incomplete, "w") as zf:
                zf.writestr("README.md", "hi")
            with self.assertRaises(UpdateError):
                validate_portable_zip(incomplete)

    def test_download_fallback_and_sha256_rejection(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            good_zip = root / "server_good.zip"
            good_sha = _make_portable_zip(good_zip)
            good_bytes = good_zip.read_bytes()

            calls = []

            def fake_urlopen(req, timeout=None):
                url = _url(req)
                calls.append(url)
                if url.endswith("/good.zip"):
                    return _FakeResponse(good_bytes)
                raise OSError("404 missing")

            info = {
                "sha256": good_sha,
                "size": len(good_bytes),
                "download_urls": [
                    "https://cdn.jsdelivr.net/gh/test/missing.zip",
                    "https://cdn.jsdelivr.net/gh/test/good.zip",
                ],
            }
            with _patch_open("updater", fake_urlopen):
                dest = root / "downloaded.zip"
                res = download_release_zip(info, dest, min_bytes=64, race=False)
                self.assertEqual(res["sha256"], good_sha)
                self.assertTrue(dest.is_file())
                self.assertEqual(calls, [
                    "https://cdn.jsdelivr.net/gh/test/missing.zip",
                    "https://cdn.jsdelivr.net/gh/test/good.zip",
                ])

                # Verify cancellation raises UpdateCancelledError cleanly
                ev = threading.Event()
                ev.set()
                with self.assertRaises(UpdateCancelledError):
                    download_release_zip(info, root / "cancelled.zip", cancel_event=ev, min_bytes=64)

    def test_download_rejects_missing_or_malformed_digest_before_network(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            urlopen = Mock()
            with _patch_open("updater", urlopen):
                for sha in (None, "", "abc", "g" * 64, "a" * 63, "a" * 65):
                    info = {
                        "sha256": sha,
                        "size": 100,
                        "download_urls": ["https://cdn.jsdelivr.net/gh/test/good.zip"],
                    }
                    dest = root / f"missing-{sha}.zip"
                    with self.assertRaises(UpdateIntegrityError):
                        download_release_zip(info, dest, min_bytes=1)
                    self.assertFalse(dest.exists())
            urlopen.assert_not_called()

    def test_download_rejects_non_https_and_untrusted_candidates(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for bad in (
                "http://cdn.jsdelivr.net/gh/test/a.zip",
                "https://evil.example.test/a.zip",
                "https://cdn.jsdelivr.net:8443/gh/test/a.zip",
                "https://user@cdn.jsdelivr.net/gh/test/a.zip",
            ):
                with self.subTest(bad=bad), self.assertRaises(UntrustedSourceError):
                    build_download_candidates({"download_urls": [bad]})
            urlopen = Mock()
            info = {
                "sha256": "a" * 64,
                "size": 100,
                "download_urls": ["http://cdn.jsdelivr.net/gh/test/a.zip"],
            }
            with _patch_open("updater", urlopen):
                with self.assertRaises(UpdateIntegrityError):
                    download_release_zip(info, root / "out.zip", min_bytes=1)
            urlopen.assert_not_called()
            self.assertFalse((root / "out.zip").exists())

            # Mixed trusted + untrusted list aborts before any network/download work.
            mixed = {
                "sha256": "a" * 64,
                "size": 100,
                "download_urls": [
                    "https://cdn.jsdelivr.net/gh/test/ok.zip",
                    "http://cdn.jsdelivr.net/gh/test/bad.zip",
                ],
            }
            with _patch_open("updater", urlopen):
                with self.assertRaises(UntrustedSourceError):
                    download_release_zip(mixed, root / "mixed.zip", min_bytes=1)
            urlopen.assert_not_called()
            self.assertFalse((root / "mixed.zip").exists())

    def test_untrusted_redirect_hops_are_rejected(self):
        import urllib.request
        handler = TrustedRedirectHandler(TRUSTED_HOSTS)
        req = urllib.request.Request("https://github.com/Nekodake/TFT_Decision_Engine/releases/download/v1/TDE.zip")
        for bad_url in (
            "https://evil.example.com/TDE.zip",
            "http://cdn.jsdelivr.net/gh/test/TDE.zip",
            "https://cdn.jsdelivr.net:8443/gh/test/TDE.zip",
            "https://user@cdn.jsdelivr.net/gh/test/TDE.zip",
        ):
            with self.subTest(bad_url=bad_url), self.assertRaises(UntrustedSourceError):
                handler.redirect_request(req, None, 302, "Found", {}, bad_url)
        redirected = handler.redirect_request(
            req, None, 302, "Found", {},
            "https://objects.githubusercontent.com/github-production-release-asset/TDE.zip",
        )
        self.assertEqual(redirected.full_url, "https://objects.githubusercontent.com/github-production-release-asset/TDE.zip")
        from tft_assistant import updater
        with self.assertRaises(UntrustedSourceError):
            updater._open_url("https://evil.example.com/TDE.zip", timeout=1)
        with self.assertRaises(UntrustedSourceError):
            updater._open_url("http://github.com/TDE.zip", timeout=1)

    def test_default_race_probe_integrity_error_aborts_without_switch(self):
        from tft_assistant import updater as updater_module
        # Direct probe rejects untrusted URLs by raising, not returning False.
        with self.assertRaises(UntrustedSourceError):
            updater_module._probe_download_candidate("坏源", "https://evil.example.test/a.zip")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            calls = []

            def fake_open(req, timeout=None):
                url = _url(req)
                calls.append(url)
                raise UntrustedSourceError("拒绝不受信任的重定向目标：https://evil.example/x")

            info = {
                "sha256": "a" * 64,
                "size": 1024,
                "download_urls": [
                    "https://cdn.jsdelivr.net/gh/test/one.zip",
                    "https://cdn.jsdelivr.net/gh/test/two.zip",
                ],
            }
            with _patch_open("updater", fake_open):
                with self.assertRaises(UntrustedSourceError):
                    # Default race=True path races the probes first.
                    download_release_zip(info, root / "out.zip", min_bytes=1)
            self.assertTrue(calls)
            self.assertTrue(all(url.startswith("https://cdn.jsdelivr.net/") for url in calls))
            self.assertFalse((root / "out.zip").exists())
            self.assertFalse((root / "out.zip.part").exists())

    def test_too_small_complete_response_is_integrity_and_aborts_without_switch(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tiny = b"PK" + b"x" * 10
            calls = []

            def fake_open(req, timeout=None):
                calls.append(_url(req))
                return _FakeResponse(tiny)

            info = {
                "sha256": hashlib.sha256(tiny).hexdigest(),
                "size": len(tiny),
                "download_urls": [
                    "https://cdn.jsdelivr.net/gh/test/first.zip",
                    "https://cdn.jsdelivr.net/gh/test/second.zip",
                ],
            }
            with _patch_open("updater", fake_open):
                with self.assertRaises(UpdateIntegrityError):
                    download_release_zip(info, root / "out.zip", min_bytes=1024, race=False)
            self.assertEqual(calls, ["https://cdn.jsdelivr.net/gh/test/first.zip"])
            self.assertFalse((root / "out.zip").exists())
            self.assertFalse((root / "out.zip.part").exists())

    def test_zip_unsupported_or_encrypted_entries_are_integrity_errors(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pkg = root / "good.zip"
            _make_portable_zip(pkg)
            from unittest.mock import patch as _patch
            for error in (RuntimeError("File TDE/TDE.exe is encrypted, password required"),
                          NotImplementedError("compression type 99")):
                with self.subTest(error=type(error).__name__), \
                     _patch.object(zipfile.ZipFile, "testzip", side_effect=error):
                    with self.assertRaises(UpdateIntegrityError):
                        validate_portable_zip(pkg)
                    with self.assertRaises(UpdateIntegrityError):
                        validate_patch_zip(pkg)
            calls = []

            def fake_open(req, timeout=None):
                calls.append(_url(req))
                return _FakeResponse(pkg.read_bytes())

            info = {
                "sha256": compute_file_sha256(pkg),
                "size": pkg.stat().st_size,
                "download_urls": [
                    "https://cdn.jsdelivr.net/gh/test/first.zip",
                    "https://cdn.jsdelivr.net/gh/test/second.zip",
                ],
            }
            with _patch_open("updater", fake_open), \
                 _patch.object(zipfile.ZipFile, "testzip", side_effect=RuntimeError("encrypted")):
                with self.assertRaises(UpdateIntegrityError):
                    download_release_zip(info, root / "out.zip", min_bytes=1, race=False)
            self.assertEqual(calls, ["https://cdn.jsdelivr.net/gh/test/first.zip"])
            self.assertFalse((root / "out.zip").exists())

    def test_download_digest_mismatch_aborts_and_stage_checks_expected_digest(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pkg = root / "good.zip"
            good_sha = _make_portable_zip(pkg)
            pkg_bytes = pkg.read_bytes()
            calls = []

            def fake_open(req, timeout=None):
                calls.append(_url(req))
                return _FakeResponse(pkg_bytes)

            info = {
                "sha256": "0" * 64,
                "size": len(pkg_bytes),
                "download_urls": [
                    "https://cdn.jsdelivr.net/gh/test/first.zip",
                    "https://cdn.jsdelivr.net/gh/test/second.zip",
                ],
            }
            with _patch_open("updater", fake_open):
                dest = root / "out.zip"
                with self.assertRaises(UpdateIntegrityError):
                    download_release_zip(info, dest, min_bytes=64, race=False)
                # Digest mismatch must abort globally instead of trying the next mirror.
                self.assertEqual(calls, ["https://cdn.jsdelivr.net/gh/test/first.zip"])
                self.assertFalse(dest.exists())
                self.assertFalse(dest.with_name(dest.name + ".part").exists())

            install = root / "install"
            install.mkdir()
            staging = root / "staging"
            # Missing digest is never allowed to skip validation.
            with self.assertRaises(UpdateIntegrityError):
                stage_and_build_updater_script(pkg, install, staging_root=staging)
            with self.assertRaises(UpdateIntegrityError):
                stage_and_build_updater_script(pkg, install, staging_root=staging, expected_sha256=None)
            with self.assertRaises(UpdateIntegrityError):
                stage_and_build_updater_script(pkg, install, staging_root=staging, expected_sha256="0" * 64)
            with self.assertRaises(UpdateIntegrityError):
                stage_and_build_updater_script(pkg, install, staging_root=staging, expected_sha256="bad")
            self.assertFalse(staging.exists() and any(staging.iterdir()))
            staged = stage_and_build_updater_script(pkg, install, staging_root=staging, expected_sha256=good_sha)
            self.assertTrue(staged["script_path"].is_file())

    def test_select_download_plan_does_not_downgrade_invalid_patch(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            install = root / "install"
            (install / "_internal").mkdir(parents=True)
            (install / "_internal" / "python312.dll").write_bytes(b"PY312_STUB")
            rhash = compute_runtime_fingerprint(install)
            self.assertTrue(rhash)
            base = {
                "tag": "v1.2.8", "version": "1.2.8", "size": 100, "sha256": "f" * 64,
                "download_urls": ["https://github.com/Nekodake/TFT_Decision_Engine/releases/download/v1.2.8/TDE_Win64_Portable.zip"],
            }
            for patch_meta in (
                {"runtime_hash": rhash, "sha256": "bad", "download_urls": ["https://github.com/a/TDE_Patch.zip"]},
                {"runtime_hash": rhash, "sha256": "a" * 64, "download_urls": []},
            ):
                with self.subTest(patch=patch_meta), self.assertRaises(UpdateIntegrityError):
                    select_download_plan({**base, "patch": patch_meta}, install)

    def test_untrusted_redirect_aborts_download_without_switching_source(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            calls = []

            def fake_open(req, timeout=None):
                calls.append(_url(req))
                raise UntrustedSourceError("拒绝不受信任的重定向目标：https://evil.example/x")

            info = {
                "sha256": "a" * 64,
                "size": 100,
                "download_urls": [
                    "https://cdn.jsdelivr.net/gh/test/one.zip",
                    "https://cdn.jsdelivr.net/gh/test/two.zip",
                ],
            }
            with _patch_open("updater", fake_open):
                with self.assertRaises(UntrustedSourceError):
                    download_release_zip(info, root / "out.zip", min_bytes=1, race=False)
            self.assertEqual(calls, ["https://cdn.jsdelivr.net/gh/test/one.zip"])
            self.assertFalse((root / "out.zip").exists())

    def test_download_aborts_on_invalid_patch_zip_without_switching_source(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bad_patch = root / "bad_patch.zip"
            with zipfile.ZipFile(bad_patch, "w") as zf:
                zf.writestr("README.md", "missing TDE.exe")
            bad_bytes = bad_patch.read_bytes()
            bad_sha = compute_file_sha256(bad_patch)
            calls = []

            def fake_open(req, timeout=None):
                calls.append(_url(req))
                return _FakeResponse(bad_bytes)

            info = {
                "sha256": bad_sha,
                "size": len(bad_bytes),
                "download_urls": [
                    "https://cdn.jsdelivr.net/gh/test/patch1.zip",
                    "https://cdn.jsdelivr.net/gh/test/patch2.zip",
                ],
            }
            with _patch_open("updater", fake_open):
                with self.assertRaises(UpdateIntegrityError):
                    download_release_zip(info, root / "out.zip", min_bytes=10, patch_mode=True, race=False)
            self.assertEqual(calls, ["https://cdn.jsdelivr.net/gh/test/patch1.zip"])

    def test_download_range_resume_recovers_truncated_stream(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            good_zip = root / "full.zip"
            good_sha = _make_portable_zip(good_zip, exe_bytes=b"RESUME_OK_" * 4000)
            good_bytes = good_zip.read_bytes()
            split_at = len(good_bytes) // 2
            req_count = {"n": 0}

            class RangeHandler(BaseHTTPRequestHandler):
                def log_message(self, fmt, *args):
                    pass

                def do_GET(self):
                    req_count["n"] += 1
                    rng = self.headers.get("Range")
                    if rng and rng.startswith("bytes="):
                        start = int(rng.split("=")[1].split("-")[0])
                        chunk = good_bytes[start:]
                        self.send_response(206)
                        self.send_header("Content-Range", f"bytes {start}-{len(good_bytes)-1}/{len(good_bytes)}")
                        self.send_header("Content-Length", str(len(chunk)))
                        self.end_headers()
                        self.wfile.write(chunk)
                        return
                    # First un-ranged request intentionally truncates mid-stream!
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(good_bytes)))
                    self.end_headers()
                    self.wfile.write(good_bytes[:split_at])

            srv = HTTPServer(("127.0.0.1", 0), RangeHandler)
            port = srv.server_port
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                info = {
                    "sha256": good_sha,
                    "size": len(good_bytes),
                    "download_urls": ["https://cdn.jsdelivr.net/gh/test/full.zip"],
                }
                dest = root / "resumed.zip"
                import urllib.request as _urllib_request

                def open_local(req, timeout=None):
                    self.assertEqual(_url(req), "https://cdn.jsdelivr.net/gh/test/full.zip")
                    local = _urllib_request.Request(
                        f"http://127.0.0.1:{port}/full.zip",
                        headers=dict(req.header_items()),
                    )
                    return _urllib_request.urlopen(local, timeout=timeout)

                with patch("tft_assistant.updater._open_url", side_effect=open_local):
                    res = download_release_zip(info, dest, min_bytes=64, race=False)
                self.assertEqual(res["sha256"], good_sha)
                self.assertGreaterEqual(req_count["n"], 2)
                self.assertEqual(dest.read_bytes(), good_bytes)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_download_range_resume_rejects_mismatched_content_range(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            good_zip = root / "full.zip"
            good_sha = _make_portable_zip(good_zip, exe_bytes=b"RANGE_OK_" * 3000)
            good_bytes = good_zip.read_bytes()
            split_at = len(good_bytes) // 2
            for bad_header in (
                None,
                "",
                "bytes nope",
                f"items {split_at}-{len(good_bytes)-1}/{len(good_bytes)}",
                f"bytes {split_at + 7}-{len(good_bytes)-1}/{len(good_bytes)}",
                f"bytes 0-{split_at}/{split_at}",
            ):
                with self.subTest(content_range=bad_header):
                    calls = []
                    responses = []

                    def fake_open(req, timeout=None):
                        headers_lc = {k.lower(): v for k, v in req.header_items()}
                        calls.append(headers_lc)
                        if "range" in headers_lc:
                            resp_headers = {} if bad_header is None else {
                                "Content-Range": bad_header,
                            }
                            resp = _FakeResponse(
                                good_bytes[split_at + 5:], status=206, headers=resp_headers,
                            )
                            responses.append(resp)
                            return resp
                        return _FakeResponse(
                            good_bytes[:split_at], status=200,
                            headers={"Content-Length": str(len(good_bytes))},
                        )

                    dest = root / "out.zip"
                    info = {
                        "sha256": good_sha,
                        "size": len(good_bytes),
                        "download_urls": [
                            "https://cdn.jsdelivr.net/gh/test/first.zip",
                            "https://cdn.jsdelivr.net/gh/test/second.zip",
                        ],
                    }
                    with _patch_open("updater", fake_open):
                        with self.assertRaises(UpdateIntegrityError):
                            download_release_zip(info, dest, min_bytes=64, race=False)
                    # Resume was attempted against the first trusted source only; the
                    # mismatched 206 was rejected before reading/appending any bytes and
                    # the integrity failure aborted without switching mirrors.
                    self.assertEqual(len(calls), 2)
                    self.assertNotIn("range", calls[0])
                    self.assertEqual(calls[1].get("range"), f"bytes={split_at}-")
                    self.assertTrue(responses and all(resp.read_calls == 0 for resp in responses))
                    self.assertFalse(dest.exists())
                    self.assertFalse(dest.with_name(dest.name + ".part").exists())

    def test_updater_script_rejects_illegal_paths_and_passes_paths_only_via_env(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pkg = root / "pkg.zip"
            pkg_sha = _make_portable_zip(pkg)
            install = root / "install"
            install.mkdir()
            for bad in ("bad\nname", "bad\rname", "bad\tname", 'bad"name', "bad\x01name"):
                with self.subTest(bad=bad):
                    with self.assertRaises(UpdateIntegrityError):
                        stage_and_build_updater_script(
                            pkg, root / bad, staging_root=root / "stg",
                            expected_sha256=pkg_sha, launch_exe=False,
                        )
                    with self.assertRaises(UpdateIntegrityError):
                        stage_and_build_updater_script(
                            pkg, install, staging_root=root / bad,
                            expected_sha256=pkg_sha, launch_exe=False,
                        )
                    with self.assertRaises(UpdateIntegrityError):
                        stage_and_build_updater_script(
                            root / bad, install, staging_root=root / "stg",
                            expected_sha256=pkg_sha, launch_exe=False,
                        )
            staged = stage_and_build_updater_script(
                pkg, install, staging_root=root / "stg",
                expected_sha256=pkg_sha, launch_exe=False, pid=999999,
            )
            script = staged["script_path"]
            self.assertEqual(script.name, "apply_update.cmd")
            raw = script.read_bytes()
            self.assertNotIn(b"\r\r\n", raw)
            text = raw.decode("utf-8")
            self.assertIn("setlocal DisableDelayedExpansion", text)
            self.assertIn('set "SRC=', text)
            self.assertIn('set "DST=', text)
            self.assertNotIn("SELF_DEL", text)
            self.assertNotIn("cmd /c", text.lower())
            self.assertNotIn("dst=", text)
            for line in text.splitlines():
                stripped = line.strip()
                if stripped.lower().startswith("echo"):
                    echo_body = stripped.split(">>", 1)[0]
                    for var in ("%SRC%", "%DST%", "%STAGE%", "%ZIPFILE%", "%LOGDIR%", "%LOGFILE%"):
                        self.assertNotIn(var, echo_body, line)

    @unittest.skipUnless(sys.platform == "win32", "Windows cmd updater")
    def test_cmd_updater_executes_special_char_paths_without_injection(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            install = root / "TDE 安装 & mkdir TDEINJECTMARKER ^ (x) !PATH! %TEMP% % 目录"
            (install / "_internal").mkdir(parents=True)
            (install / "data" / "config").mkdir(parents=True)
            (install / "data" / "logs").mkdir(parents=True)
            (install / "TDE.exe").write_bytes(b"OLD_EXE_SPECIAL")
            (install / "_internal" / "stale_old.dll").write_bytes(b"STALE")
            (install / "data" / "current.json").write_text('{"patch": "19.2"}', encoding="utf-8")
            (install / "data" / "config" / "custom_comps.json").write_text(
                '{"comps": [{"id": "custom:mine"}]}', encoding="utf-8"
            )
            (install / "data" / "logs" / "last.log").write_text("keep-me", encoding="utf-8")

            staging_root = root / "stage & tmp ^ (y) !PATH! %X% 临时"
            pkg = root / "pkg & update ^ (z) ! % 包.zip"
            pkg_sha = _make_portable_zip(pkg, exe_bytes=b"NEW_EXE_SPECIAL")

            staged = stage_and_build_updater_script(
                pkg, install, pid=999999, staging_root=staging_root,
                launch_exe=False, expected_sha256=pkg_sha,
            )
            script = staged["script_path"]
            self.assertEqual(script.name, "apply_update.cmd")
            raw = script.read_bytes()
            self.assertNotIn(b"\r\r\n", raw)
            self.assertIn(b"DisableDelayedExpansion", raw)

            proc = launch_updater_script(script)
            rc = proc.wait(timeout=30)
            self.assertEqual(rc, 0)
            self.assertEqual((install / "TDE.exe").read_bytes(), b"NEW_EXE_SPECIAL")
            self.assertTrue((install / "_internal" / "new_runtime.dll").is_file())
            self.assertFalse((install / "_internal" / "stale_old.dll").exists())
            self.assertTrue((install / "data" / "logs" / "updater.log").is_file())
            self.assertIn("Replaced TDE.exe OK", (install / "data" / "logs" / "updater.log").read_text(encoding="utf-8"))
            self.assertIn("19.3", (install / "data" / "current.json").read_text(encoding="utf-8"))
            self.assertEqual(
                json.loads((install / "data" / "config" / "custom_comps.json").read_text(encoding="utf-8"))["comps"][0]["id"],
                "custom:mine",
            )
            self.assertEqual((install / "data" / "logs" / "last.log").read_text(encoding="utf-8"), "keep-me")
            self.assertTrue((install / "README.md").is_file())
            # No command injection marker may be created anywhere in the test tree/cwd.
            for candidate in (
                root / "TDEINJECTMARKER",
                Path.cwd() / "TDEINJECTMARKER",
                script.parent / "TDEINJECTMARKER",
                staging_root / "TDEINJECTMARKER",
            ):
                self.assertFalse(candidate.exists(), candidate)
            # The staging payload directory is cleaned up by the script after success.
            self.assertFalse(staged["staging_dir"].exists())
            self.assertFalse(pkg.exists())

    def test_download_range_resume_html_206_bad_content_range_is_integrity_abort(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            good_zip = root / "full.zip"
            good_sha = _make_portable_zip(good_zip, exe_bytes=b"HTML_206_" * 2000)
            good_bytes = good_zip.read_bytes()
            split_at = len(good_bytes) // 2
            calls = []
            html_resp = _FakeResponse(
                b"<html>proxy error page</html>",
                status=206,
                content_type="text/html",
                headers={
                    "Content-Range": f"bytes {split_at + 3}-{len(good_bytes)-1}/{len(good_bytes)}",
                    "Content-Length": "26",
                },
            )

            def fake_open(req, timeout=None):
                headers_lc = {k.lower(): v for k, v in req.header_items()}
                calls.append(headers_lc)
                if "range" in headers_lc:
                    return html_resp
                return _FakeResponse(
                    good_bytes[:split_at], status=200,
                    headers={"Content-Length": str(len(good_bytes))},
                )

            info = {
                "sha256": good_sha,
                "size": len(good_bytes),
                "download_urls": [
                    "https://cdn.jsdelivr.net/gh/test/first.zip",
                    "https://cdn.jsdelivr.net/gh/test/second.zip",
                ],
            }
            dest = root / "out.zip"
            with _patch_open("updater", fake_open):
                with self.assertRaises(UpdateIntegrityError):
                    download_release_zip(info, dest, min_bytes=64, race=False)
            # 206 + text/html + mismatched Content-Range start must abort as an integrity
            # failure: no mirror switch, no body read, and no partial output left behind.
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1].get("range"), f"bytes={split_at}-")
            self.assertEqual(html_resp.read_calls, 0)
            self.assertFalse(dest.exists())
            self.assertFalse(dest.with_name(dest.name + ".part").exists())

    @unittest.skipUnless(sys.platform == "win32", "Windows cmd updater")
    def test_stage_and_build_keeps_unrelated_and_previous_staged_scripts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            staging_root = root / "staging_root"
            staging_root.mkdir()
            # Unrelated lookalike directories/files must never be removed by a new staging run.
            unrelated_dir = staging_root / "script_unrelated"
            unrelated_dir.mkdir()
            unrelated_keep = unrelated_dir / "keep.txt"
            unrelated_keep.write_text("do-not-delete", encoding="utf-8")
            lookalike_dir = staging_root / "script_0123456789"
            lookalike_dir.mkdir()
            lookalike_keep = lookalike_dir / "keep.txt"
            lookalike_keep.write_text("do-not-delete-either", encoding="utf-8")
            unrelated_cmd = staging_root / "apply_update_unrelated.cmd"
            unrelated_cmd.write_bytes(b"@echo off\r\nrem unrelated\r\n")
            lookalike_cmd = staging_root / "apply_update_0123456789.cmd"
            lookalike_cmd.write_bytes(b"@echo off\r\nrem lookalike\r\n")

            install_a = root / "install_a"
            install_b = root / "install_b"
            for install in (install_a, install_b):
                (install / "_internal").mkdir(parents=True)
                (install / "TDE.exe").write_bytes(b"OLD_EXE")
                (install / "_internal" / "stale.dll").write_bytes(b"STALE")
            pkg_a = root / "pkg_a.zip"
            sha_a = _make_portable_zip(pkg_a, exe_bytes=b"NEW_EXE_A")
            pkg_b = root / "pkg_b.zip"
            sha_b = _make_portable_zip(pkg_b, exe_bytes=b"NEW_EXE_B")

            first = stage_and_build_updater_script(
                pkg_a, install_a, pid=999999, staging_root=staging_root,
                launch_exe=False, expected_sha256=sha_a,
            )
            first_script = first["script_path"]
            first_bytes = first_script.read_bytes()
            first_payload = first["payload_dir"]
            second = stage_and_build_updater_script(
                pkg_b, install_b, pid=999999, staging_root=staging_root,
                launch_exe=False, expected_sha256=sha_b,
            )
            # Second staging must not mass-delete unrelated or still-pending first-run artifacts.
            self.assertTrue(first_script.is_file())
            self.assertEqual(first_script.read_bytes(), first_bytes)
            self.assertTrue(first_payload.is_dir())
            self.assertTrue((first_payload / "TDE.exe").is_file())
            self.assertTrue(second["script_path"].is_file())
            self.assertNotEqual(first["script_path"], second["script_path"])
            self.assertEqual(unrelated_keep.read_text(encoding="utf-8"), "do-not-delete")
            self.assertEqual(lookalike_keep.read_text(encoding="utf-8"), "do-not-delete-either")
            self.assertTrue(unrelated_cmd.is_file())
            self.assertEqual(lookalike_cmd.read_bytes(), b"@echo off\r\nrem lookalike\r\n")

            # The first staged script is still complete and runnable after the second staging.
            rc = launch_updater_script(first_script).wait(timeout=30)
            self.assertEqual(rc, 0)
            self.assertEqual((install_a / "TDE.exe").read_bytes(), b"NEW_EXE_A")
            self.assertTrue((install_a / "_internal" / "new_runtime.dll").is_file())
            self.assertFalse((install_a / "_internal" / "stale.dll").exists())
            self.assertFalse(pkg_a.exists())
            self.assertFalse(first["staging_dir"].exists())
            # Unrelated items remain intact even after running the first staged script.
            self.assertEqual(unrelated_keep.read_text(encoding="utf-8"), "do-not-delete")
            self.assertTrue(unrelated_cmd.is_file())
            self.assertTrue(second["script_path"].is_file())

    @unittest.skipUnless(sys.platform == "win32", "Windows cmd updater")
    def test_stage_and_build_resolves_absolute_zip_path_for_script(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            install = root / "install"
            (install / "_internal").mkdir(parents=True)
            (install / "TDE.exe").write_bytes(b"OLD_EXE")
            pkg_dir = root / "pkg"
            pkg_dir.mkdir()
            pkg = pkg_dir / "relative.zip"
            sha = _make_portable_zip(pkg, exe_bytes=b"NEW_EXE_ABS")
            other_cwd = root / "other_cwd"
            other_cwd.mkdir()
            old_cwd = os.getcwd()
            try:
                os.chdir(pkg_dir)
                staged = stage_and_build_updater_script(
                    Path("relative.zip"), install, pid=999999,
                    staging_root=root / "stage", launch_exe=False, expected_sha256=sha,
                )
            finally:
                os.chdir(old_cwd)
            raw = staged["script_path"].read_text(encoding="utf-8")
            self.assertIn(str(pkg.resolve()), raw)
            self.assertNotIn('set "ZIPFILE=relative.zip"', raw)
            # Launch from a different working directory: absolute ZIPFILE path still cleans up.
            old_cwd = os.getcwd()
            try:
                os.chdir(other_cwd)
                rc = launch_updater_script(staged["script_path"]).wait(timeout=30)
            finally:
                os.chdir(old_cwd)
            self.assertEqual(rc, 0)
            self.assertEqual((install / "TDE.exe").read_bytes(), b"NEW_EXE_ABS")
            self.assertFalse(pkg.exists())

    def test_updater_script_applies_update_and_preserves_user_config(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            install = root / "云顶助手 TDE 安装目录"
            (install / "_internal").mkdir(parents=True)
            (install / "data" / "config").mkdir(parents=True)
            (install / "data" / "logs").mkdir(parents=True)
            (install / "TDE.exe").write_bytes(b"OLD_EXE_V110")
            (install / "_internal" / "stale_old.dll").write_bytes(b"STALE")
            (install / "data" / "current.json").write_text('{"patch": "19.2"}', encoding="utf-8")
            (install / "data" / "config" / "custom_comps.json").write_text('{"comps": [{"id": "custom:mine"}]}', encoding="utf-8")
            (install / "data" / "logs" / "last.log").write_text("keep-me", encoding="utf-8")

            pkg = root / "update_v120.zip"
            pkg_sha = _make_portable_zip(pkg, exe_bytes=b"NEW_EXE_V120")

            staged = stage_and_build_updater_script(
                pkg,
                install,
                pid=999999,  # non-existent pid so wait_loop exits immediately
                staging_root=root / "tmp_stage",
                launch_exe=False,
                expected_sha256=pkg_sha,
            )
            script = staged["script_path"]
            self.assertTrue(script.is_file())

            # Execute via the real launch_updater_script() detached launcher (catches Win11 DETACHED_PROCESS + CREATE_NO_WINDOW bugs!).
            proc = launch_updater_script(script)
            rc = proc.wait(timeout=25)
            self.assertEqual(rc, 0)

            # New binary, new runtime DLL, updated pack data installed; stale DLL removed; updater.log recorded!
            self.assertEqual((install / "TDE.exe").read_bytes(), b"NEW_EXE_V120")
            self.assertTrue((install / "_internal" / "new_runtime.dll").is_file())
            self.assertFalse((install / "_internal" / "stale_old.dll").exists())
            self.assertTrue((install / "data" / "logs" / "updater.log").is_file())
            self.assertIn("Replaced TDE.exe OK", (install / "data" / "logs" / "updater.log").read_text(encoding="utf-8"))
            self.assertEqual(json.loads((install / "data" / "current.json").read_text(encoding="utf-8"))["patch"], "19.3")

            # CRITICAL: User custom comps & logs MUST be 100% preserved untouched!
            self.assertEqual(
                json.loads((install / "data" / "config" / "custom_comps.json").read_text(encoding="utf-8"))["comps"][0]["id"],
                "custom:mine",
            )
            self.assertEqual((install / "data" / "logs" / "last.log").read_text(encoding="utf-8"), "keep-me")

    def test_qt_update_dialog_offscreen_render(self):
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        from tft_assistant.qt_ui.dialogs import QtUpdateDialog

        app = QApplication.instance() or QApplication([])
        info = {
            "tag": "v1.3.0",
            "version": "1.3.0",
            "notes": "1. 测试自动更新弹窗",
            "size": 170 * 1024 * 1024,
            "is_newer": True,
            "download_urls": ["https://github.com/Nekodake/TFT_Decision_Engine/releases/download/v1.3.0/TDE_Win64_Portable.zip"],
            "pan_url": "https://pan.example.com/s/tde",
        }
        dlg = QtUpdateDialog(release_info=info)
        self.assertIn("v1.3.0", dlg.title_label.text())
        self.assertIn("網盤" if os.getenv('TDE_TW') == '1' else "网盘", dlg.open_page_btn.text())
        # In source-mode (non-frozen), install button must be safely disabled
        self.assertFalse(dlg.install_btn.isEnabled())
        dlg.close()

        from tft_assistant.qt_ui.dialogs import QtChangelogDialog, load_local_changelog
        entries = load_local_changelog()
        self.assertGreaterEqual(len(entries), 8)
        from tft_assistant import APP_VERSION
        self.assertEqual(entries[0]["version"], APP_VERSION)
        cdlg = QtChangelogDialog(on_check_update=lambda: None)
        self.assertIn("更新記錄" if os.getenv('TDE_TW') == '1' else "更新日志", cdlg.windowTitle())
        cdlg.close()
        app.processEvents()

    def test_incremental_patch_plan_abi_guard_and_inplace_apply(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            install = root / "TDE_Patch_Test"
            (install / "_internal" / "tft_assistant" / "assets").mkdir(parents=True)
            (install / "data" / "config").mkdir(parents=True)
            (install / "TDE.exe").write_bytes(b"OLD_EXE_V127")
            (install / "_internal" / "python312.dll").write_bytes(b"PY312_BINARY_STUB" * 100)
            (install / "_internal" / "qt6core.dll").write_bytes(b"QT6_BINARY_STUB" * 100)
            (install / "_internal" / "tft_assistant" / "assets" / "changelog.json").write_text("[]", encoding="utf-8")
            (install / "data" / "config" / "custom_comps.json").write_text('{"comps": ["keep"]}', encoding="utf-8")

            rhash = compute_runtime_fingerprint(install)
            self.assertEqual(len(rhash), 16)
            # Asset edits must NOT invalidate the runtime ABI fingerprint
            (install / "_internal" / "tft_assistant" / "assets" / "changelog.json").write_text('[{"v":"1"}]', encoding="utf-8")
            self.assertEqual(compute_runtime_fingerprint(install), rhash)

            # Build a lightweight patch zip (only TDE.exe + assets + README, NO runtime DLLs)
            patch_zip = root / "TDE_Patch.zip"
            with zipfile.ZipFile(patch_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("TDE/TDE.exe", b"NEW_EXE_V128_PATCH")
                zf.writestr("TDE/_internal/tft_assistant/assets/changelog.json", '[{"version": "1.2.8"}]')
                zf.writestr("TDE/README.md", "# TDE v1.2.8\n")
            patch_sha = compute_file_sha256(patch_zip)
            self.assertEqual(validate_patch_zip(patch_zip), "TDE")

            info = {
                "tag": "v1.2.8",
                "version": "1.2.8",
                "size": 160 * 1024 * 1024,
                "sha256": "f" * 64,
                "download_urls": ["https://github.com/Nekodake/TFT_Decision_Engine/releases/download/v1.2.8/TDE_Win64_Portable.zip"],
                "patch": {
                    "filename": "TDE_Patch.zip",
                    "runtime_hash": rhash,
                    "size": patch_zip.stat().st_size,
                    "sha256": patch_sha,
                    "download_urls": ["https://github.com/Nekodake/TFT_Decision_Engine/releases/download/v1.2.8/TDE_Patch.zip"],
                },
            }
            # Matching runtime hash -> selects lightweight patch plan
            plan_ok = select_download_plan(info, install)
            self.assertTrue(plan_ok["patch_mode"])
            self.assertEqual(plan_ok["kind"], "patch")

            # Execute real incremental patch script via launch_updater_script()
            staged = stage_and_build_updater_script(
                patch_zip, install, pid=999999, staging_root=root / "stg", launch_exe=False,
                patch_mode=True, expected_sha256=patch_sha,
            )
            rc = launch_updater_script(staged["script_path"]).wait(timeout=25)
            self.assertEqual(rc, 0)
            self.assertEqual((install / "TDE.exe").read_bytes(), b"NEW_EXE_V128_PATCH")
            self.assertIn("1.2.8", (install / "_internal" / "tft_assistant" / "assets" / "changelog.json").read_text(encoding="utf-8"))
            # Runtime DLLs and user config MUST remain 100% untouched!
            self.assertTrue((install / "_internal" / "python312.dll").is_file())
            self.assertTrue((install / "_internal" / "qt6core.dll").is_file())
            self.assertIn("keep", (install / "data" / "config" / "custom_comps.json").read_text(encoding="utf-8"))

            # Mismatched runtime hash (e.g. Python 3.13 vs 3.12) -> MUST fall back to full portable zip!
            (install / "_internal" / "python312.dll").write_bytes(b"DIFFERENT_ABI")
            plan_full = select_download_plan(info, install)
            self.assertFalse(plan_full["patch_mode"])
            self.assertEqual(plan_full["kind"], "full")

    def test_update_dialog_integrity_failure_never_falls_back_ready_or_launches(self):
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        from tft_assistant.qt_ui.dialogs import QtUpdateDialog

        app = QApplication.instance() or QApplication([])
        info = {
            "tag": "v1.3.0", "version": "1.3.0", "is_newer": True,
            "size": 1024, "sha256": "a" * 64,
            "download_urls": ["https://github.com/Nekodake/TFT_Decision_Engine/releases/download/v1.3.0/TDE_Win64_Portable.zip"],
        }
        plan = {
            "kind": "patch", "patch_mode": True, "min_bytes": 1, "size": 1,
            "info": {"tag": "v1.3.0", "version": "1.3.0", "size": 1, "sha256": "b" * 64,
                     "download_urls": ["https://github.com/Nekodake/TFT_Decision_Engine/releases/download/v1.3.0/TDE_Patch.zip"]},
        }
        for scenario in ("download_integrity", "stage_integrity"):
            with self.subTest(scenario=scenario):
                applied = Mock()
                dlg = QtUpdateDialog(release_info=info, on_apply_and_quit=applied)
                dlg._poll_timer.stop()
                try:
                    download = Mock()
                    if scenario == "download_integrity":
                        download.side_effect = UpdateIntegrityError("SHA-256 校验不一致，已中止更新")
                        stage = Mock()
                    else:
                        download.return_value = {"path": Path("ignored.zip"), "sha256": "0" * 64}
                        stage = Mock(side_effect=UpdateIntegrityError("SHA-256 校验不一致，已中止安装"))
                    launch = Mock()
                    with patch("tft_assistant.updater.current_install_dir", return_value=Path(tempfile.gettempdir())), \
                         patch("tft_assistant.updater.select_download_plan", return_value=plan), \
                         patch("tft_assistant.updater.download_release_zip", download), \
                         patch("tft_assistant.updater.stage_and_build_updater_script", stage), \
                         patch("tft_assistant.updater.launch_updater_script", launch):
                        dlg._start_download()
                        dlg._worker_thread.join(timeout=10)
                        events = list(dlg._queue.queue)
                        kinds = [ev[0] for ev in events]
                        self.assertEqual(kinds.count("ready"), 0, kinds)
                        self.assertIn("error", kinds)
                        dlg._drain_events()
                        self.assertNotIn("正在关闭旧版", dlg.status_label.text())
                        self.assertIn("自动更新失败", dlg.status_label.text())
                        self.assertEqual(download.call_count, 1)
                        if scenario == "download_integrity":
                            stage.assert_not_called()
                        else:
                            self.assertEqual(stage.call_count, 1)
                        applied.assert_not_called()
                        launch.assert_not_called()
                finally:
                    dlg.close()
                    dlg.deleteLater()
                    app.processEvents()

    def test_update_dialog_default_race_security_error_no_fallback_ready_or_launch(self):
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        from tft_assistant.qt_ui.dialogs import QtUpdateDialog

        app = QApplication.instance() or QApplication([])
        info = {
            "tag": "v1.3.0", "version": "1.3.0", "is_newer": True,
            "size": 1024, "sha256": "a" * 64,
            "download_urls": ["https://github.com/Nekodake/TFT_Decision_Engine/releases/download/v1.3.0/TDE_Win64_Portable.zip"],
        }
        plan = {
            "kind": "patch", "patch_mode": True, "min_bytes": 1, "size": 1,
            "info": {"tag": "v1.3.0", "version": "1.3.0", "size": 1, "sha256": "b" * 64,
                     "download_urls": [
                         "https://cdn.jsdelivr.net/gh/test/patch1.zip",
                         "https://cdn.jsdelivr.net/gh/test/patch2.zip",
                     ]},
        }
        applied = Mock()
        dlg = QtUpdateDialog(release_info=info, on_apply_and_quit=applied)
        dlg._poll_timer.stop()
        try:
            stage = Mock()
            launch = Mock()
            with patch("tft_assistant.updater.current_install_dir", return_value=Path(tempfile.gettempdir())), \
                 patch("tft_assistant.updater.select_download_plan", return_value=plan), \
                 patch("tft_assistant.updater._open_url", side_effect=UntrustedSourceError("拒绝不受信任的重定向")), \
                 patch("tft_assistant.updater.stage_and_build_updater_script", stage), \
                 patch("tft_assistant.updater.launch_updater_script", launch):
                dlg._start_download()
                dlg._worker_thread.join(timeout=10)
                events = list(dlg._queue.queue)
                kinds = [ev[0] for ev in events]
                self.assertEqual(kinds.count("ready"), 0, kinds)
                self.assertIn("error", kinds)
                dlg._drain_events()
                self.assertNotIn("正在关闭旧版", dlg.status_label.text())
                self.assertIn("自动更新失败", dlg.status_label.text())
                stage.assert_not_called()
                applied.assert_not_called()
                launch.assert_not_called()
        finally:
            dlg.close()
            dlg.deleteLater()
            app.processEvents()

    def test_concurrent_node_racing_and_low_speed_failover(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pkg = root / "patch_fast.zip"
            with zipfile.ZipFile(pkg, "w", compression=zipfile.ZIP_STORED) as zf:
                zf.writestr("TDE/TDE.exe", b"Z" * (220 * 1024))
            pkg_bytes = pkg.read_bytes()
            pkg_sha = compute_file_sha256(pkg)

            def fake_urlopen(req, timeout=None):
                url = _url(req)
                if url.endswith("/html_err.zip"):
                    return _FakeResponse(b"<html>rate limited</html>", content_type="text/html")
                if url.endswith("/slow.zip"):
                    return _FakeResponse(pkg_bytes, delay=0.18)
                if url.endswith("/fast.zip"):
                    return _FakeResponse(pkg_bytes)
                raise OSError("404 missing")

            cands = [
                ("坏节点", "https://cdn.jsdelivr.net/gh/test/html_err.zip"),
                ("慢节点", "https://cdn.jsdelivr.net/gh/test/slow.zip"),
                ("快节点", "https://cdn.jsdelivr.net/gh/test/fast.zip"),
            ]
            with _patch_open("updater", fake_urlopen):
                ranked = rank_download_candidates(cands, probe_timeout=2.0)
                self.assertEqual(ranked[0][0], "快节点")

                # Even with race=False and slow node first, low-speed failover switches to fast node!
                info = {
                    "sha256": pkg_sha,
                    "size": len(pkg_bytes),
                    "download_urls": [
                        "https://cdn.jsdelivr.net/gh/test/slow.zip",
                        "https://cdn.jsdelivr.net/gh/test/fast.zip",
                    ],
                }
                dest = root / "out_patch.zip"
                res = download_release_zip(
                    info, dest, min_bytes=1024, patch_mode=True,
                    race=False, min_speed_bps=800 * 1024, slow_check_after=0.15,
                )
                self.assertEqual(res["sha256"], pkg_sha)
                self.assertTrue(res["patch_mode"])


if __name__ == "__main__":
    unittest.main()
