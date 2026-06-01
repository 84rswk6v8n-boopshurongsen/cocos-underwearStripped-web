#!/usr/bin/env python3
from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
import time
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from python_capture.browser_scan import manual_level_capture_page, scan_page
from python_capture.cocos_parser import CocosScanResult, normalize_atlas_text, scan_cocos
from python_capture.downloader import FetchClient, run_limited
from python_capture.layout_extractor import extract_layout_reports
from python_capture.paths import (
    append_hash_to_file_name,
    build_download_path,
    candidate_size,
    classify_scanned_resource,
    extension_from_name,
    file_name_from_url,
    normalize_http_url,
    sanitize_segment,
    short_hash,
    spine_base_path,
)


class SingleLineProgress:
    def __init__(self, label: str, min_interval: float = 0.2) -> None:
        self.label = label
        self.min_interval = min_interval
        self.last_render = 0.0
        self.last_length = 0

    def update(self, message: str, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self.last_render < self.min_interval:
            return
        self.last_render = now
        text = f"{self.label}: {message}"
        padding = " " * max(0, self.last_length - len(text))
        sys.stdout.write(f"\r{text}{padding}")
        sys.stdout.flush()
        self.last_length = len(text)

    def finish(self, message: str) -> None:
        self.update(message, force=True)
        sys.stdout.write("\n")
        sys.stdout.flush()
        self.last_length = 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="扫描网页资源、Cocos 图片和 Spine，并按插件一致的目录结构保存。")
    parser.add_argument("url", nargs="?", help="目标网页 URL，例如 https://example.com/game/index.html")
    parser.add_argument("--out", default="web-capture", help="输出根目录，默认 web-capture")
    parser.add_argument("--scan-concurrency", type=int, default=6, help="Cocos config 扫描并发，默认 6")
    parser.add_argument("--download-concurrency", type=int, default=3, help="文件保存并发，默认 3")
    parser.add_argument("--timeout", type=int, default=30, help="网络超时时间秒数，默认 30")
    parser.add_argument("--headless", action=argparse.BooleanOptionalAction, default=False, help="是否无头运行 Chromium")
    parser.add_argument("--profile-dir", default=".browser-profile", help="Playwright 持久浏览器用户数据目录；传空字符串则禁用")
    parser.add_argument("--wait-ms", type=int, default=3000, help="页面加载后额外等待毫秒数，默认 3000")
    parser.add_argument("--only", choices=["resources", "cocos", "spine", "all"], default="all", help="保存范围")
    parser.add_argument("--resume", action="store_true", help="保留参数兼容；当前实现通过已存在文件大小匹配自动跳过")
    parser.add_argument("--level-capture", action="store_true", help="手动关卡抓取：清缓存后打开页面，只记录你进入关卡期间新加载的资源")
    parser.add_argument("--zip-output", default="", help="把本次输出目录打成一个 zip 文件，例如 level1.zip")
    parser.add_argument("--clean-out", action="store_true", help="运行前清空 --out 指定目录，适合每个关卡单独打包")
    parser.add_argument("--flat", action="store_true", help="把资源都保存到 --out 根目录，不按域名/路径/类型分类")
    parser.add_argument("--cocos-names", action="store_true", help="按 Cocos config 里的资源路径还原图片文件名")
    parser.add_argument("--extract-layout", action="store_true", help="从已保存的 Cocos prefab/JS 中提取场景结构和逻辑线索报告")
    return parser.parse_args()


async def main() -> int:
    args = parse_args()
    out_root = Path(args.out).resolve()
    if args.extract_layout and not args.url:
        json_path, md_path, report = extract_layout_reports(out_root)
        print(
            "布局提取完成："
            f"Prefab {report.get('summary', {}).get('prefabCount', 0)} 个，"
            f"节点 {report.get('summary', {}).get('nodeCount', 0)} 个，"
            f"交互线索 {report.get('summary', {}).get('interactionCount', 0)} 个，"
            f"JS 命中 {report.get('summary', {}).get('jsHintCount', 0)} 个。"
        )
        print(f"布局 JSON：{json_path}")
        print(f"布局 Markdown：{md_path}")
        return 0

    if not args.url:
        print("缺少 URL。若只想分析已有输出目录，请使用：--extract-layout --out <目录>")
        return 2

    parsed = urlparse(args.url)
    if parsed.scheme not in {"http", "https"}:
        print("只能扫描 http 或 https URL。")
        return 2

    profile_dir = Path(args.profile_dir).resolve() if args.profile_dir else None
    if args.clean_out and out_root.exists():
        shutil.rmtree(out_root)

    print(f"打开页面：{args.url}")
    if args.level_capture:
        scan = await manual_level_capture_page(args.url, profile_dir, args.headless, args.wait_ms, args.timeout)
    else:
        scan = await scan_page(args.url, profile_dir, args.headless, args.wait_ms, args.timeout)
    host = urlparse(scan.final_url).hostname or parsed.hostname or "captured-site"
    print(f"页面扫描完成：发现 {len(scan.candidates)} 个候选资源。")
    runtime_layout = scan.runtime_layout or {}
    if runtime_layout.get("available"):
        print(
            "运行时场景："
            f"{runtime_layout.get('sceneName') or 'Scene'} · "
            f"{runtime_layout.get('engineVersion') or runtime_layout.get('engineMajor') or 'unknown'} · "
            f"节点 {len(runtime_layout.get('nodes') or [])} 个，"
            f"交互 {len(runtime_layout.get('interactions') or [])} 个。"
        )
    elif runtime_layout:
        warnings = runtime_layout.get("warnings") or []
        print(f"运行时场景：未采集到可用节点树。{warnings[0] if warnings else ''}")

    report: dict[str, Any] = {
        "url": args.url,
        "finalUrl": scan.final_url,
        "host": host,
        "resources": [],
        "cocos": {"runtimeLayout": runtime_layout},
        "saved": {"files": 0, "skipped": 0, "bytes": 0},
        "failures": [],
    }

    async with FetchClient(scan.cookies, scan.user_agent, args.timeout) as client:
        resources = []
        if args.only in {"resources", "all"}:
            resources = await build_resource_items(scan.candidates, host, client)
            print(f"普通资源：可保存 {len(resources)} 个。")
            report["resources"] = resources

        cocos = CocosScanResult()
        if args.only in {"cocos", "spine", "all"}:
            scan_progress = SingleLineProgress("Cocos映射")
            cocos = await scan_cocos(
                scan.final_url,
                scan.candidates,
                scan.runtime_info,
                client,
                args.scan_concurrency,
                include_spine=args.only in {"spine", "all"},
                include_images=args.only in {"cocos", "all"},
                progress=lambda state: scan_progress.update(
                    (
                        f"config {state['processed']}/{state['total']} · "
                        f"已载入 {state['configsLoaded']} · 404 {state['configsSkipped404']} · "
                        f"图片 {state['images']} · Spine {state['spines']} · 资产 {state['assets']} · "
                        f"提示/失败 {state['failures']} · {state.get('bundle') or state['stage']}"
                    )
                ),
            )
            scan_progress.finish(cocos_summary_message(cocos, args.level_capture))
            report["cocos"] = {
                "root": cocos.root,
                "settingsUrl": cocos.settings_url,
                "diagnostics": cocos.diagnostics,
                "images": cocos.images,
                "spines": compact_spines_for_report(cocos.spines),
                "assets": compact_assets_for_report(cocos.assets),
                "failures": cocos.failures,
                "runtimeLayout": runtime_layout,
            }
            report["failures"].extend(cocos.failures)
            if args.level_capture and not cocos.diagnostics.get("configCandidates"):
                print("提示：本次关卡记录没有捕获到 Cocos config，只能保存网络缓存资源，无法按映射表重建 Spine。")

        if args.cocos_names and cocos.images:
            renamed = apply_cocos_names_to_resources(resources, cocos.images, host)
            print(f"Cocos命名：普通资源命中 {renamed} 个，额外可命名图片 {count_new_cocos_images(resources, cocos.images)} 张。")

        units = []
        units.extend({"kind": "resource", "item": item} for item in resources)
        used_resource_paths = {str(item.get("filename") or "") for item in resources}
        used_resource_urls = {normalize_http_url(str(item.get("url") or "")) for item in resources}
        if args.only in {"cocos", "all"}:
            units.extend(
                {"kind": "cocos-image", "item": image_to_resource(image, host, used_resource_paths, args.cocos_names)}
                for image in cocos.images
                if normalize_http_url(str(image.get("url") or "")) not in used_resource_urls
            )
        if args.only in {"spine", "all"}:
            units.extend({"kind": "spine", "spine": spine} for spine in cocos.spines)
        if args.flat:
            apply_flat_paths(units)

        download_progress = SingleLineProgress("下载保存")
        download_progress.update(f"准备保存 {len(units)} 项 · 下载并发 {args.download_concurrency}", force=True)
        save_stats = {"files": 0, "skipped": 0, "bytes": 0}
        completed_units = 0

        async def save_unit(unit: dict[str, Any]) -> None:
            nonlocal completed_units
            try:
                if unit["kind"] == "spine":
                    stats = await save_spine(unit["spine"], out_root, host, client, args.flat)
                else:
                    stats = await save_resource(unit["item"], out_root, client)
                save_stats["files"] += stats["files"]
                save_stats["skipped"] += stats["skipped"]
                save_stats["bytes"] += stats["bytes"]
            except Exception as exc:
                subject = unit.get("item") or unit.get("spine") or {}
                report["failures"].append({"stage": "save", "url": subject.get("url") or subject.get("importUrl") or "", "error": str(exc)})
            finally:
                completed_units += 1
                download_progress.update(
                    (
                        f"项 {completed_units}/{len(units)} · "
                        f"保存文件 {save_stats['files']} · 跳过 {save_stats['skipped']} · "
                        f"处理 {format_bytes(save_stats['bytes'])} · 失败/提示 {len(report['failures'])}"
                    )
                )

        await run_limited(units, args.download_concurrency, save_unit)
        download_progress.finish(
            (
                f"完成 · 项 {completed_units}/{len(units)} · 保存文件 {save_stats['files']} · "
                f"跳过 {save_stats['skipped']} · 处理 {format_bytes(save_stats['bytes'])} · "
                f"失败/提示 {len(report['failures'])}"
            )
        )
        report["saved"] = save_stats

    asset_report_path = write_cocos_asset_outputs(out_root, cocos)
    if asset_report_path:
        print(f"Cocos资源报告：{asset_report_path}")

    report_path = out_root / "capture-report.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(
        "完成："
        f"保存文件 {save_stats['files']} 个，跳过已存在 {save_stats['skipped']} 个，"
        f"处理 {format_bytes(save_stats['bytes'])}，失败/提示 {len(report['failures'])} 个。"
    )
    print(f"报告：{report_path}")
    if args.extract_layout:
        json_path, md_path, layout_report = extract_layout_reports(out_root)
        print(
            "布局提取："
            f"Prefab {layout_report.get('summary', {}).get('prefabCount', 0)} 个，"
            f"节点 {layout_report.get('summary', {}).get('nodeCount', 0)} 个，"
            f"交互线索 {layout_report.get('summary', {}).get('interactionCount', 0)} 个，"
            f"JS 命中 {layout_report.get('summary', {}).get('jsHintCount', 0)} 个。"
        )
        print(f"布局 JSON：{json_path}")
        print(f"布局 Markdown：{md_path}")
    if args.zip_output:
        zip_path = Path(args.zip_output).resolve()
        zip_directory(out_root, zip_path)
        print(f"ZIP：{zip_path}")
    return 0


async def build_resource_items(candidates: list[dict[str, Any]], host: str, client: FetchClient) -> list[dict[str, Any]]:
    items = []
    used_paths: set[str] = set()
    seen_urls: set[str] = set()
    for candidate in candidates:
        url = candidate.get("url")
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        resource = classify_scanned_resource(candidate, url)
        if not resource.accepted:
            continue
        size = candidate_size(candidate)
        content_type = resource.content_type
        if not size:
            probe = await client.probe(url)
            if not probe.exists:
                continue
            size = probe.size
            content_type = content_type or probe.content_type
        filename = build_download_path(url, host, resource, used_paths)
        items.append(
            {
                "id": url,
                "url": url,
                "filename": filename,
                "folder": resource.folder,
                "type": resource.request_type,
                "contentType": content_type,
                "size": size,
            }
        )
    return items


def image_to_resource(image: dict[str, Any], host: str, used_paths: set[str], cocos_names: bool = False) -> dict[str, Any]:
    resource = classify_scanned_resource({"source": "img"}, image.get("url") or "")
    filename = (
        build_cocos_named_path(host, image, used_paths)
        if cocos_names
        else build_download_path(image.get("url") or "", host, resource, used_paths)
    )
    flat_name = cocos_flat_name(image) if cocos_names else ""
    return {
        "id": image.get("url"),
        "url": image.get("url"),
        "filename": filename,
        "_flatPreferredName": flat_name,
        "folder": "images",
        "type": "image",
        "contentType": f"image/{image.get('extension') or 'png'}",
        "size": int(image.get("size") or 0),
        "cocosPath": image.get("path") or "",
        "cocosBundle": image.get("bundle") or "",
        "cocosNameRestored": bool(cocos_names and flat_name),
        "_preservePathOnFlat": bool(cocos_names and flat_name),
    }


async def save_resource(item: dict[str, Any], out_root: Path, client: FetchClient) -> dict[str, int]:
    relative = strip_top_output_dir(str(item["filename"]))
    path = out_root / relative
    result = await client.save_url_to_path(item["url"], path, int(item.get("size") or 0))
    return {"files": 1 if result.saved else 0, "skipped": 1 if result.skipped else 0, "bytes": result.bytes}


async def save_spine(spine: dict[str, Any], out_root: Path, host: str, client: FetchClient, flat: bool = False) -> dict[str, int]:
    stats = {"files": 0, "skipped": 0, "bytes": 0}
    base = str(spine.get("_flatBase") or ("spine" if flat else strip_top_output_dir(spine_base_path(host, spine))))
    spine_name = sanitize_segment(str(spine.get("name") or spine.get("path") or "spine"))

    async def save_text(relative: str, text: str) -> None:
        result = await client.save_text_to_path(text, out_root / relative)
        stats["files"] += 1 if result.saved else 0
        stats["skipped"] += 1 if result.skipped else 0
        stats["bytes"] += result.bytes

    async def save_remote(relative: str, url: str, expected: int = 0) -> None:
        result = await client.save_url_to_path(url, out_root / relative, expected)
        stats["files"] += 1 if result.saved else 0
        stats["skipped"] += 1 if result.skipped else 0
        stats["bytes"] += result.bytes

    json_path = str(spine.get("_flatName") or join_relative(base, f"{spine_name}.json"))
    atlas_path = str(spine.get("_flatAtlasName") or join_relative(base, f"{spine_name}.atlas"))
    raw_path = str(spine.get("_flatRawName") or join_relative(base, "_raw", file_name_from_url(spine.get("importUrl") or "") or f"{spine_name}.import.json"))

    await save_text(json_path, json.dumps(spine.get("skeletonJson") or {}, ensure_ascii=False, indent=2))
    await save_text(atlas_path, normalize_atlas_text(spine))
    await save_text(
        raw_path,
        json.dumps(spine.get("importJson") or {}, ensure_ascii=False, indent=2),
    )

    for texture in spine.get("textureFiles") or []:
        filename = sanitize_segment(str(texture.get("filename") or "texture.png"))
        texture_path = str(texture.get("_flatFilename") or join_relative(base, filename))
        await save_remote(texture_path, texture["url"], int(texture.get("size") or texture.get("contentLength") or 0))
        if not flat:
            await save_remote(
                join_relative(base, "_raw", file_name_from_url(texture.get("url") or "") or filename),
                texture["url"],
                int(texture.get("size") or texture.get("contentLength") or 0),
            )

    for atlas in spine.get("rawAtlasFiles") or []:
        filename = file_name_from_url(atlas.get("url") or "") or sanitize_segment(str(atlas.get("filename") or "raw.atlas"))
        relative = str(atlas.get("_flatFilename") or join_relative(base, "_raw", filename))
        await save_remote(relative, atlas["url"], int(atlas.get("size") or atlas.get("contentLength") or 0))
    return stats


def join_relative(*parts: str) -> str:
    return "/".join(str(part).strip("/") for part in parts if str(part).strip("/"))


def apply_flat_paths(units: list[dict[str, Any]]) -> None:
    used_root: set[str] = set()
    used_spine_dirs: set[str] = set()
    for unit in units:
        if unit["kind"] == "spine":
            spine = unit["spine"]
            spine_name = sanitize_segment(str(spine.get("name") or spine.get("path") or "spine"))
            spine_dir = unique_flat_label(spine_name, spine.get("importUrl") or spine_name, used_spine_dirs)
            spine_base = join_relative("spine", spine_dir)
            spine["_flatBase"] = spine_base
            spine["_flatName"] = join_relative(spine_base, f"{spine_dir}.json")
            spine["_flatAtlasName"] = join_relative(spine_base, f"{spine_dir}.atlas")
            spine["_flatRawName"] = join_relative(spine_base, "_raw", f"{spine_dir}.import.json")
            used_spine_files = {f"{spine_dir}.json", f"{spine_dir}.atlas", f"{spine_dir}.import.json"}
            for texture in spine.get("textureFiles") or []:
                texture["filename"] = unique_flat_name(
                    str(texture.get("filename") or file_name_from_url(texture.get("url") or "") or "texture.png"),
                    str(texture.get("url") or ""),
                    used_spine_files,
                )
                texture["_flatFilename"] = join_relative(spine_base, texture["filename"])
            for atlas in spine.get("rawAtlasFiles") or []:
                atlas["filename"] = unique_flat_name(
                    str(atlas.get("filename") or file_name_from_url(atlas.get("url") or "") or "raw.atlas"),
                    str(atlas.get("url") or ""),
                    used_spine_files,
                )
                atlas["_flatFilename"] = join_relative(spine_base, "_raw", atlas["filename"])
            continue

        item = unit["item"]
        if item.get("_preservePathOnFlat") or item.get("cocosNameRestored"):
            item["filename"] = strip_capture_host_prefix(str(item.get("filename") or ""))
            continue
        raw_name = str(item.get("_flatPreferredName") or "") or file_name_from_url(str(item.get("url") or "")) or "resource"
        item["filename"] = unique_flat_name(raw_name, str(item.get("url") or ""), used_root)


def flat_stem(name: str) -> str:
    clean = sanitize_segment(name)
    extension = extension_from_name(clean)
    if not extension:
        return clean
    return clean[: -(len(extension) + 1)]


def unique_flat_label(name: str, identity: str, used: set[str]) -> str:
    clean = flat_stem(name)
    if clean not in used:
        used.add(clean)
        return clean
    hashed = f"{clean}-{short_hash(identity or clean)}"
    while hashed in used:
        hashed = f"{clean}-{short_hash(f'{identity}{len(used)}')}"
    used.add(hashed)
    return hashed


def unique_flat_name(name: str, identity: str, used: set[str]) -> str:
    clean = sanitize_segment(name)
    if not extension_from_name(clean):
        ext = extension_from_name(identity)
        if ext:
            clean = f"{clean}.{ext}"
    if clean not in used:
        used.add(clean)
        return clean
    hashed = append_hash_to_file_name(clean, short_hash(identity or clean))
    while hashed in used:
        hashed = append_hash_to_file_name(clean, short_hash(f"{identity}{len(used)}"))
    used.add(hashed)
    return hashed


def apply_cocos_names_to_resources(resources: list[dict[str, Any]], images: list[dict[str, Any]], host: str) -> int:
    image_by_url = {normalize_http_url(str(image.get("url") or "")): image for image in images if image.get("url")}
    used_paths = {str(item.get("filename") or "") for item in resources}
    renamed = 0
    for item in resources:
        image = image_by_url.get(normalize_http_url(str(item.get("url") or "")))
        if not image:
            continue
        item["filename"] = build_cocos_named_path(host, image, used_paths)
        item["_flatPreferredName"] = cocos_flat_name(image)
        item["cocosPath"] = image.get("path") or ""
        item["cocosBundle"] = image.get("bundle") or ""
        item["cocosNameRestored"] = True
        item["_preservePathOnFlat"] = True
        renamed += 1
    return renamed


def count_new_cocos_images(resources: list[dict[str, Any]], images: list[dict[str, Any]]) -> int:
    resource_urls = {normalize_http_url(str(item.get("url") or "")) for item in resources}
    return sum(1 for image in images if normalize_http_url(str(image.get("url") or "")) not in resource_urls)


def build_cocos_named_path(host: str, image: dict[str, Any], used_paths: set[str]) -> str:
    bundle = sanitize_segment(str(image.get("bundle") or "bundle"))
    parts = cocos_path_parts(image)
    path = join_relative("web-capture", sanitize_segment(host or "captured-site"), "_cocos", bundle, *parts)
    if path in used_paths:
        head, tail = path.rsplit("/", 1) if "/" in path else ("", path)
        path = join_relative(head, append_hash_to_file_name(tail, short_hash(str(image.get("url") or path))))
    used_paths.add(path)
    return path


def cocos_path_parts(image: dict[str, Any]) -> list[str]:
    asset_path = str(image.get("path") or "").strip("/")
    extension = str(image.get("extension") or extension_from_name(str(image.get("filename") or "")) or extension_from_name(str(image.get("url") or "")) or "png")
    parts = [sanitize_segment(part) for part in asset_path.split("/") if part]
    if not parts:
        parts = [sanitize_segment(str(image.get("filename") or image.get("uuid") or "image"))]
    if extension and extension_from_name(parts[-1]) != extension:
        parts[-1] = f"{parts[-1]}.{extension}"
    return parts


def cocos_flat_name(image: dict[str, Any]) -> str:
    parts = cocos_path_parts(image)
    return parts[-1] if parts else ""


def strip_top_output_dir(path: str) -> Path:
    parts = Path(path).parts
    if parts and parts[0] == "web-capture":
        return Path(*parts[1:])
    return Path(path)


def strip_capture_host_prefix(path: str) -> str:
    parts = Path(path).parts
    if len(parts) >= 3 and parts[0] == "web-capture":
        return str(Path(*parts[2:]))
    return path


def compact_spines_for_report(spines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "bundle": spine.get("bundle"),
            "path": spine.get("path"),
            "name": spine.get("name"),
            "uuid": spine.get("uuid"),
            "importUuid": spine.get("importUuid"),
            "importUrl": spine.get("importUrl"),
            "importDeps": spine.get("importDeps") or [],
            "importPack": spine.get("importPack"),
            "textureNames": spine.get("textureNames") or [],
            "textureRefs": spine.get("textureRefs") or [],
            "textureFiles": spine.get("textureFiles") or [],
            "rawAtlasFiles": spine.get("rawAtlasFiles") or [],
            "spineVersion": spine.get("spineVersion"),
            "failures": spine.get("failures") or [],
        }
        for spine in spines
    ]


def compact_assets_for_report(assets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "bundle": asset.get("bundle"),
            "path": asset.get("path"),
            "name": asset.get("name"),
            "typeName": asset.get("typeName"),
            "uuid": asset.get("uuid"),
            "importUuid": asset.get("importUuid"),
            "importUrl": asset.get("importUrl"),
            "importPack": asset.get("importPack"),
            "summary": asset.get("summary") or {},
        }
        for asset in assets
    ]


def write_cocos_asset_outputs(out_root: Path, cocos: CocosScanResult) -> Path | None:
    if not cocos.assets:
        return None
    report_assets = []
    used_paths: set[str] = set()
    for asset in cocos.assets:
        relative = asset_output_relative_path(asset, used_paths)
        output_path = out_root / relative
        data = asset.get("jsonData") if asset.get("typeName") == "cc.JsonAsset" and asset.get("jsonData") is not None else asset.get("importJson")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        report_assets.append({**compact_assets_for_report([asset])[0], "output": str(relative)})
    report = {
        "root": cocos.root,
        "settingsUrl": cocos.settings_url,
        "diagnostics": cocos.diagnostics,
        "assets": report_assets,
        "scenes": [asset for asset in report_assets if asset.get("typeName") in {"cc.SceneAsset", "cc.Scene"}],
        "prefabs": [asset for asset in report_assets if asset.get("typeName") == "cc.Prefab"],
        "jsonAssets": [asset for asset in report_assets if asset.get("typeName") == "cc.JsonAsset"],
    }
    report_path = out_root / "assets-report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report_path


def asset_output_relative_path(asset: dict[str, Any], used_paths: set[str]) -> Path:
    type_name = asset.get("typeName")
    if type_name == "cc.JsonAsset":
        folder = "json-assets"
    elif type_name == "cc.Prefab":
        folder = "prefabs"
    elif type_name in {"cc.SceneAsset", "cc.Scene"}:
        folder = "scenes"
    else:
        folder = "assets"
    bundle = sanitize_segment(str(asset.get("bundle") or "bundle"))
    path_parts = [sanitize_segment(part) for part in str(asset.get("path") or asset.get("name") or "asset").split("/") if part]
    if not path_parts:
        path_parts = [sanitize_segment(str(asset.get("uuid") or "asset"))]
    if extension_from_name(path_parts[-1]) != "json":
        path_parts[-1] = f"{path_parts[-1]}.json"
    relative = Path(folder, bundle, *path_parts)
    key = str(relative)
    if key in used_paths:
        relative = relative.with_name(append_hash_to_file_name(relative.name, short_hash(str(asset.get("uuid") or key))))
    used_paths.add(str(relative))
    return relative


def cocos_summary_message(cocos: CocosScanResult, level_capture: bool = False) -> str:
    diagnostics = cocos.diagnostics or {}
    config_candidates = int(diagnostics.get("configCandidates") or 0)
    configs_loaded = int(diagnostics.get("configsLoaded") or 0)
    rebuilt = sum(
        1
        for spine in cocos.spines
        if spine.get("skeletonJson") and spine.get("atlasText") and len(spine.get("textureFiles") or []) > 0
    )
    texture_count = sum(len(spine.get("textureFiles") or []) for spine in cocos.spines)
    raw_atlas_count = sum(len(spine.get("rawAtlasFiles") or []) for spine in cocos.spines)
    if level_capture and not config_candidates:
        return f"完成 · 未捕获 config · 可重建 Spine 0 个 · Cocos图片 {len(cocos.images)} 张 · 提示/失败 {len(cocos.failures)} 个"
    return (
        f"完成 · config {configs_loaded}/{config_candidates} · "
        f"可重建 Spine {rebuilt}/{len(cocos.spines)} 个 · "
        f"Spine贴图 {texture_count} 张 · 原始atlas {raw_atlas_count} 个 · "
        f"Cocos图片 {len(cocos.images)} 张 · 资产 {len(cocos.assets)} 个 · 提示/失败 {len(cocos.failures)} 个"
    )


def format_bytes(value: int) -> str:
    units = ["B", "KB", "MB", "GB"]
    number = float(value or 0)
    for unit in units:
        if number < 1024 or unit == units[-1]:
            return f"{number:.1f} {unit}" if unit != "B" else f"{int(number)} B"
        number /= 1024
    return f"{int(value)} B"


def zip_directory(source_dir: Path, zip_path: Path) -> None:
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    if zip_path.exists():
        zip_path.unlink()
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(source_dir.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(source_dir))


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
