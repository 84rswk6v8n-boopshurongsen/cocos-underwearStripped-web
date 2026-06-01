from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import unquote, urlparse

MAX_FILE_NAME_LENGTH = 120

RESOURCE_EXTENSIONS = {
    "png",
    "jpg",
    "jpeg",
    "webp",
    "gif",
    "svg",
    "mp3",
    "wav",
    "ogg",
    "m4a",
    "mp4",
    "webm",
    "js",
    "mjs",
    "css",
    "json",
    "wasm",
    "bin",
    "plist",
    "atlas",
    "fnt",
    "cconb",
    "ttf",
    "otf",
    "woff",
    "woff2",
}

MIME_EXTENSION = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
    "image/svg+xml": "svg",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/wav": "wav",
    "audio/ogg": "ogg",
    "audio/mp4": "m4a",
    "video/mp4": "mp4",
    "video/webm": "webm",
    "text/javascript": "js",
    "application/javascript": "js",
    "application/x-javascript": "js",
    "text/css": "css",
    "application/json": "json",
    "text/json": "json",
    "application/wasm": "wasm",
    "font/ttf": "ttf",
    "font/otf": "otf",
    "font/woff": "woff",
    "font/woff2": "woff2",
    "application/font-woff": "woff",
    "application/font-woff2": "woff2",
}

TYPE_FOLDERS = {
    "image": "images",
    "media": "media",
    "script": "scripts",
    "stylesheet": "styles",
    "font": "fonts",
}


@dataclass(frozen=True)
class ClassifiedResource:
    accepted: bool
    folder: str
    extension: str = ""
    content_type: str = ""
    request_type: str = "other"


def normalize_http_url(raw_url: str | None) -> str:
    if not raw_url:
        return ""
    parsed = urlparse(str(raw_url))
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    return parsed.geturl()


def extension_from_name(name: str) -> str:
    clean = str(name or "").split("/")[-1]
    if "." not in clean:
        return ""
    ext = clean.rsplit(".", 1)[-1].lower()
    return ext if ext else ""


def extension_from_url(raw_url: str) -> str:
    parsed = urlparse(raw_url)
    return extension_from_name(parsed.path)


def folder_for_extension(extension: str, content_type: str = "") -> str:
    ext = (extension or "").lower()
    if ext in {"png", "jpg", "jpeg", "webp", "gif", "svg"}:
        return "images"
    if ext in {"mp3", "wav", "ogg", "m4a", "mp4", "webm"}:
        return "media"
    if ext in {"js", "mjs"}:
        return "scripts"
    if ext == "css":
        return "styles"
    if ext in {"ttf", "otf", "woff", "woff2"}:
        return "fonts"
    if ext in {"json", "bin", "plist", "atlas", "fnt", "cconb"} or content_type == "application/json":
        return "data"
    if ext == "wasm":
        return "wasm"
    return "other"


def infer_request_type(candidate: dict[str, Any], url: str) -> str:
    source = str(candidate.get("source") or candidate.get("initiatorType") or candidate.get("type") or "").lower()
    ext = extension_from_url(url)
    if source in {"img", "image", "imageset"}:
        return "image"
    if source in {"audio", "video", "source", "track", "media"}:
        return "media"
    if source == "script" or ext in {"js", "mjs"}:
        return "script"
    if source in {"css", "link", "stylesheet"} or ext == "css":
        return "stylesheet"
    if ext in {"ttf", "otf", "woff", "woff2"}:
        return "font"
    if ext in {"png", "jpg", "jpeg", "webp", "gif", "svg"}:
        return "image"
    if ext in {"mp3", "wav", "ogg", "m4a", "mp4", "webm"}:
        return "media"
    return source or "other"


def classify_scanned_resource(candidate: dict[str, Any], url: str, content_type: str = "") -> ClassifiedResource:
    request_type = infer_request_type(candidate, url)
    clean_content_type = (content_type or "").split(";", 1)[0].strip().lower()
    url_ext = extension_from_url(url)
    mime_ext = MIME_EXTENSION.get(clean_content_type, "")
    ext = url_ext or mime_ext

    if request_type in TYPE_FOLDERS:
        return ClassifiedResource(True, TYPE_FOLDERS[request_type], ext, clean_content_type, request_type)
    if ext in RESOURCE_EXTENSIONS:
        return ClassifiedResource(True, folder_for_extension(ext, clean_content_type), ext, clean_content_type, request_type)
    if mime_ext in RESOURCE_EXTENSIONS:
        return ClassifiedResource(True, folder_for_extension(mime_ext, clean_content_type), mime_ext, clean_content_type, request_type)
    return ClassifiedResource(False, "other", ext, clean_content_type, request_type)


def candidate_size(candidate: dict[str, Any]) -> int:
    for key in ("size", "contentLength", "encodedBodySize", "transferSize", "decodedBodySize"):
        try:
            value = int(candidate.get(key) or 0)
        except (TypeError, ValueError):
            value = 0
        if value > 0:
            return value
    return 0


def safe_decode(value: str) -> str:
    try:
        return unquote(value)
    except Exception:
        return value


def sanitize_file_name(value: str) -> str:
    text = re.sub(r'[\\/:*?"<>|]+', "_", str(value or ""))
    text = re.sub(r"\s+", "_", text)
    text = re.sub(r"_+", "_", text).strip("_")
    return text[:180] or "resource"


def sanitize_segment(value: str) -> str:
    return re.sub(r"\.+$", "", sanitize_file_name(value)) or "unknown"


def short_hash(value: str) -> str:
    hash_value = 2166136261
    for char in value:
        hash_value ^= ord(char)
        hash_value = (hash_value * 16777619) & 0xFFFFFFFF
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    if hash_value == 0:
        return "0"
    out = ""
    while hash_value:
        hash_value, rem = divmod(hash_value, 36)
        out = digits[rem] + out
    return out[:8]


def append_hash_to_file_name(name: str, hash_text: str) -> str:
    if "." not in name or name.rfind(".") <= 0:
        return f"{name}-{hash_text}"
    index = name.rfind(".")
    return f"{name[:index]}-{hash_text}{name[index:]}"


def shorten_file_name(name: str, hash_text: str) -> str:
    index = name.rfind(".")
    extension = name[index:] if index > 0 else ""
    base = name[:index] if index > 0 else name
    max_base = MAX_FILE_NAME_LENGTH - len(extension) - len(hash_text) - 1
    return f"{base[: max(16, max_base)]}-{hash_text}{extension}"


def build_download_path(raw_url: str, host: str, resource: ClassifiedResource, used_paths: set[str]) -> str:
    parsed = urlparse(raw_url)
    clean_host = sanitize_segment(host or parsed.hostname or "unknown-host")
    url_hash = short_hash(raw_url)
    path_parts = [sanitize_segment(safe_decode(part)) for part in parsed.path.split("/") if part]
    name = path_parts.pop() if path_parts else "index"

    if not extension_from_name(name) and resource.extension:
        name = f"{name}.{resource.extension}"
    if parsed.query:
        name = append_hash_to_file_name(name, url_hash)
    if len(name) > MAX_FILE_NAME_LENGTH:
        name = shorten_file_name(name, url_hash)

    path = str(PurePosixPath("web-capture", clean_host, *path_parts, name))
    if path in used_paths:
        name = append_hash_to_file_name(name, url_hash)
        path = str(PurePosixPath("web-capture", clean_host, *path_parts, name))
    used_paths.add(path)
    return path


def spine_base_path(host: str, spine: dict[str, Any]) -> str:
    return str(
        PurePosixPath(
            "web-capture",
            sanitize_segment(host or "captured-site"),
            "_spine",
            sanitize_segment(str(spine.get("bundle") or "bundle")),
            sanitize_segment(str(spine.get("name") or spine.get("path") or "spine")),
        )
    )


def file_name_from_url(raw_url: str) -> str:
    parsed = urlparse(raw_url or "")
    parts = [part for part in parsed.path.split("/") if part]
    return sanitize_segment(safe_decode(parts[-1])) if parts else ""

