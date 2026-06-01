from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import quote, urljoin, urlparse

from .downloader import FetchClient, HttpStatusError
from .paths import (
    extension_from_name,
    normalize_http_url,
    sanitize_file_name,
    safe_decode,
)

COCOS_BASE64_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/="
COCOS_BASE64_VALUES = {ord(char): index for index, char in enumerate(COCOS_BASE64_CHARS)}


@dataclass
class CocosScanResult:
    root: str = ""
    settings_url: str = ""
    images: list[dict[str, Any]] = field(default_factory=list)
    spines: list[dict[str, Any]] = field(default_factory=list)
    assets: list[dict[str, Any]] = field(default_factory=list)
    failures: list[dict[str, Any]] = field(default_factory=list)
    diagnostics: dict[str, Any] = field(default_factory=dict)


async def scan_cocos(
    page_url: str,
    candidates: list[dict[str, Any]],
    runtime_info: dict[str, Any],
    client: FetchClient,
    scan_concurrency: int,
    include_spine: bool = True,
    include_images: bool = True,
    progress: Callable[[dict[str, Any]], None] | None = None,
) -> CocosScanResult:
    result = CocosScanResult(
        diagnostics={
            "settingsFound": False,
            "configCandidates": 0,
            "configRootsTried": 0,
            "configsSkipped404": 0,
            "bundlesTried": 0,
            "configsLoaded": 0,
            "textureEntries": 0,
            "imagesResolved": 0,
            "imagesSkippedNoNative": 0,
            "imagesSkippedMissingFile": 0,
            "skeletonEntries": 0,
            "assetEntries": 0,
            "assetsLoaded": 0,
            "importLoaded": 0,
        }
    )
    resource_urls = [item.get("url") for item in candidates if item.get("url")]
    resource_urls.extend(runtime_info.get("resourceUrls") or [])
    resource_urls = unique_http_urls(resource_urls)

    settings = runtime_info.get("settings")
    settings_url = runtime_info.get("settingsUrl") or find_cocos_settings_url(resource_urls)
    if not settings and settings_url:
        try:
            settings = parse_settings_text(await client.fetch_text(settings_url))
        except Exception as exc:
            result.failures.append({"stage": "settings", "url": settings_url, "error": str(exc)})

    settings_root = get_cocos_root_from_settings_url(settings_url) if settings_url else get_cocos_root_from_page_url(page_url)
    records = build_cocos_config_records(settings, settings_root, resource_urls)
    result.root = settings_root
    result.settings_url = settings_url or ""
    result.diagnostics["settingsFound"] = bool(get_bundle_versions(settings))
    result.diagnostics["configCandidates"] = len(records)
    result.diagnostics["configRootsTried"] = len({candidate["root"] for record in records for candidate in record["candidates"]})

    if not records:
        result.failures.append(
            {
                "stage": "settings",
                "error": "未找到 Cocos bundleVers/assets.bundleVers 或 assets/<bundle>/config.<hash>.json"
                if settings_url
                else "未找到 Cocos settings 或 bundle config",
            }
        )
        return result

    known_image_urls: set[str] = set()
    known_spines: set[str] = set()
    semaphore = asyncio.Semaphore(max(1, scan_concurrency))
    processed = 0
    total = len(records)

    def emit_progress(stage: str, bundle: str = "") -> None:
        if not progress:
            return
        progress(
            {
                "stage": stage,
                "bundle": bundle,
                "processed": processed,
                "total": total,
                "images": len(result.images),
                "spines": len(result.spines),
                "assets": len(result.assets),
                "failures": len(result.failures),
                "configsLoaded": result.diagnostics.get("configsLoaded", 0),
                "configsSkipped404": result.diagnostics.get("configsSkipped404", 0),
            }
        )

    async def process_record(record: dict[str, Any]) -> None:
        nonlocal processed
        async with semaphore:
            bundle_name = str(record.get("bundleName") or "")
            emit_progress("扫描中", bundle_name)
            try:
                await process_config_record(
                    record,
                    result,
                    client,
                    known_image_urls,
                    known_spines,
                    include_spine,
                    include_images,
                    lambda: emit_progress("扫描中", bundle_name),
                )
            finally:
                processed += 1
                emit_progress("已处理", bundle_name)

    emit_progress("准备扫描")
    await asyncio.gather(*(process_record(record) for record in records))
    emit_progress("扫描完成")
    return result


async def process_config_record(
    record: dict[str, Any],
    result: CocosScanResult,
    client: FetchClient,
    known_image_urls: set[str],
    known_spines: set[str],
    include_spine: bool,
    include_images: bool,
    progress: Callable[[], None] | None = None,
) -> None:
    bundle_name = record["bundleName"]
    result.diagnostics["bundlesTried"] += 1
    try:
        resolved = await fetch_first_available_config(record, client, result)
        if not resolved:
            return
        config = resolved["config"]
        root = resolved["root"]
        result.diagnostics["configsLoaded"] += 1

        native_versions = build_version_map(config, "native")
        import_versions = build_version_map(config, "import")
        import_cache: dict[str, Any] = {}

        async def load_import(import_uuid: str, import_version: str) -> tuple[str, Any]:
            import_url = build_import_url(root, bundle_name, config, import_uuid, import_version)
            if import_url not in import_cache:
                import_cache[import_url] = await client.fetch_json(import_url)
                result.diagnostics["importLoaded"] += 1
            return import_url, import_cache[import_url]

        if include_images:
            image_entries = find_texture_path_entries(config)
            result.diagnostics["textureEntries"] += len(image_entries)
            await resolve_cocos_images(
                image_entries,
                result,
                client,
                root,
                bundle_name,
                config,
                native_versions,
                known_image_urls,
                progress,
            )

        asset_entries = find_import_asset_entries(config)
        result.diagnostics["assetEntries"] += len(asset_entries)
        await resolve_import_assets(asset_entries, result, root, bundle_name, config, import_versions, load_import, progress)

        skeleton_entries = find_skeleton_path_entries(config)
        result.diagnostics["skeletonEntries"] += len(skeleton_entries)
        if not include_spine:
            return

        for entry in skeleton_entries:
            try:
                compact_uuid = config.get("uuids", [])[entry["uuidIndex"]] if entry["uuidIndex"] is not None else entry["rawKey"]
                uuid = decode_cocos_uuid(compact_uuid)
                import_version = import_versions.get(uuid)
                import_uuid = uuid
                pack_info = None
                if not import_version:
                    pack = find_pack_for_uuid(config, entry["uuidIndex"])
                    if pack:
                        pack_info = pack
                        import_uuid = pack["uuid"]
                        import_version = import_versions.get(import_uuid)
                if not import_version:
                    raise RuntimeError(f"缺少 import version: {uuid}")
                import_url, import_json = await load_import(import_uuid, import_version)
                extracted = extract_skeleton_data(import_json, pack_info.get("memberIndex") if pack_info else None)
                texture_result = resolve_texture_files(root, bundle_name, config, native_versions, import_json, extracted, entry["path"])
                raw_atlas_result = resolve_raw_atlas_files(
                    root,
                    bundle_name,
                    config,
                    native_versions,
                    import_json,
                    extracted,
                    entry["path"],
                )
                spine = {
                    "bundle": bundle_name,
                    "path": entry["path"],
                    "name": sanitize_file_name(str(extracted.get("name") or entry["path"] or "spine")),
                    "uuid": uuid,
                    "importUuid": import_uuid,
                    "importUrl": import_url,
                    "importJson": import_json,
                    "importDeps": import_json[1] if isinstance(import_json, list) and len(import_json) > 1 and isinstance(import_json[1], list) else [],
                    "importPack": pack_info,
                    "atlasText": extracted.get("atlasText") or "",
                    "textureNames": extracted.get("textureNames") or [],
                    "textureRefs": extracted.get("textureRefs") or [],
                    "skeletonJson": extracted.get("skeletonJson") or {},
                    "textureFiles": texture_result["files"],
                    "rawAtlasFiles": raw_atlas_result["files"],
                    "failures": [*texture_result["failures"], *raw_atlas_result["failures"]],
                    "spineVersion": ((extracted.get("skeletonJson") or {}).get("skeleton") or {}).get("spine", ""),
                }
                spine_id = spine_selection_id(spine)
                if spine_id not in known_spines:
                    known_spines.add(spine_id)
                    result.spines.append(spine)
                for warning in spine["failures"]:
                    result.failures.append({"bundle": bundle_name, "path": entry["path"], **warning})
                if progress:
                    progress()
            except Exception as exc:
                result.failures.append({"bundle": bundle_name, "stage": "spine", "path": entry["path"], "error": str(exc)})
                if progress:
                    progress()
    except Exception as exc:
        result.failures.append(
            {
                "bundle": bundle_name,
                "stage": "config",
                "url": (record.get("candidates") or [{}])[0].get("url", ""),
                "error": str(exc),
            }
        )


async def fetch_first_available_config(record: dict[str, Any], client: FetchClient, result: CocosScanResult) -> dict[str, Any] | None:
    for candidate in record.get("candidates") or []:
        try:
            config = await client.fetch_json(candidate["url"])
            return {**candidate, "config": config}
        except HttpStatusError as exc:
            if exc.status == 404:
                result.diagnostics["configsSkipped404"] += 1
                continue
            raise
    return None


async def resolve_cocos_images(
    entries: list[dict[str, Any]],
    result: CocosScanResult,
    client: FetchClient,
    root: str,
    bundle_name: str,
    config: dict[str, Any],
    native_versions: dict[str, str],
    known_image_urls: set[str],
    progress: Callable[[], None] | None = None,
) -> None:
    image_semaphore = asyncio.Semaphore(24)

    async def resolve_one(entry: dict[str, Any]) -> None:
        async with image_semaphore:
            compact_uuid = config.get("uuids", [])[entry["uuidIndex"]] if entry["uuidIndex"] is not None else entry["rawKey"]
            uuid = decode_cocos_uuid(compact_uuid)
            version = native_versions.get(uuid)
            if not version:
                result.diagnostics["imagesSkippedNoNative"] += 1
                if progress:
                    progress()
                return
            image_file = await resolve_native_image_file(root, bundle_name, config, uuid, version, entry["path"], client)
            if not image_file:
                result.diagnostics["imagesSkippedMissingFile"] += 1
                if progress:
                    progress()
                return
            image = {"bundle": bundle_name, "path": entry["path"], "uuid": uuid, **image_file}
            image_url = normalize_http_url(image["url"])
            if image_url and image_url not in known_image_urls:
                known_image_urls.add(image_url)
                result.images.append(image)
                result.diagnostics["imagesResolved"] += 1
            if progress:
                progress()

    await asyncio.gather(*(resolve_one(entry) for entry in entries))


def unique_http_urls(urls: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for raw_url in urls:
        url = normalize_http_url(raw_url)
        if url and url not in seen:
            seen.add(url)
            result.append(url)
    return result


def find_cocos_settings_url(urls: list[str]) -> str:
    for raw_url in urls:
        url = normalize_http_url(raw_url)
        if re.search(r"/src/settings(?:\.[^/?#]+)?\.(?:js|json)(?:[?#].*)?$", url):
            return url
    return ""


def build_cocos_config_records(settings: dict[str, Any] | None, settings_root: str, candidate_urls: list[str]) -> list[dict[str, Any]]:
    records: dict[str, dict[str, Any]] = {}
    root_candidates = find_cocos_root_candidates(settings_root, candidate_urls)

    def add_candidate(bundle_name: str, version: str, candidate: dict[str, Any]) -> None:
        key = f"{bundle_name}\n{version or ''}"
        records.setdefault(key, {"bundleName": bundle_name, "version": version, "candidates": []})
        if any(item["url"] == candidate["url"] for item in records[key]["candidates"]):
            return
        if candidate.get("source") == "resource":
            records[key]["candidates"].insert(0, candidate)
        else:
            records[key]["candidates"].append(candidate)

    for raw_url in candidate_urls:
        record = parse_cocos_config_url(raw_url)
        if record:
            add_candidate(
                record["bundleName"],
                record["version"],
                {"url": record["configUrl"], "root": record["root"], "source": "resource"},
            )

    bundle_vers = get_bundle_versions(settings)
    if isinstance(bundle_vers, dict):
        for bundle_name, version in bundle_vers.items():
            if not version:
                continue
            for root in root_candidates:
                encoded_bundle = quote(str(bundle_name), safe="")
                add_candidate(
                    str(bundle_name),
                    str(version),
                    {
                        "root": root,
                        "url": urljoin(root, f"assets/{encoded_bundle}/config.{version}.json"),
                        "source": "settings",
                    },
                )
    return list(records.values())


def find_cocos_root_candidates(settings_root: str, candidate_urls: list[str]) -> list[str]:
    roots: list[str] = []

    def add_root(value: str) -> None:
        root = ensure_trailing_slash(value)
        if root and root not in roots:
            roots.append(root)

    add_root(settings_root)
    for raw_url in candidate_urls:
        root = infer_cocos_root_from_asset_url(raw_url)
        if root:
            add_root(root)
    return roots


def infer_cocos_root_from_asset_url(raw_url: str) -> str:
    url = normalize_http_url(raw_url)
    if not url:
        return ""
    clean = re.sub(r"[?#].*$", "", url)
    match = re.match(r"^(.*\/assets\/)[^/]+\/(?:config\.[^/]+\.json|index\.[^/]+\.js|(?:import|native)\/.+)$", clean)
    if match:
        return match.group(1).removesuffix("assets/")
    generic = re.match(r"^(.*\/)[^/]+\/(?:config\.[^/]+\.json|index\.[^/]+\.js|(?:import|native)\/.+)$", clean)
    return generic.group(1) if generic else ""


def parse_cocos_config_url(raw_url: str) -> dict[str, str] | None:
    url = normalize_http_url(raw_url)
    clean = re.sub(r"[?#].*$", "", url)
    match = re.match(r"^(.*\/assets\/)([^/]+)\/config\.([^/.]+)\.json$", clean)
    if match:
        return {
            "root": match.group(1).removesuffix("assets/"),
            "bundleName": safe_decode(match.group(2)),
            "version": match.group(3),
            "configUrl": clean,
        }
    match = re.match(r"^(.*\/)([^/]+)\/config\.([^/.]+)\.json$", clean)
    if not match:
        return None
    return {
        "root": f"{match.group(1)}{match.group(2)}/",
        "bundleName": safe_decode(match.group(2)),
        "version": match.group(3),
        "configUrl": clean,
    }


def get_cocos_root_from_settings_url(settings_url: str) -> str:
    clean = re.sub(r"[?#].*$", "", settings_url or "")
    return re.sub(r"/src/settings(?:\.[^/]+)?\.(?:js|json)$", "/", clean)


def get_cocos_root_from_page_url(page_url: str) -> str:
    parsed = urlparse(page_url)
    path = parsed.path
    if not path.endswith("/"):
        path = re.sub(r"/[^/]*$", "/", path)
    return parsed._replace(path=path, params="", query="", fragment="").geturl()


def ensure_trailing_slash(value: str) -> str:
    return value if not value or value.endswith("/") else f"{value}/"


def parse_settings_text(text: str) -> dict[str, Any]:
    source = str(text or "")
    stripped = source.strip()
    if stripped.startswith("{"):
        return json.loads(stripped)
    assignment = source.find("window._CCSettings")
    if assignment < 0:
        raise RuntimeError("未找到 window._CCSettings")
    first_brace = source.find("{", assignment)
    if first_brace < 0:
        raise RuntimeError("window._CCSettings 格式异常")
    object_source = extract_balanced_object(source, first_brace)
    try:
        return json.loads(object_source)
    except json.JSONDecodeError:
        return json.loads(normalize_js_object_literal(object_source))


def get_bundle_versions(settings: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(settings, dict):
        return {}
    bundle_vers = settings.get("bundleVers")
    if isinstance(bundle_vers, dict):
        return bundle_vers
    assets = settings.get("assets")
    if isinstance(assets, dict) and isinstance(assets.get("bundleVers"), dict):
        return assets["bundleVers"]
    return {}


def extract_balanced_object(source: str, start_index: int) -> str:
    depth = 0
    quote_char = ""
    escaped = False
    for index in range(start_index, len(source)):
        char = source[index]
        if quote_char:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote_char:
                quote_char = ""
            continue
        if char in {'"', "'", "`"}:
            quote_char = char
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return source[start_index : index + 1]
    raise RuntimeError("window._CCSettings 对象没有闭合")


def normalize_js_object_literal(source: str) -> str:
    value = re.sub(r"/\*[\s\S]*?\*/", "", source)
    value = re.sub(r"(^|[^:])//.*$", r"\1", value, flags=re.MULTILINE)
    value = re.sub(r"([{,]\s*)([A-Za-z_$][\w$]*)(\s*:)", r'\1"\2"\3', value)
    value = re.sub(r"'([^'\\]*(?:\\.[^'\\]*)*)'", lambda m: '"' + m.group(1).replace('"', '\\"') + '"', value)
    value = re.sub(r",\s*([}\]])", r"\1", value)
    return value


def find_texture_path_entries(config: dict[str, Any]) -> list[dict[str, Any]]:
    result = []
    paths = config.get("paths") if isinstance(config.get("paths"), dict) else {}
    types = config.get("types") if isinstance(config.get("types"), list) else []
    uuids = config.get("uuids") if isinstance(config.get("uuids"), list) else []
    for raw_key, value in paths.items():
        if not isinstance(value, list):
            continue
        type_index = value[1] if len(value) > 1 else None
        type_name = types[type_index] if isinstance(type_index, int) and type_index < len(types) else type_index
        if type_name not in {"cc.Texture2D", "cc.ImageAsset"}:
            continue
        uuid_index = int(raw_key) if str(raw_key).isdigit() and int(raw_key) < len(uuids) else None
        result.append({"rawKey": raw_key, "uuidIndex": uuid_index, "path": str(value[0] if value else raw_key), "typeName": type_name})
    return result


def find_skeleton_path_entries(config: dict[str, Any]) -> list[dict[str, Any]]:
    result = []
    paths = config.get("paths") if isinstance(config.get("paths"), dict) else {}
    types = config.get("types") if isinstance(config.get("types"), list) else []
    uuids = config.get("uuids") if isinstance(config.get("uuids"), list) else []
    for raw_key, value in paths.items():
        if not isinstance(value, list):
            continue
        path = str(value[0] if value else raw_key)
        type_index = value[1] if len(value) > 1 else None
        type_name = types[type_index] if isinstance(type_index, int) and type_index < len(types) else type_index
        if type_name != "sp.SkeletonData":
            continue
        uuid_index = int(raw_key) if str(raw_key).isdigit() and int(raw_key) < len(uuids) else None
        result.append({"rawKey": raw_key, "uuidIndex": uuid_index, "path": path, "typeName": type_name})
    return result


IMPORT_ASSET_TYPES = {"cc.JsonAsset", "cc.Prefab", "cc.SceneAsset", "cc.Scene"}


def find_import_asset_entries(config: dict[str, Any]) -> list[dict[str, Any]]:
    result = []
    paths = config.get("paths") if isinstance(config.get("paths"), dict) else {}
    types = config.get("types") if isinstance(config.get("types"), list) else []
    uuids = config.get("uuids") if isinstance(config.get("uuids"), list) else []
    for raw_key, value in paths.items():
        if not isinstance(value, list):
            continue
        path = str(value[0] if value else raw_key)
        type_index = value[1] if len(value) > 1 else None
        type_name = types[type_index] if isinstance(type_index, int) and type_index < len(types) else type_index
        if type_name not in IMPORT_ASSET_TYPES:
            continue
        uuid_index = int(raw_key) if str(raw_key).isdigit() and int(raw_key) < len(uuids) else None
        result.append({"rawKey": raw_key, "uuidIndex": uuid_index, "path": path, "typeName": type_name})
    return result


async def resolve_import_assets(
    entries: list[dict[str, Any]],
    result: CocosScanResult,
    root: str,
    bundle_name: str,
    config: dict[str, Any],
    import_versions: dict[str, str],
    load_import,
    progress: Callable[[], None] | None = None,
) -> None:
    for entry in entries:
        try:
            compact_uuid = config.get("uuids", [])[entry["uuidIndex"]] if entry["uuidIndex"] is not None else entry["rawKey"]
            uuid = decode_cocos_uuid(compact_uuid)
            import_version = import_versions.get(uuid)
            import_uuid = uuid
            pack_info = None
            if not import_version:
                pack = find_pack_for_uuid(config, entry["uuidIndex"])
                if pack:
                    pack_info = pack
                    import_uuid = pack["uuid"]
                    import_version = import_versions.get(import_uuid)
            if not import_version:
                raise RuntimeError(f"缺少 import version: {uuid}")
            import_url, import_json = await load_import(import_uuid, import_version)
            member = extract_import_member(import_json, pack_info.get("memberIndex") if pack_info else None)
            asset = {
                "bundle": bundle_name,
                "path": entry["path"],
                "name": sanitize_file_name(entry["path"].split("/")[-1] or entry["path"] or "asset"),
                "typeName": entry["typeName"],
                "uuid": uuid,
                "importUuid": import_uuid,
                "importUrl": import_url,
                "importPack": pack_info,
                "importJson": member,
                "jsonData": extract_json_asset_data(member) if entry["typeName"] == "cc.JsonAsset" else None,
                "summary": summarize_import_asset(member, entry["typeName"]),
            }
            result.assets.append(asset)
            result.diagnostics["assetsLoaded"] += 1
            if progress:
                progress()
        except Exception as exc:
            result.failures.append({"bundle": bundle_name, "stage": "asset", "path": entry["path"], "error": str(exc)})
            if progress:
                progress()


def extract_import_member(import_json: Any, pack_member_index: int | None = None) -> Any:
    if pack_member_index is None:
        return import_json
    try:
        return import_json[5][pack_member_index]
    except Exception:
        return import_json


def extract_json_asset_data(member: Any) -> Any:
    queue = [member]
    while queue:
        value = queue.pop(0)
        if isinstance(value, list):
            if len(value) >= 3 and isinstance(value[1], str) and isinstance(value[2], (dict, list)):
                return value[2]
            queue.extend(child for child in value if isinstance(child, list))
    return None


def summarize_import_asset(member: Any, type_name: str) -> dict[str, Any]:
    summary: dict[str, Any] = {"typeName": type_name}
    if type_name == "cc.JsonAsset":
        data = extract_json_asset_data(member)
        if isinstance(data, dict):
            summary["jsonKeys"] = list(data.keys())[:50]
            summary["itemCount"] = len(data.get("itemInfo") or []) if isinstance(data.get("itemInfo"), list) else 0
        elif isinstance(data, list):
            summary["jsonLength"] = len(data)
        return summary
    node_names = collect_likely_node_names(member)
    summary["nodeNames"] = node_names[:200]
    summary["nodeCount"] = len(node_names)
    return summary


def collect_likely_node_names(member: Any) -> list[str]:
    names: list[str] = []
    queue = [member]
    while queue:
        value = queue.pop(0)
        if not isinstance(value, list):
            continue
        if len(value) >= 2 and isinstance(value[1], str) and value[1] and value[1] not in names:
            names.append(value[1])
        queue.extend(child for child in value if isinstance(child, list))
    return names


def build_version_map(config: dict[str, Any], kind: str) -> dict[str, str]:
    versions = config.get("versions") if isinstance(config.get("versions"), dict) else {}
    source = versions.get(kind) if isinstance(versions.get(kind), list) else []
    uuids = config.get("uuids") if isinstance(config.get("uuids"), list) else []
    result = {}
    for index in range(0, len(source), 2):
        key = source[index]
        version = source[index + 1] if index + 1 < len(source) else ""
        compact_uuid = uuids[key] if isinstance(key, int) and key < len(uuids) else key
        uuid = decode_cocos_uuid(compact_uuid)
        if uuid and version:
            result[uuid] = str(version)
    return result


def find_pack_for_uuid(config: dict[str, Any], uuid_index: int | None) -> dict[str, Any] | None:
    if uuid_index is None:
        return None
    packs = config.get("packs") if isinstance(config.get("packs"), dict) else {}
    uuids = config.get("uuids") if isinstance(config.get("uuids"), list) else []
    for pack_key, members in packs.items():
        if not isinstance(members, list):
            continue
        normalized_members = [int(member) if str(member).isdigit() else member for member in members]
        if uuid_index not in normalized_members:
            continue
        pack_uuid = decode_cocos_uuid(pack_key)
        if not pack_uuid and pack_key in uuids:
            pack_uuid = decode_cocos_uuid(uuids[uuids.index(pack_key)])
        return {"key": str(pack_key), "uuid": pack_uuid or str(pack_key), "memberIndex": normalized_members.index(uuid_index)}
    return None


async def resolve_native_image_file(
    root: str,
    bundle_name: str,
    config: dict[str, Any],
    uuid: str,
    version: str,
    asset_path: str,
    client: FetchClient,
) -> dict[str, Any] | None:
    for extension in preferred_image_extensions(asset_path):
        filename = f"{sanitize_file_name((asset_path or uuid).split('/')[-1])}{extension}"
        url = build_native_url(root, bundle_name, config, uuid, version, extension)
        probe = await client.probe(url)
        if probe.exists:
            return {"extension": extension.lstrip("."), "filename": filename, "url": url, "size": probe.size}
    return None


def preferred_image_extensions(asset_path: str) -> list[str]:
    defaults = [".png", ".jpg", ".jpeg", ".webp"]
    ext = extension_from_name(asset_path)
    if not ext:
        return defaults
    preferred = f".{ext}"
    return [preferred, *[item for item in defaults if item != preferred]]


def build_import_url(root: str, bundle_name: str, config: dict[str, Any], uuid: str, version: str) -> str:
    import_base = config.get("importBase") or "import"
    return build_bundle_file_url(root, bundle_name, config, import_base, uuid, version, ".json")


def build_native_url(root: str, bundle_name: str, config: dict[str, Any], uuid: str, version: str, extension: str) -> str:
    native_base = config.get("nativeBase") or "native"
    return build_bundle_file_url(root, bundle_name, config, native_base, uuid, version, extension)


def build_bundle_file_url(root: str, bundle_name: str, config: dict[str, Any], base: str, uuid: str, version: str, extension: str) -> str:
    encoded_bundle = quote(bundle_name, safe="")
    standard = f"assets/{encoded_bundle}/"
    if root.rstrip("/").endswith(f"/{bundle_name}") or f"/{standard.rstrip('/')}" in root:
        return urljoin(root, f"{base}/{uuid[:2]}/{uuid}.{version}{extension}")
    return urljoin(root, f"{standard}{base}/{uuid[:2]}/{uuid}.{version}{extension}")


def decode_cocos_uuid(value: Any) -> str:
    text = str(value or "")
    if "@" in text:
        text = text.split("@", 1)[0]
    if len(text) != 22:
        return text
    hex_chars = "0123456789abcdef"
    template = ["", "", "", "", "", "", "", "", "-", "", "", "", "", "-", "", "", "", "", "-", "", "", "", "", "-", "", "", "", "", "", "", "", "", "", "", "", ""]
    indices = [index for index, char in enumerate(template) if char != "-"]
    template[0] = text[0]
    template[1] = text[1]
    target = 2
    for source in range(2, 22, 2):
        left = COCOS_BASE64_VALUES.get(ord(text[source]))
        right = COCOS_BASE64_VALUES.get(ord(text[source + 1]))
        if left is None or right is None:
            return text
        template[indices[target]] = hex_chars[left >> 2]
        target += 1
        template[indices[target]] = hex_chars[((left & 3) << 2) | (right >> 4)]
        target += 1
        template[indices[target]] = hex_chars[right & 15]
        target += 1
    return "".join(template)


def extract_skeleton_data(import_json: Any, pack_member_index: int | None = None) -> dict[str, Any]:
    row = find_skeleton_data_row(import_json, pack_member_index)
    if not row:
        raise RuntimeError("不是可识别的 sp.SkeletonData import JSON")
    return {
        "name": row[1] or "spine",
        "atlasText": str(row[2] or "").lstrip(),
        "textureNames": [str(name or "") for name in row[3] if name] if isinstance(row[3], list) else [],
        "skeletonJson": row[4],
        "textureRefs": row[5] if len(row) > 5 and isinstance(row[5], list) else [],
    }


def find_skeleton_data_row(import_json: Any, pack_member_index: int | None = None) -> list[Any] | None:
    if pack_member_index is not None:
        try:
            packed = import_json[5][pack_member_index]
            queue = [packed]
            while queue:
                value = queue.pop(0)
                if is_skeleton_data_row(value):
                    return value
                if isinstance(value, list):
                    queue.extend(child for child in value if isinstance(child, list))
        except Exception:
            pass

    try:
        preferred = import_json[5][0]
        if is_skeleton_data_row(preferred):
            return preferred
    except Exception:
        pass
    queue = list(import_json) if isinstance(import_json, list) else []
    while queue:
        value = queue.pop(0)
        if is_skeleton_data_row(value):
            return value
        if isinstance(value, list):
            queue.extend(child for child in value if isinstance(child, list))
    return None


def is_skeleton_data_row(value: Any) -> bool:
    return isinstance(value, list) and len(value) > 4 and isinstance(value[2], str) and isinstance(value[4], dict)


def resolve_texture_files(
    root: str,
    bundle_name: str,
    config: dict[str, Any],
    native_versions: dict[str, str],
    import_json: Any,
    extracted: dict[str, Any],
    skeleton_path: str = "",
) -> dict[str, list[dict[str, Any]]]:
    deps = import_json[1] if isinstance(import_json, list) and len(import_json) > 1 and isinstance(import_json[1], list) else []
    texture_names = extracted.get("textureNames") or []
    refs = extracted.get("textureRefs") or list(range(len(texture_names)))
    path_texture_uuids = find_same_path_uuids(config, skeleton_path, "cc.Texture2D")
    files = []
    failures = []
    for index, raw_ref in enumerate(refs):
        compact_uuid = deps[raw_ref] if isinstance(raw_ref, int) and raw_ref < len(deps) else raw_ref
        uuid = decode_cocos_uuid(compact_uuid)
        filename = sanitize_file_name(texture_names[index] if index < len(texture_names) else f"{extracted.get('name')}_{index + 1}.png")
        final_name = filename if extension_from_name(filename) else f"{filename}.png"
        if (not uuid or not native_versions.get(uuid)) and index < len(path_texture_uuids):
            uuid = path_texture_uuids[index]
        if not uuid:
            failures.append({"stage": "texture", "error": f"缺少纹理 UUID: {final_name}"})
            continue
        version = native_versions.get(uuid)
        if not version:
            failures.append({"stage": "texture", "uuid": uuid, "error": f"缺少 native version: {final_name}"})
            continue
        files.append(
            {
                "filename": final_name,
                "sourceName": texture_names[index] if index < len(texture_names) else final_name,
                "uuid": uuid,
                "url": build_native_url(root, bundle_name, config, uuid, version, ".png"),
            }
        )
    return {"files": files, "failures": failures}


def find_same_path_uuids(config: dict[str, Any], asset_path: str, type_name: str) -> list[str]:
    paths = config.get("paths") if isinstance(config.get("paths"), dict) else {}
    types = config.get("types") if isinstance(config.get("types"), list) else []
    uuids = config.get("uuids") if isinstance(config.get("uuids"), list) else []
    result: list[str] = []
    for raw_key, value in paths.items():
        if not isinstance(value, list) or not value or value[0] != asset_path:
            continue
        type_index = value[1] if len(value) > 1 else None
        current_type = types[type_index] if isinstance(type_index, int) and type_index < len(types) else type_index
        if current_type != type_name:
            continue
        compact_uuid = uuids[int(raw_key)] if str(raw_key).isdigit() and int(raw_key) < len(uuids) else raw_key
        uuid = decode_cocos_uuid(compact_uuid)
        if uuid and uuid not in result:
            result.append(uuid)
    return result


def resolve_raw_atlas_files(
    root: str,
    bundle_name: str,
    config: dict[str, Any],
    native_versions: dict[str, str],
    import_json: Any,
    extracted: dict[str, Any],
    skeleton_path: str,
) -> dict[str, list[dict[str, Any]]]:
    deps = import_json[1] if isinstance(import_json, list) and len(import_json) > 1 and isinstance(import_json[1], list) else []
    files = []
    failures: list[dict[str, Any]] = []
    seen = set()
    for uuid in find_same_path_uuids(config, skeleton_path, "cc.Asset"):
        version = native_versions.get(uuid)
        if not uuid or not version or uuid in seen:
            continue
        seen.add(uuid)
        files.append({"filename": f"{uuid}.{version}.atlas", "uuid": uuid, "url": build_native_url(root, bundle_name, config, uuid, version, ".atlas")})
    if files:
        return {"files": files, "failures": failures}

    texture_ref_indexes = {ref for ref in extracted.get("textureRefs") or [] if isinstance(ref, int)}
    for index, compact in enumerate(deps):
        if index in texture_ref_indexes:
            continue
        uuid = decode_cocos_uuid(compact)
        version = native_versions.get(uuid)
        if not uuid or not version or uuid in seen:
            continue
        seen.add(uuid)
        files.append({"filename": f"{uuid}.{version}.atlas", "uuid": uuid, "url": build_native_url(root, bundle_name, config, uuid, version, ".atlas")})

    paths = config.get("paths") if isinstance(config.get("paths"), dict) else {}
    types = config.get("types") if isinstance(config.get("types"), list) else []
    uuids = config.get("uuids") if isinstance(config.get("uuids"), list) else []
    for raw_key, value in paths.items():
        if not isinstance(value, list) or not value or value[0] != skeleton_path:
            continue
        type_index = value[1] if len(value) > 1 else None
        type_name = types[type_index] if isinstance(type_index, int) and type_index < len(types) else type_index
        if type_name != "cc.Asset":
            continue
        compact_uuid = uuids[int(raw_key)] if str(raw_key).isdigit() and int(raw_key) < len(uuids) else raw_key
        uuid = decode_cocos_uuid(compact_uuid)
        version = native_versions.get(uuid)
        if not uuid or not version or uuid in seen:
            continue
        seen.add(uuid)
        files.append({"filename": f"{uuid}.{version}.atlas", "uuid": uuid, "url": build_native_url(root, bundle_name, config, uuid, version, ".atlas")})
    return {"files": files, "failures": failures}


def normalize_atlas_text(spine: dict[str, Any]) -> str:
    text = str(spine.get("atlasText") or "")
    for texture in spine.get("textureFiles") or []:
        source_name = texture.get("sourceName") or texture.get("filename")
        filename = texture.get("filename") or source_name
        if source_name and filename and source_name != filename:
            text = text.replace(source_name, filename)
    return text if text.endswith("\n") else f"{text}\n"


def spine_selection_id(spine: dict[str, Any]) -> str:
    return f"{spine.get('bundle') or 'bundle'}\n{spine.get('uuid') or spine.get('importUrl') or spine.get('path') or spine.get('name') or 'spine'}"
