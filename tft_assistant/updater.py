"""Self-update check, multi-source resilient download, verification, and safe in-place upgrade for TDE."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from urllib.parse import urljoin, urlsplit
import uuid
import zipfile

from . import APP_VERSION, GITHUB_REPO, LATEST_RELEASE_API, RELEASES_URL, is_newer_version

PORTABLE_ASSET_NAME = "TDE_Win64_Portable.zip"
PATCH_ASSET_NAME = "TDE_Patch.zip"

# Mainland China accessible manifest mirrors (jsDelivr fastly/cdn + GitHub raw fallback)
MANIFEST_URLS = (
    f"https://fastly.jsdelivr.net/gh/{GITHUB_REPO}@main/latest_release.json",
    f"https://cdn.jsdelivr.net/gh/{GITHUB_REPO}@main/latest_release.json",
    f"https://raw.githubusercontent.com/{GITHUB_REPO}/main/latest_release.json",
)

# Acceleration proxies for github.com release assets (ALWAYS verified via SHA-256 + zip integrity!)
GITHUB_PROXY_PREFIXES = (
    ("国内加速节点 1", "https://gh-proxy.com/"),
    ("国内加速节点 2", "https://ghfast.top/"),
    ("国内加速节点 3", "https://ghproxy.net/"),
    ("国内加速节点 4", "https://gh.ddlc.top/"),
)

# Only these official / explicitly mirrored HTTPS hosts may serve manifests or update packages.
# Every redirect hop is checked against the same allowlist before it is followed.
TRUSTED_HOSTS = frozenset({
    "api.github.com",
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "raw.githubusercontent.com",
    "fastly.jsdelivr.net",
    "cdn.jsdelivr.net",
    "gh-proxy.com",
    "ghfast.top",
    "ghproxy.net",
    "gh.ddlc.top",
})

# Subdirectories inside <install_dir>/data that hold user-authored state and must NEVER be overwritten.
PRESERVED_DATA_DIRS = ("config", "logs", "recaps")

CHUNK_SIZE = 64 * 1024
DEFAULT_MIN_ZIP_BYTES = 10 * 1024 * 1024  # 10 MB guard against HTML error pages for full portable zip
DEFAULT_MIN_PATCH_BYTES = 512 * 1024      # 512 KB guard for incremental patch zip
DEFAULT_MIN_SPEED_BPS = 150 * 1024        # 150 KB/s low-speed failover threshold when backup mirrors remain
RUNTIME_BINARY_EXTS = frozenset({".dll", ".pyd", ".onnx", ".so"})


class UpdateError(RuntimeError):
    """Raised when downloading, validating, or staging a release update fails."""


class UpdateCancelledError(UpdateError):
    """Raised when the user cancels an active update download."""


class UpdateIntegrityError(UpdateError):
    """Integrity/security validation failed; the whole update flow must abort (never switch source)."""


class UpdateNetworkError(UpdateError):
    """Transient network/download failure; trying another trusted mirror is allowed."""


class UntrustedSourceError(UpdateIntegrityError):
    """The initial URL or a redirect target is not HTTPS or not on the trusted host allowlist."""


_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _trusted_https_url(url: str, allowed_hosts=None) -> bool:
    """Only credential-free HTTPS URLs on the trusted host allowlist are allowed."""
    hosts = TRUSTED_HOSTS if allowed_hosts is None else allowed_hosts
    try:
        parts = urlsplit(str(url or "").strip())
        port = parts.port
    except ValueError:
        return False
    host = (parts.hostname or "").strip().lower()
    return (parts.scheme.lower() == "https" and bool(host)
            and host in hosts
            and port in (None, 443)
            and parts.username is None and parts.password is None
            and not any(ch.isspace() for ch in host))


def _clean_sha256(value) -> str:
    sha = str(value or "").strip().lower()
    return sha if _SHA256_RE.fullmatch(sha) else ""


class TrustedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validate every redirect hop against HTTPS + trusted host allowlist before following."""

    def __init__(self, allowed_hosts=None):
        super().__init__()
        self.allowed_hosts = frozenset(TRUSTED_HOSTS if allowed_hosts is None else allowed_hosts)

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urljoin(req.full_url, str(newurl or ""))
        if not _trusted_https_url(target, self.allowed_hosts):
            raise UntrustedSourceError(f"拒绝不受信任的重定向目标：{target}")
        return super().redirect_request(req, fp, code, msg, headers, target)


def _trusted_opener(allowed_hosts=None):
    return urllib.request.build_opener(TrustedRedirectHandler(allowed_hosts))


def _open_url(req_or_url, *, timeout: float, allowed_hosts=None):
    """Open a trusted HTTPS URL while rejecting untrusted redirect hops."""
    url = req_or_url.full_url if isinstance(req_or_url, urllib.request.Request) else str(req_or_url)
    if not _trusted_https_url(url, allowed_hosts):
        raise UntrustedSourceError(f"拒绝不受信任的下载来源：{url}")
    return _trusted_opener(allowed_hosts).open(req_or_url, timeout=timeout)


def is_frozen_portable() -> bool:
    """Return True when running from a PyInstaller-packaged portable executable."""
    return bool(getattr(sys, "frozen", False))


def current_install_dir() -> Path:
    """Return the root directory of the current installation."""
    if is_frozen_portable():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def compute_runtime_fingerprint(install_dir: Path) -> str:
    """Compute a fast ABI fingerprint of `_internal` compiled runtimes (.dll/.pyd/.onnx).

    Changes whenever Python / PySide6 / OpenCV / ONNX Runtime binaries change, while remaining
    100% invariant across pure-Python / asset updates so eligible users can download a ~8 MB
    incremental patch instead of the 152 MB full portable bundle.
    """
    internal = Path(install_dir) / "_internal"
    if not internal.is_dir():
        return ""
    entries: list[str] = []
    for path in internal.rglob("*"):
        if not path.is_file():
            continue
        if path.suffix.lower() not in RUNTIME_BINARY_EXTS:
            continue
        try:
            rel = path.relative_to(internal).as_posix().lower()
            if rel.startswith("tft_assistant/"):
                continue
            entries.append(f"{rel}:{path.stat().st_size}")
        except OSError:
            continue
    if not entries:
        return ""
    entries.sort()
    return hashlib.sha256("\n".join(entries).encode("utf-8")).hexdigest()[:16]


def _http_get_json(url: str, timeout: float = 4.0) -> dict | None:
    try:
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json, application/json",
                "User-Agent": f"TDE/{APP_VERSION}",
            },
        )
        with _open_url(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except UpdateIntegrityError:
        raise
    except Exception:
        return None


def _parse_github_release(payload: dict) -> dict | None:
    tag = str(payload.get("tag_name") or "").strip()
    if not tag:
        return None
    assets = payload.get("assets") if isinstance(payload.get("assets"), list) else []
    target_asset = None
    patch_asset = None
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        aname = str(asset.get("name") or "")
        low = aname.lower()
        if low == PATCH_ASSET_NAME.lower() or ("patch" in low and low.endswith(".zip")):
            patch_asset = asset
            continue
        if low == PORTABLE_ASSET_NAME.lower() or low.endswith(".zip"):
            target_asset = asset
            if low == PORTABLE_ASSET_NAME.lower():
                continue

    def _extract_asset(asset_obj):
        if not asset_obj:
            return [], 0, ""
        urls, sz, sha = [], 0, ""
        dl = str(asset_obj.get("browser_download_url") or "").strip()
        if dl:
            urls.append(dl)
        try:
            sz = int(asset_obj.get("size") or 0)
        except (TypeError, ValueError):
            sz = 0
        dig = str(asset_obj.get("digest") or "").strip()
        if dig.lower().startswith("sha256:"):
            sha = dig.split(":", 1)[1].strip().lower()
        elif re.fullmatch(r"[0-9a-fA-F]{64}", dig):
            sha = dig.lower()
        return urls, sz, sha

    download_urls, size, sha256 = _extract_asset(target_asset)
    patch_urls, patch_size, patch_sha = _extract_asset(patch_asset)
    patch_info = (
        {
            "filename": str(patch_asset.get("name") or PATCH_ASSET_NAME),
            "runtime_hash": "",
            "size": patch_size,
            "sha256": patch_sha,
            "download_urls": patch_urls,
        }
        if patch_urls else None
    )

    return {
        "tag": tag,
        "version": tag.lstrip("vV"),
        "name": str(payload.get("name") or tag).strip(),
        "notes": str(payload.get("body") or "").strip(),
        "url": str(payload.get("html_url") or RELEASES_URL).strip(),
        "pan_url": "",
        "download_urls": download_urls,
        "size": size,
        "sha256": sha256,
        "patch": patch_info,
        "source": "github",
    }


def _parse_patch_dict(raw_patch) -> dict | None:
    if not isinstance(raw_patch, dict):
        return None
    urls_raw = raw_patch.get("download_urls")
    urls = [str(u).strip() for u in urls_raw if isinstance(u, str) and u.strip()] if isinstance(urls_raw, list) else []
    single = str(raw_patch.get("download_url") or "").strip()
    if single and single not in urls:
        urls.insert(0, single)
    if not urls:
        return None
    try:
        sz = int(raw_patch.get("size") or 0)
    except (TypeError, ValueError):
        sz = 0
    sha = _clean_sha256(raw_patch.get("sha256"))
    rhash = str(raw_patch.get("runtime_hash") or "").strip().lower()
    return {
        "filename": str(raw_patch.get("filename") or PATCH_ASSET_NAME).strip(),
        "runtime_hash": rhash,
        "size": sz,
        "sha256": sha,
        "download_urls": urls,
    }


def _parse_manifest_payload(payload: dict) -> dict | None:
    tag = str(payload.get("tag") or payload.get("version") or "").strip()
    if not tag:
        return None
    if not tag.lower().startswith("v") and tag[0].isdigit():
        tag = f"v{tag}"
    urls_raw = payload.get("download_urls")
    download_urls: list[str] = []
    if isinstance(urls_raw, list):
        download_urls = [str(u).strip() for u in urls_raw if isinstance(u, str) and u.strip()]
    single_url = str(payload.get("download_url") or "").strip()
    if single_url and single_url not in download_urls:
        download_urls.insert(0, single_url)
    try:
        size = int(payload.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    sha = _clean_sha256(payload.get("sha256"))
    return {
        "tag": tag,
        "version": tag.lstrip("vV"),
        "name": str(payload.get("name") or f"TDE {tag}").strip(),
        "notes": str(payload.get("notes") or "").strip(),
        "url": str(payload.get("release_url") or RELEASES_URL).strip(),
        "pan_url": str(payload.get("pan_url") or "").strip(),
        "download_urls": download_urls,
        "size": size,
        "sha256": sha,
        "patch": _parse_patch_dict(payload.get("patch")),
        "source": "manifest",
    }


def fetch_latest_release_info(
    timeout: float = 4.0,
    *,
    current_version: str = APP_VERSION,
    api_url: str = LATEST_RELEASE_API,
    manifest_urls: tuple[str, ...] = MANIFEST_URLS,
    allow_same: bool = False,
) -> dict | None:
    """Query GitHub Releases API + China-friendly CDN manifest fallback.

    Returns a normalized release info dict if a newer release exists (or any valid
    release when ``allow_same=True``), otherwise ``None``.
    """
    gh_info = None
    if api_url:
        gh_raw = _http_get_json(api_url, timeout=timeout)
        if gh_raw:
            gh_info = _parse_github_release(gh_raw)

    man_info = None
    # Always query CDN manifest when GitHub API fails OR to enrich sha256/pan_url/patch runtime_hash/mirrors
    gh_patch = (gh_info or {}).get("patch") if isinstance(gh_info, dict) else None
    need_manifest = (
        gh_info is None
        or not gh_info.get("sha256")
        or not gh_info.get("pan_url")
        or not (isinstance(gh_patch, dict) and gh_patch.get("runtime_hash"))
    )
    if need_manifest and manifest_urls:
        for murl in manifest_urls:
            mraw = _http_get_json(murl, timeout=min(timeout, 3.5))
            if mraw:
                man_info = _parse_manifest_payload(mraw)
                if man_info:
                    break

    chosen = None
    if gh_info and man_info:
        if is_newer_version(man_info["tag"], gh_info["tag"]):
            chosen = man_info
        else:
            chosen = dict(gh_info)
            # Merge extra fields from manifest when tags match (same release)
            if not is_newer_version(gh_info["tag"], man_info["tag"]):
                if not chosen.get("sha256") and man_info.get("sha256"):
                    chosen["sha256"] = man_info["sha256"]
                if not chosen.get("pan_url") and man_info.get("pan_url"):
                    chosen["pan_url"] = man_info["pan_url"]
                if not chosen.get("notes") and man_info.get("notes"):
                    chosen["notes"] = man_info["notes"]
                for extra_u in man_info.get("download_urls") or []:
                    if extra_u not in chosen["download_urls"]:
                        chosen["download_urls"].append(extra_u)
                mpatch = man_info.get("patch")
                if isinstance(mpatch, dict):
                    gpatch = chosen.get("patch")
                    if not isinstance(gpatch, dict):
                        chosen["patch"] = dict(mpatch)
                    else:
                        merged_p = dict(gpatch)
                        if not merged_p.get("runtime_hash") and mpatch.get("runtime_hash"):
                            merged_p["runtime_hash"] = mpatch["runtime_hash"]
                        if not merged_p.get("sha256") and mpatch.get("sha256"):
                            merged_p["sha256"] = mpatch["sha256"]
                        if not merged_p.get("size") and mpatch.get("size"):
                            merged_p["size"] = mpatch["size"]
                        for pu in mpatch.get("download_urls") or []:
                            if pu not in merged_p["download_urls"]:
                                merged_p["download_urls"].append(pu)
                        chosen["patch"] = merged_p
    elif gh_info:
        chosen = gh_info
    elif man_info:
        chosen = man_info

    if not chosen:
        return None

    newer = is_newer_version(chosen["tag"], current_version)
    chosen["is_newer"] = newer
    chosen["current_version"] = current_version
    if not newer and not allow_same:
        return None
    return chosen


def build_download_candidates(info: dict) -> list[tuple[str, str]]:
    """Build ordered (source_label, url) candidates including China mirror fallbacks."""
    raw_urls = [str(u).strip() for u in (info.get("download_urls") or []) if isinstance(u, str) and u.strip()]
    direct_non_gh: list[tuple[str, str]] = []
    direct_gh: list[tuple[str, str]] = []
    proxied_gh: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(bucket: list[tuple[str, str]], label: str, url: str) -> None:
        if url and url not in seen and _trusted_https_url(url):
            seen.add(url)
            bucket.append((label, url))

    for u in raw_urls:
        if not _trusted_https_url(u):
            raise UntrustedSourceError(f"拒绝不受信任的下载来源：{u}")
        if u.startswith("https://github.com/"):
            _add(direct_gh, "GitHub 官方源", u)
            for plabel, prefix in GITHUB_PROXY_PREFIXES:
                _add(proxied_gh, plabel, f"{prefix}{u}")
        else:
            _add(direct_non_gh, "直连高速源", u)

    return direct_non_gh + direct_gh + proxied_gh


def select_download_plan(info: dict, install_dir: Path | None = None) -> dict:
    """Choose fast incremental patch (~8 MB) when local `_internal` ABI matches, else full portable zip.

    If the local ABI matches a patch entry whose digest is missing/malformed, abort instead of
    silently downgrading to the full package.
    """
    patch = info.get("patch") if isinstance(info, dict) else None
    if isinstance(patch, dict) and patch.get("runtime_hash") and install_dir is not None:
        local_hash = compute_runtime_fingerprint(Path(install_dir))
        if local_hash and local_hash == str(patch["runtime_hash"]).strip().lower():
            patch_sha = _clean_sha256(patch.get("sha256"))
            patch_urls = [u for u in (patch.get("download_urls") or []) if isinstance(u, str) and u.strip()]
            if not patch_sha or not patch_urls:
                raise UpdateIntegrityError("增量补丁包缺少有效摘要或可信下载地址，已中止更新（禁止降级完整包）")
            patch_dl_info = {
                "tag": info.get("tag"),
                "version": info.get("version"),
                "size": int(patch.get("size") or 0),
                "sha256": patch_sha,
                "download_urls": patch_urls,
            }
            return {
                "kind": "patch",
                "patch_mode": True,
                "info": patch_dl_info,
                "size": patch_dl_info["size"],
                "min_bytes": DEFAULT_MIN_PATCH_BYTES,
            }
    return {
        "kind": "full",
        "patch_mode": False,
        "info": dict(info) if isinstance(info, dict) else {},
        "size": int((info or {}).get("size") or 0),
        "min_bytes": DEFAULT_MIN_ZIP_BYTES,
    }


def _probe_download_candidate(
    label: str,
    url: str,
    *,
    timeout: float = 2.6,
    probe_bytes: int = 65536,
) -> tuple[bool, float, str, str]:
    """Probe a candidate URL with a tiny ranged GET (64 KB) to measure live throughput & reachability."""
    if not _trusted_https_url(url):
        raise UntrustedSourceError(f"拒绝不受信任的测速来源：{url}")
    t0 = time.monotonic()
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": f"TDE/{APP_VERSION}",
                "Range": f"bytes=0-{probe_bytes - 1}",
            },
        )
        with _open_url(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200) or 200
            if status >= 400:
                return False, 0.0, label, url
            ctype = str(resp.headers.get("Content-Type") or "").lower()
            if "text/html" in ctype:
                return False, 0.0, label, url
            data = resp.read(probe_bytes)
            if not data or data[:2] != b"PK":
                return False, 0.0, label, url
            elapsed = max(0.02, time.monotonic() - t0)
            return True, len(data) / elapsed, label, url
    except UpdateIntegrityError:
        raise
    except Exception:
        return False, 0.0, label, url


def rank_download_candidates(
    candidates: list[tuple[str, str]],
    *,
    probe_timeout: float = 2.6,
    probe_bytes: int = 65536,
) -> list[tuple[str, str]]:
    """Concurrently race all download nodes and sort fastest reachable mirrors first."""
    if len(candidates) <= 1:
        return list(candidates)
    fast: list[tuple[float, int, str, str]] = []
    rest: list[tuple[int, str, str]] = []
    with ThreadPoolExecutor(max_workers=min(6, len(candidates))) as pool:
        fut_map = {
            pool.submit(_probe_download_candidate, lbl, u, timeout=probe_timeout, probe_bytes=probe_bytes): (idx, lbl, u)
            for idx, (lbl, u) in enumerate(candidates)
        }
        for fut in as_completed(fut_map):
            idx, lbl, u = fut_map[fut]
            try:
                ok, bps, _, _ = fut.result()
            except UpdateIntegrityError:
                raise
            except Exception:
                ok, bps = False, 0.0
            if ok:
                fast.append((bps, idx, lbl, u))
            else:
                rest.append((idx, lbl, u))
    fast.sort(key=lambda row: (-row[0], row[1]))
    rest.sort(key=lambda row: row[0])
    return [(lbl, u) for _, _, lbl, u in fast] + [(lbl, u) for _, lbl, u in rest]


def _check_zip_common(zip_path: Path) -> set[str]:
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            bad = zf.testzip()
            if bad is not None:
                raise UpdateIntegrityError(f"压缩包校验损坏：{bad}")
            names = zf.namelist()
    except UpdateIntegrityError:
        raise
    except zipfile.BadZipFile as exc:
        raise UpdateIntegrityError("下载的文件不是有效的 ZIP 压缩包") from exc
    except OSError as exc:
        raise UpdateIntegrityError(f"无法读取压缩包：{exc}") from exc
    except (RuntimeError, NotImplementedError, ValueError) as exc:
        # Encrypted entries or unsupported compression methods are integrity/format failures.
        raise UpdateIntegrityError(f"压缩包无法安全解压（不支持的压缩方式或已加密）：{exc}") from exc

    if not names:
        raise UpdateIntegrityError("更新包为空")

    norm_names: set[str] = set()
    for raw_name in names:
        clean = raw_name.replace("\\", "/")
        if clean.startswith("/") or re.match(r"^[A-Za-z]:", clean):
            raise UpdateIntegrityError(f"更新包包含非法绝对路径：{raw_name}")
        parts = [p for p in clean.split("/") if p]
        if any(p == ".." for p in parts):
            raise UpdateIntegrityError(f"更新包包含非法路径跳转：{raw_name}")
        norm_names.add("/".join(parts))
    return norm_names


def validate_portable_zip(zip_path: Path) -> str:
    """Validate full portable zip integrity, reject path traversal, and verify TDE.exe + _internal layout."""
    norm_names = _check_zip_common(zip_path)
    if "TDE/TDE.exe" in norm_names and any(n.startswith("TDE/_internal/") for n in norm_names):
        return "TDE"
    if "TDE.exe" in norm_names and any(n.startswith("_internal/") for n in norm_names):
        return ""
    raise UpdateIntegrityError("更新包结构不完整（缺少 TDE.exe 或 _internal 运行库）")


def validate_patch_zip(zip_path: Path) -> str:
    """Validate incremental patch zip integrity, reject path traversal, and verify TDE.exe is present."""
    norm_names = _check_zip_common(zip_path)
    if "TDE/TDE.exe" in norm_names:
        return "TDE"
    if "TDE.exe" in norm_names:
        return ""
    raise UpdateIntegrityError("增量补丁包结构不完整（缺少 TDE.exe）")


def compute_file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            buf = stream.read(CHUNK_SIZE)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest().lower()


def download_release_zip(
    info: dict,
    dest_zip: Path,
    *,
    progress_cb=None,
    cancel_event=None,
    timeout: float = 18.0,
    min_bytes: int = DEFAULT_MIN_ZIP_BYTES,
    patch_mode: bool = False,
    race: bool = True,
    min_speed_bps: float = DEFAULT_MIN_SPEED_BPS,
    slow_check_after: float = 6.0,
) -> dict:
    """Download & verify portable or patch zip with concurrent node racing & low-speed auto-failover."""
    raw_sha = str(info.get("sha256") or "").strip().lower()
    if not _SHA256_RE.fullmatch(raw_sha):
        raise UpdateIntegrityError("缺少或格式无效的 SHA-256 摘要，已中止下载")
    expected_sha = raw_sha
    candidates = build_download_candidates(info)
    if not candidates:
        raise UpdateIntegrityError("该版本未提供可信的 HTTPS 更新包地址")

    expected_size = int(info.get("size") or 0)
    if race and len(candidates) >= 2:
        if progress_cb:
            progress_cb(0, expected_size, 0.0, "正在并发测速选择最快下载节点...")
        candidates = rank_download_candidates(candidates)

    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_zip.with_name(dest_zip.name + ".part")

    errors: list[str] = []
    total_cands = len(candidates)
    for cand_idx, (label, url) in enumerate(candidates):
        if cancel_event is not None and cancel_event.is_set():
            raise UpdateCancelledError("已取消下载")
        has_fallback = (cand_idx < total_cands - 1)
        if progress_cb:
            progress_cb(0, expected_size, 0.0, f"正在连接 {label}...")
        try:
            if not _trusted_https_url(url):
                raise UntrustedSourceError(f"拒绝不受信任的下载来源：{url}")
            req = urllib.request.Request(url, headers={"User-Agent": f"TDE/{APP_VERSION}"})
            with _open_url(req, timeout=timeout) as resp:
                hdr_len = resp.headers.get("Content-Length")
                total = int(hdr_len) if (hdr_len and hdr_len.isdigit()) else expected_size
                hasher = hashlib.sha256()
                downloaded = 0
                t0 = time.monotonic()
                last_emit = 0.0

                with part_path.open("wb") as out:
                    while True:
                        if cancel_event is not None and cancel_event.is_set():
                            raise UpdateCancelledError("已取消下载")
                        chunk = resp.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        out.write(chunk)
                        hasher.update(chunk)
                        downloaded += len(chunk)
                        now_t = time.monotonic()
                        elapsed = max(0.05, now_t - t0)
                        avg_spd = downloaded / elapsed
                        # Low-speed failover: abandon sluggish mirrors (<150 KB/s after 6s) when backup nodes remain.
                        if (
                            has_fallback
                            and min_speed_bps > 0
                            and elapsed >= slow_check_after
                            and avg_spd < min_speed_bps
                            and (not total or downloaded < total * 0.75)
                        ):
                            kb_s = avg_spd / 1024.0
                            if progress_cb:
                                progress_cb(0, expected_size, 0.0, f"{label} 较慢（{kb_s:.0f} KB/s），自动切换下一个节点...")
                            raise UpdateNetworkError(f"下载过慢（{kb_s:.0f} KB/s）")
                        if progress_cb and (now_t - last_emit >= 0.12 or (total and downloaded >= total)):
                            progress_cb(downloaded, total, avg_spd, f"正在从 {label} 下载...")
                            last_emit = now_t

            if downloaded < min_bytes:
                raise UpdateIntegrityError(f"下载体积过小（{downloaded} 字节），疑似无效响应")

            actual_sha = hasher.hexdigest().lower()
            if actual_sha != expected_sha:
                raise UpdateIntegrityError("SHA-256 校验不一致，已中止更新")

            if progress_cb:
                progress_cb(downloaded, max(total, downloaded), 0.0, "正在校验压缩包完整性...")
            root_prefix = validate_patch_zip(part_path) if patch_mode else validate_portable_zip(part_path)

            if dest_zip.exists():
                dest_zip.unlink()
            part_path.replace(dest_zip)
            return {
                "path": dest_zip,
                "sha256": actual_sha,
                "size": downloaded,
                "source": label,
                "root_prefix": root_prefix,
                "patch_mode": patch_mode,
            }
        except UpdateCancelledError:
            if part_path.exists():
                try:
                    part_path.unlink()
                except OSError:
                    pass
            raise
        except UpdateIntegrityError:
            # Integrity/security failures must abort the whole flow: never try another mirror.
            if part_path.exists():
                try:
                    part_path.unlink()
                except OSError:
                    pass
            raise
        except (UpdateNetworkError, OSError, TimeoutError, urllib.error.URLError, http.client.HTTPException) as exc:
            errors.append(f"{label}: {exc}")
            if part_path.exists():
                try:
                    part_path.unlink()
                except OSError:
                    pass
        except Exception:
            if part_path.exists():
                try:
                    part_path.unlink()
                except OSError:
                    pass
            raise

    detail = "；".join(errors[-2:]) if errors else "未知网络错误"
    raise UpdateNetworkError(f"所有下载源均失败（{detail}）")


def _check_dir_writable(target_dir: Path) -> None:
    probe = target_dir / f".tde_update_probe_{uuid.uuid4().hex[:8]}"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        raise UpdateError(
            f"当前程序目录无写入权限（{target_dir}）。请将 TDE 移至非系统保护目录，或手动解压新版覆盖。"
        ) from exc


def _ps_single_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def stage_and_build_updater_script(
    zip_path: Path,
    install_dir: Path,
    *,
    pid: int | None = None,
    staging_root: Path | None = None,
    launch_exe: bool = True,
    patch_mode: bool = False,
    expected_sha256: str | None = None,
) -> dict:
    """Safely extract full or incremental patch zip to staging and generate a UTF-8 PowerShell self-update script."""
    install_dir = Path(install_dir).resolve()
    expected_sha = _clean_sha256(expected_sha256)
    if not expected_sha:
        raise UpdateIntegrityError("缺少或格式无效的 SHA-256 摘要，已中止安装")
    if not install_dir.is_dir():
        raise UpdateError(f"目标安装目录不存在：{install_dir}")
    if compute_file_sha256(Path(zip_path)) != expected_sha:
        raise UpdateIntegrityError("SHA-256 校验不一致，已中止安装")
    _check_dir_writable(install_dir)

    root_prefix = validate_patch_zip(zip_path) if patch_mode else validate_portable_zip(zip_path)
    base_tmp = Path(staging_root) if staging_root is not None else (Path(tempfile.gettempdir()) / "tde_update")
    run_id = uuid.uuid4().hex[:10]
    staging_dir = base_tmp / f"staging_{run_id}"
    staging_dir.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(zip_path, "r") as zf:
        zf.extractall(staging_dir)

    payload_dir = (staging_dir / root_prefix) if root_prefix else staging_dir
    if not (payload_dir / "TDE.exe").is_file():
        raise UpdateError("解压后未找到 TDE.exe，已中止更新")

    wait_pid = int(pid if pid is not None else os.getpid())
    script_path = base_tmp / f"apply_update_{run_id}.ps1"
    log_path = install_dir / "data" / "logs" / "updater.log"
    preserved_arr = ", ".join(_ps_single_quote(d) for d in PRESERVED_DATA_DIRS)
    launch_block = (
        'Log "Relaunching TDE.exe"\r\n'
        'Start-Process -FilePath (Join-Path $Dst "TDE.exe") -WorkingDirectory $Dst\r\n'
        if launch_exe
        else ""
    )

    if patch_mode:
        internal_block = (
            "    # 1. Incremental patch: update ONLY _internal\\tft_assistant\\assets (preserve 145 MB runtime intact!)\r\n"
            "    $SrcAssets = Join-Path $Src '_internal\\tft_assistant\\assets'\r\n"
            "    $DstAssets = Join-Path $Dst '_internal\\tft_assistant\\assets'\r\n"
            "    if (Test-Path $SrcAssets) {\r\n"
            "        if (Test-Path $DstAssets) { Remove-Item -LiteralPath $DstAssets -Recurse -Force }\r\n"
            "        $DstParent = Split-Path -Parent $DstAssets\r\n"
            "        if (-not (Test-Path $DstParent)) { New-Item -ItemType Directory -Path $DstParent -Force | Out-Null }\r\n"
            "        Copy-Item -LiteralPath $SrcAssets -Destination $DstAssets -Recurse -Force\r\n"
            "        Log 'Patched _internal\\tft_assistant\\assets OK'\r\n"
            "    }\r\n"
        )
    else:
        internal_block = (
            "    # 1. Replace _internal safely via atomic rename-aside + copy (never nests _internal\\_internal)\r\n"
            "    $SrcInt = Join-Path $Src '_internal'\r\n"
            "    $DstInt = Join-Path $Dst '_internal'\r\n"
            "    $OldInt = Join-Path $Dst (\"_internal.old_\" + $RunId)\r\n"
            "    if (Test-Path $SrcInt) {\r\n"
            "        if (Test-Path $DstInt) {\r\n"
            "            $moved = $false\r\n"
            "            for ($r = 0; $r -lt 12; $r++) {\r\n"
            "                try { Move-Item -LiteralPath $DstInt -Destination $OldInt -Force; $moved = $true; break }\r\n"
            "                catch { Start-Sleep -Milliseconds 400 }\r\n"
            "            }\r\n"
            "            if (-not $moved) {\r\n"
            "                for ($r = 0; $r -lt 8; $r++) {\r\n"
            "                    try { Remove-Item -LiteralPath $DstInt -Recurse -Force; break }\r\n"
            "                    catch { Start-Sleep -Milliseconds 400 }\r\n"
            "                }\r\n"
            "            }\r\n"
            "        }\r\n"
            "        Copy-Item -LiteralPath $SrcInt -Destination $DstInt -Recurse -Force\r\n"
            "        if (Test-Path $OldInt) { Remove-Item -LiteralPath $OldInt -Recurse -Force -ErrorAction SilentlyContinue }\r\n"
            "        Log 'Replaced _internal OK'\r\n"
            "    }\r\n"
        )

    mode_lbl = "patch" if patch_mode else "full"
    script_body = (
        "$ErrorActionPreference = 'Stop'\r\n"
        f"$Src = {_ps_single_quote(str(payload_dir))}\r\n"
        f"$Dst = {_ps_single_quote(str(install_dir))}\r\n"
        f"$Stage = {_ps_single_quote(str(staging_dir))}\r\n"
        f"$ZipFile = {_ps_single_quote(str(zip_path))}\r\n"
        f"$LogFile = {_ps_single_quote(str(log_path))}\r\n"
        f"$RunId = {_ps_single_quote(run_id)}\r\n"
        f"$WaitPid = {wait_pid}\r\n"
        f"$Preserved = @({preserved_arr})\r\n"
        "function Log($msg) {\r\n"
        "    try {\r\n"
        "        $dir = Split-Path -Parent $LogFile\r\n"
        "        if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }\r\n"
        "        Add-Content -LiteralPath $LogFile -Value ((Get-Date -Format 's') + ' ' + $msg) -Encoding UTF8\r\n"
        "    } catch {}\r\n"
        "}\r\n"
        "try {\r\n"
        f"    Log \"Updater started mode={mode_lbl} wait_pid=$WaitPid dst=$Dst\"\r\n"
        "    for ($i = 0; $i -lt 50; $i++) {\r\n"
        "        if (-not (Get-Process -Id $WaitPid -ErrorAction SilentlyContinue)) { break }\r\n"
        "        Start-Sleep -Milliseconds 300\r\n"
        "    }\r\n"
        "    Start-Sleep -Milliseconds 350\r\n"
        f"{internal_block}"
        "    # 2. Merge data directory while strictly preserving user config/logs/recaps\r\n"
        "    $SrcData = Join-Path $Src 'data'\r\n"
        "    $DstData = Join-Path $Dst 'data'\r\n"
        "    if (Test-Path $SrcData) {\r\n"
        "        if (-not (Test-Path $DstData)) { New-Item -ItemType Directory -Path $DstData -Force | Out-Null }\r\n"
        "        Get-ChildItem -LiteralPath $SrcData -Force | ForEach-Object {\r\n"
        "            if ($Preserved -contains $_.Name) { return }\r\n"
        "            $target = Join-Path $DstData $_.Name\r\n"
        "            if ($_.PSIsContainer) {\r\n"
        "                if (Test-Path $target) { Remove-Item -LiteralPath $target -Recurse -Force }\r\n"
        "                Copy-Item -LiteralPath $_.FullName -Destination $target -Recurse -Force\r\n"
        "            } else {\r\n"
        "                Copy-Item -LiteralPath $_.FullName -Destination $target -Force\r\n"
        "            }\r\n"
        "        }\r\n"
        "        Log 'Merged data OK'\r\n"
        "    }\r\n"
        "    # 3. Replace TDE.exe and top-level docs with retry\r\n"
        "    foreach ($fname in @('TDE.exe', 'README.md', 'USER_GUIDE.md', 'LICENSE')) {\r\n"
        "        $sf = Join-Path $Src $fname\r\n"
        "        if (Test-Path $sf) {\r\n"
        "            $df = Join-Path $Dst $fname\r\n"
        "            for ($r = 0; $r -lt 12; $r++) {\r\n"
        "                try { Copy-Item -LiteralPath $sf -Destination $df -Force; break }\r\n"
        "                catch { Start-Sleep -Milliseconds 400 }\r\n"
        "            }\r\n"
        "        }\r\n"
        "    }\r\n"
        "    Log 'Replaced TDE.exe OK'\r\n"
        f"    {launch_block}"
        "} catch {\r\n"
        "    Log ('ERROR: ' + $_.Exception.Message)\r\n"
        "    throw\r\n"
        "} finally {\r\n"
        "    Remove-Item -LiteralPath $Stage -Recurse -Force -ErrorAction SilentlyContinue\r\n"
        "    Remove-Item -LiteralPath $ZipFile -Force -ErrorAction SilentlyContinue\r\n"
        "    Remove-Item -LiteralPath $MyInvocation.MyCommand.Path -Force -ErrorAction SilentlyContinue\r\n"
        "}\r\n"
    )
    # UTF-8 with BOM ensures Windows PowerShell 5.1 reads Chinese paths without garbling!
    script_path.write_text(script_body, encoding="utf-8-sig")
    return {
        "script_path": script_path,
        "payload_dir": payload_dir,
        "staging_dir": staging_dir,
        "patch_mode": patch_mode,
    }


def launch_updater_script(script_path: Path) -> subprocess.Popen:
    """Spawn the generated Windows PowerShell update script detached from the current process.

    IMPORTANT: On Windows 11, combining DETACHED_PROCESS with CREATE_NO_WINDOW causes
    powershell.exe to exit immediately (rc=0) without executing -File. Use ONLY
    CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW with DEVNULL stdio handles.
    """
    flags = 0
    for attr in ("CREATE_NEW_PROCESS_GROUP", "CREATE_NO_WINDOW"):
        flags |= getattr(subprocess, attr, 0)
    return subprocess.Popen(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-WindowStyle",
            "Hidden",
            "-File",
            str(script_path),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
        close_fds=True,
    )
