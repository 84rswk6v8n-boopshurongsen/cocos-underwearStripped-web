from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .cocos_parser import decode_cocos_uuid


SUSPICIOUS_NAME_RE = re.compile(r"(click|btn|button|answer|anser|drag|touch|door|lock|key|tap|close|open)", re.I)
IDENTIFIER_RE = re.compile(r"^[A-Za-z_$][\w$]{1,80}$")
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


@dataclass
class PrefabContext:
    deps: list[Any] = field(default_factory=list)
    keys: list[str] = field(default_factory=list)
    types: list[Any] = field(default_factory=list)
    templates: list[Any] = field(default_factory=list)
    import_json: Any = None
    pack_member_index: int | None = None


@dataclass
class NodeRecord:
    row: list[Any]
    row_index: int
    id: str
    name: str
    active: bool
    parent_index: int | None = None
    parent: str = ""
    path: str = ""
    children: list[str] = field(default_factory=list)
    position: dict[str, float] | None = None
    scale: dict[str, float] | None = None
    rotation: dict[str, float] | None = None
    quaternion: dict[str, float] | None = None
    size: dict[str, float] | None = None
    components: list[dict[str, Any]] = field(default_factory=list)
    hints: list[str] = field(default_factory=list)
    raw: Any = None


def extract_layout_reports(out_root: Path) -> tuple[Path, Path, dict[str, Any]]:
    out_root = out_root.resolve()
    assets_report = load_json_if_exists(out_root / "assets-report.json")
    capture_report = load_json_if_exists(out_root / "capture-report.json")
    import_files = index_import_json_files(out_root)
    asset_index = build_asset_index(out_root, assets_report, capture_report)
    prefab_meta = build_prefab_metadata(out_root, assets_report, import_files)

    offline_prefabs = []
    for prefab_path in sorted((out_root / "prefabs").rglob("*.json")):
        relative = prefab_path.relative_to(out_root).as_posix()
        context = prefab_meta.get(relative, PrefabContext())
        try:
            data = json.loads(prefab_path.read_text(encoding="utf-8"))
            offline_prefabs.append(parse_prefab_file(out_root, prefab_path, data, context, asset_index))
        except Exception as exc:
            offline_prefabs.append(
                {
                    "file": relative,
                    "name": prefab_path.stem,
                    "nodes": [],
                    "interactions": [],
                    "warnings": [f"parse failed: {exc}"],
                }
            )

    runtime_layout = runtime_layout_from_capture(capture_report)
    runtime_prefabs = runtime_prefabs_from_layout(runtime_layout)
    prefabs = runtime_prefabs or offline_prefabs
    layout_source = "runtime" if runtime_prefabs else "offline-prefab"
    js_hints = collect_js_hints(out_root, dedupe_prefab_sources([*prefabs, *offline_prefabs]))
    engine_guess = infer_engine_version(out_root, dedupe_prefab_sources([*prefabs, *offline_prefabs]))
    engine_guess = apply_runtime_engine_guess(engine_guess, runtime_layout)
    report = {
        "root": str(out_root),
        "layoutSource": layout_source,
        "runtimeAvailable": bool(runtime_prefabs),
        "runtimeLayout": runtime_layout,
        "engineGuess": engine_guess,
        "prefabs": prefabs,
        "offlinePrefabs": offline_prefabs if runtime_prefabs else [],
        "jsHints": js_hints,
        "summary": {
            "prefabCount": len(prefabs),
            "offlinePrefabCount": len(offline_prefabs),
            "nodeCount": sum(len(item.get("nodes") or []) for item in prefabs),
            "interactionCount": sum(len(item.get("interactions") or []) for item in prefabs),
            "jsHintCount": len(js_hints),
        },
    }

    json_path = out_root / "layout-report.json"
    md_path = out_root / "layout-report.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(render_markdown(report), encoding="utf-8")
    return json_path, md_path, report


def infer_engine_version(out_root: Path, prefabs: list[dict[str, Any]]) -> dict[str, Any]:
    evidence: list[str] = []
    scores = {"2.x": 0, "3.x": 0}

    def add(version: str, item: str, weight: int = 1) -> None:
        scores[version] += weight
        if item not in evidence:
            evidence.append(item)

    js_text = read_limited_texts(sorted(out_root.rglob("*.js")), max_files=24, max_chars_per_file=250_000)
    json_text = read_limited_texts(
        [
            *(sorted((out_root / "prefabs").rglob("*.json")) if (out_root / "prefabs").exists() else []),
            *(sorted(out_root.glob("config*.json"))),
        ],
        max_files=32,
        max_chars_per_file=160_000,
    )
    combined = f"{js_text}\n{json_text}"

    if "window.__require" in combined:
        add("2.x", "window.__require module wrapper", 3)
    if "cc._RF.push" in combined:
        add("2.x", "cc._RF.push script metadata", 3)
    if "cc._decorator" in combined:
        add("2.x", "cc._decorator namespace", 2)
    if "cc.Component" in combined:
        add("2.x", "cc.Component namespace usage", 1)
    if '"_contentSize"' in combined or "'_contentSize'" in combined:
        add("2.x", "serialized cc.Node._contentSize", 1)

    if "System.register" in combined:
        add("3.x", "System.register module wrapper", 3)
    if "cclegacy" in combined or "cclegacy._RF" in combined:
        add("3.x", "cclegacy runtime marker", 3)
    if "cclegacy._RF.push" in combined:
        add("3.x", "cclegacy._RF.push script metadata", 3)
    if '"cc.UITransform"' in combined or "'cc.UITransform'" in combined:
        add("3.x", "cc.UITransform component", 2)
    if re.search(r"\b_decorator\b", combined) and "cc._decorator" not in combined:
        add("3.x", "_decorator module symbol", 1)

    for prefab in prefabs:
        for node in prefab.get("nodes") or []:
            for component in node.get("components") or []:
                raw_type = str(component.get("rawType") or component.get("type") or "")
                if raw_type == "UITransform":
                    add("3.x", "parsed UITransform component", 2)
                if raw_type in {"Label", "Sprite", "Button"} and "cc._RF.push script metadata" in evidence:
                    add("2.x", "2.x script plus classic cc components", 1)

    if scores["2.x"] == scores["3.x"] == 0:
        major = "unknown"
        confidence = "low"
    elif scores["2.x"] >= scores["3.x"] + 3:
        major = "2.x"
        confidence = "high" if scores["2.x"] >= 6 else "medium"
    elif scores["3.x"] >= scores["2.x"] + 3:
        major = "3.x"
        confidence = "high" if scores["3.x"] >= 6 else "medium"
    else:
        major = "mixed/unknown"
        confidence = "low"

    return {
        "major": major,
        "confidence": confidence,
        "scores": scores,
        "evidence": evidence[:20],
    }


def read_limited_texts(paths: list[Path], max_files: int, max_chars_per_file: int) -> str:
    chunks = []
    for path in paths[:max_files]:
        if not path.is_file():
            continue
        try:
            chunks.append(path.read_text(encoding="utf-8", errors="ignore")[:max_chars_per_file])
        except Exception:
            continue
    return "\n".join(chunks)


def load_json_if_exists(path: Path) -> Any:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def runtime_layout_from_capture(capture_report: Any) -> dict[str, Any]:
    if not isinstance(capture_report, dict):
        return {}
    cocos = capture_report.get("cocos") if isinstance(capture_report.get("cocos"), dict) else {}
    layout = cocos.get("runtimeLayout") if isinstance(cocos, dict) else None
    return layout if isinstance(layout, dict) else {}


def runtime_prefabs_from_layout(runtime_layout: dict[str, Any]) -> list[dict[str, Any]]:
    if not runtime_layout or not runtime_layout.get("available"):
        return []
    nodes = [normalize_runtime_node(node) for node in runtime_layout.get("nodes") or [] if isinstance(node, dict)]
    interactions = [
        normalize_runtime_interaction(item)
        for item in runtime_layout.get("interactions") or []
        if isinstance(item, dict)
    ]
    return [
        {
            "file": "(runtime scene)",
            "source": "runtime",
            "name": runtime_layout.get("sceneName") or (nodes[0].get("name") if nodes else "Scene"),
            "engineVersion": runtime_layout.get("engineVersion") or "",
            "engineMajor": runtime_layout.get("engineMajor") or "unknown",
            "nodes": nodes,
            "interactions": dedupe_interactions(interactions),
            "warnings": list(runtime_layout.get("warnings") or []),
        }
    ]


def normalize_runtime_node(node: dict[str, Any]) -> dict[str, Any]:
    result = {
        "id": str(node.get("id") or node.get("uuid") or node.get("path") or ""),
        "uuid": node.get("uuid") or "",
        "name": str(node.get("name") or ""),
        "path": str(node.get("path") or node.get("name") or ""),
        "parent": str(node.get("parent") or ""),
        "parentId": node.get("parentId") or "",
        "children": list(node.get("children") or []),
        "active": bool(node.get("active", True)),
        "siblingIndex": node.get("siblingIndex"),
        "components": [normalize_runtime_component(component) for component in node.get("components") or [] if isinstance(component, dict)],
        "hints": list(node.get("hints") or []),
    }
    for key in ("position", "scale", "rotation", "euler", "quaternion", "worldPosition", "size", "anchor", "rawSummary"):
        if node.get(key) is not None:
            result[key] = node[key]
    return result


def normalize_runtime_component(component: dict[str, Any]) -> dict[str, Any]:
    result = dict(component)
    component_type = str(result.get("type") or result.get("rawType") or "Component")
    result["type"] = component_type
    if component_type == "Label" and not result.get("text"):
        properties = result.get("properties") if isinstance(result.get("properties"), dict) else {}
        if properties.get("string") is not None:
            result["text"] = str(properties.get("string"))
    if component_type == "Button" and result.get("events"):
        result["events"] = [
            normalize_runtime_button_event(event)
            for event in result.get("events") or []
            if isinstance(event, dict)
        ]
    return result


def normalize_runtime_button_event(event: dict[str, Any]) -> dict[str, Any]:
    args = event.get("args") if isinstance(event.get("args"), list) else []
    target = event.get("target")
    if isinstance(target, dict):
        target = target.get("path") or target.get("name") or target.get("uuid") or ""
    return {
        "method": event.get("method") or "",
        "args": args,
        "target": target or "unknown",
        "component": event.get("component") or "",
        "scriptName": event.get("scriptName") or "",
        "customEventData": event.get("customEventData") or "",
        "rawSummary": event.get("rawSummary"),
    }


def normalize_runtime_interaction(interaction: dict[str, Any]) -> dict[str, Any]:
    args = interaction.get("args") if isinstance(interaction.get("args"), list) else []
    target = interaction.get("target")
    if isinstance(target, dict):
        target = target.get("path") or target.get("name") or target.get("uuid") or ""
    result = {
        "node": interaction.get("node") or "",
        "path": interaction.get("path") or "",
        "type": interaction.get("type") or "event",
        "method": interaction.get("method") or "",
        "args": args,
        "target": target or "",
        "component": interaction.get("component") or "",
        "scriptName": interaction.get("scriptName") or "",
        "evidence": interaction.get("evidence") or "runtime",
    }
    if interaction.get("rawSummary") is not None:
        result["rawSummary"] = interaction.get("rawSummary")
    return result


def dedupe_prefab_sources(prefabs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen = set()
    result = []
    for prefab in prefabs:
        key = (prefab.get("source"), prefab.get("file"), prefab.get("name"))
        if key in seen:
            continue
        seen.add(key)
        result.append(prefab)
    return result


def apply_runtime_engine_guess(engine_guess: dict[str, Any], runtime_layout: dict[str, Any]) -> dict[str, Any]:
    major = str(runtime_layout.get("engineMajor") or "")
    version = str(runtime_layout.get("engineVersion") or "")
    if major not in {"2.x", "3.x"}:
        return engine_guess
    evidence = [f"runtime engine {version or major}"]
    evidence.extend(item for item in engine_guess.get("evidence") or [] if item not in evidence)
    scores = dict(engine_guess.get("scores") or {"2.x": 0, "3.x": 0})
    scores[major] = max(int(scores.get(major) or 0), 8)
    return {
        "major": major,
        "confidence": "high",
        "scores": scores,
        "evidence": evidence[:20],
    }


def index_import_json_files(out_root: Path) -> dict[str, Path]:
    result = {}
    for path in out_root.rglob("*.json"):
        if path.name in {"capture-report.json", "assets-report.json", "layout-report.json"}:
            continue
        result.setdefault(path.name, path)
    return result


def build_prefab_metadata(out_root: Path, assets_report: Any, import_files: dict[str, Path]) -> dict[str, PrefabContext]:
    result: dict[str, PrefabContext] = {}
    if not isinstance(assets_report, dict):
        return result
    for asset in assets_report.get("prefabs") or []:
        output = str(asset.get("output") or "")
        if not output:
            continue
        import_url = str(asset.get("importUrl") or "")
        import_name = import_url.rsplit("/", 1)[-1] if import_url else ""
        import_path = import_files.get(import_name)
        import_json = load_json_if_exists(import_path) if import_path else None
        context = context_from_import_json(import_json)
        pack = asset.get("importPack") if isinstance(asset.get("importPack"), dict) else None
        if pack and isinstance(pack.get("memberIndex"), int):
            context.pack_member_index = pack["memberIndex"]
        result[output] = context

        output_path = out_root / output
        if output_path.exists():
            result[output_path.relative_to(out_root).as_posix()] = context
    return result


def context_from_import_json(data: Any) -> PrefabContext:
    if is_full_import_wrapper(data):
        return PrefabContext(
            deps=data[1] if isinstance(data[1], list) else [],
            keys=[str(item) for item in data[2]] if isinstance(data[2], list) else [],
            types=data[3] if isinstance(data[3], list) else [],
            templates=data[4] if isinstance(data[4], list) else [],
            import_json=data,
        )
    return PrefabContext(import_json=data)


def is_full_import_wrapper(data: Any) -> bool:
    return (
        isinstance(data, list)
        and len(data) >= 6
        and isinstance(data[0], int)
        and isinstance(data[1], list)
        and isinstance(data[3], list)
        and isinstance(data[4], list)
    )


def parse_prefab_file(out_root: Path, path: Path, data: Any, context: PrefabContext, asset_index: dict[str, str]) -> dict[str, Any]:
    relative = path.relative_to(out_root).as_posix()
    local_context = context_from_import_json(data) if is_full_import_wrapper(data) else context
    rows = extract_node_source_rows(data, local_context)
    node_records = build_node_records(rows, local_context, asset_index)
    nodes = [node_to_report(node) for node in node_records]
    interactions = build_interactions(node_records)
    name = node_records[0].name if node_records else path.stem
    warnings = []
    if not rows:
        warnings.append("no recognizable node rows")
    if not local_context.types:
        warnings.append("type metadata unavailable; used heuristic parsing")
    return {
        "file": relative,
        "name": name,
        "nodes": nodes,
        "interactions": interactions,
        "warnings": warnings,
    }


def extract_node_source_rows(data: Any, context: PrefabContext) -> list[list[Any]]:
    if is_full_import_wrapper(data):
        payload = data[5]
        return collect_node_rows_from_payload(payload, context_from_import_json(data))
    if looks_like_packed_member(data):
        primary = data[0]
        return collect_node_rows_from_payload(primary, context)
    return collect_node_rows_from_payload(data, context)


def looks_like_packed_member(data: Any) -> bool:
    return isinstance(data, list) and bool(data) and isinstance(data[0], list) and any(isinstance(row, list) and len(row) >= 2 and isinstance(row[1], str) for row in data[0])


def collect_node_rows_from_payload(payload: Any, context: PrefabContext) -> list[list[Any]]:
    if isinstance(payload, list):
        top_rows = [item for item in payload if isinstance(item, list) and is_node_row(item, context, top_level=True)]
        if top_rows:
            return top_rows

    rows: list[list[Any]] = []
    seen: set[int] = set()

    def add_row(value: Any, top_level: bool = False) -> None:
        if not isinstance(value, list) or id(value) in seen:
            return
        if is_node_row(value, context, top_level):
            seen.add(id(value))
            rows.append(value)
            for child in value:
                if isinstance(child, list):
                    walk_nested(child)

    def walk_nested(value: Any) -> None:
        if not isinstance(value, list):
            return
        if is_node_row(value, context, False):
            add_row(value)
            return
        for child in value:
            if isinstance(child, list):
                walk_nested(child)

    if isinstance(payload, list):
        for item in payload:
            add_row(item, top_level=True)
    walk_nested(payload)
    return rows


def is_node_row(row: list[Any], context: PrefabContext, top_level: bool = False) -> bool:
    if len(row) < 2 or not isinstance(row[1], str):
        return False
    row_type = type_name_for_row(row, context)
    if row_type:
        if top_level and row_type == "cc.Prefab":
            return True
        return row_type == "cc.Node"
    if top_level:
        return True
    return bool(find_size(row) or find_trs(row) or find_prefab_info(row) or inferred_parent_index(row, 10_000) is not None)


def type_name_for_row(row: list[Any], context: PrefabContext) -> str:
    if not context.templates or not context.types or not isinstance(row[0], int):
        return ""
    template_index = row[0]
    if template_index < 0 or template_index >= len(context.templates):
        return ""
    template = context.templates[template_index]
    if not isinstance(template, list) or not template:
        return ""
    type_index = template[0]
    if not isinstance(type_index, int) or type_index < 0 or type_index >= len(context.types):
        return ""
    type_def = context.types[type_index]
    return str(type_def[0] if isinstance(type_def, list) and type_def else type_def)


def build_node_records(rows: list[list[Any]], context: PrefabContext, asset_index: dict[str, str]) -> list[NodeRecord]:
    records: list[NodeRecord] = []
    for index, row in enumerate(rows):
        active = inferred_active(row)
        parent_index = inferred_parent_index(row, len(rows))
        record = NodeRecord(
            row=row,
            row_index=index,
            id=str(index),
            name=str(row[1] or f"Node{index}"),
            active=active,
            parent_index=parent_index,
            position=None,
            scale=None,
            raw=compact_raw(row),
        )
        apply_transform_fields(record, row)
        record.components = extract_components_for_node(row, context, asset_index)
        apply_node_hints(record)
        records.append(record)

    attach_parent_paths(records)
    return records


def inferred_active(row: list[Any]) -> bool:
    for value in row[2:5]:
        if isinstance(value, bool):
            return value
    return True


def inferred_parent_index(row: list[Any], row_count: int) -> int | None:
    candidates = []
    if len(row) > 2 and isinstance(row[2], int) and not isinstance(row[2], bool):
        candidates.append(row[2])
    if len(row) > 3 and isinstance(row[2], bool) and isinstance(row[3], int) and not isinstance(row[3], bool):
        candidates.append(row[3])
    for candidate in candidates:
        if 0 <= candidate < row_count:
            return candidate
    return None


def apply_transform_fields(record: NodeRecord, row: list[Any]) -> None:
    size = find_size(row)
    trs = find_trs(row)
    euler = find_euler(row)
    if size:
        record.size = {"width": number(size[1]), "height": number(size[2])}
    if trs:
        record.position = {"x": number(trs[0]), "y": number(trs[1]), "z": number(trs[2])}
        if len(trs) >= 7:
            record.quaternion = {"x": number(trs[3]), "y": number(trs[4]), "z": number(trs[5]), "w": number(trs[6])}
            record.rotation = {"z": round(quaternion_to_z_degrees(number(trs[5]), number(trs[6])), 6)}
        if len(trs) >= 10:
            record.scale = {"x": number(trs[7]), "y": number(trs[8]), "z": number(trs[9])}
    if euler:
        record.rotation = {"z": number(euler[-1])}


def find_size(row: list[Any]) -> list[Any] | None:
    for value in row:
        if is_number_list(value, 3) and value[0] == 5:
            return value
    return None


def find_trs(row: list[Any]) -> list[Any] | None:
    for value in reversed(row):
        if is_number_list(value, 10):
            return value
        if is_number_list(value, 7):
            return value
    return None


def find_euler(row: list[Any]) -> list[Any] | None:
    for value in row:
        if is_number_list(value, 4) and value[0] in {-1, 0, 1} and abs(float(value[-1])) <= 360:
            return value
    return None


def find_prefab_info(row: list[Any]) -> list[Any] | None:
    for value in row:
        if isinstance(value, list) and len(value) >= 2 and value[0] == 0 and isinstance(value[1], str):
            return value
    return None


def is_number_list(value: Any, length: int) -> bool:
    return isinstance(value, list) and len(value) == length and all(isinstance(item, (int, float)) and not isinstance(item, bool) for item in value)


def quaternion_to_z_degrees(z: float, w: float) -> float:
    import math

    if z == 0 and w == 0:
        return 0.0
    return math.degrees(2 * math.atan2(z, w))


def number(value: Any) -> float:
    try:
        result = float(value)
    except Exception:
        return 0.0
    return int(result) if result.is_integer() else round(result, 6)


def extract_components_for_node(row: list[Any], context: PrefabContext, asset_index: dict[str, str]) -> list[dict[str, Any]]:
    components: list[dict[str, Any]] = []
    for component_row in immediate_component_rows(row, context):
        component = parse_component(component_row, context, asset_index)
        if component:
            components.append(component)
    return components


def immediate_component_rows(row: list[Any], context: PrefabContext) -> list[list[Any]]:
    if type_name_for_row(row, context) == "cc.Prefab":
        return []
    result: list[list[Any]] = []

    def consider(container: Any) -> None:
        if not isinstance(container, list):
            return
        if container and all(isinstance(item, list) for item in container):
            for item in container:
                if item is row:
                    continue
                if is_node_row(item, context, False):
                    continue
                if item not in result:
                    result.append(item)

    for value in row[2:]:
        consider(value)
    return result


def parse_component(row: list[Any], context: PrefabContext, asset_index: dict[str, str]) -> dict[str, Any] | None:
    type_name = type_name_for_row(row, context)
    strings = collect_strings(row)
    normalized_type = component_label(type_name, row, strings)
    if not normalized_type:
        return None

    component: dict[str, Any] = {"type": normalized_type}
    if type_name and type_name != normalized_type:
        component["rawType"] = type_name

    if normalized_type == "Label":
        text = first_non_uuid_string(strings)
        if text is not None:
            component["text"] = text
    elif normalized_type == "Sprite":
        sprite_uuid = find_component_uuid(row, context)
        if sprite_uuid:
            component["spriteUuid"] = sprite_uuid
            if sprite_uuid in asset_index:
                component["resolvedAsset"] = asset_index[sprite_uuid]
    elif normalized_type == "Button":
        events = extract_event_methods(row, context)
        if events:
            component["events"] = events
    elif normalized_type in {"Skeleton", "Animation", "Mask", "Layout"}:
        pass
    else:
        methods = extract_event_methods(row, context)
        if methods:
            component["events"] = methods

    if "events" not in component and maybe_event_component(row, strings):
        events = extract_event_methods(row, context)
        if events:
            component["events"] = events
            component.setdefault("type", "Event")
    component["raw"] = compact_raw(row)
    return component


def component_label(type_name: str, row: list[Any], strings: list[str]) -> str:
    if type_name:
        if type_name == "cc.Label":
            return "Label"
        if type_name == "cc.Sprite":
            return "Sprite"
        if type_name == "cc.Button":
            return "Button"
        if type_name == "sp.Skeleton":
            return "Skeleton"
        if type_name == "cc.Animation":
            return "Animation"
        if type_name == "cc.Mask":
            return "Mask"
        if type_name == "cc.Layout":
            return "Layout"
        if type_name == "cc.ClickEvent":
            return "Button"
        if type_name.startswith("cc."):
            return type_name.removeprefix("cc.")
        return type_name
    if strings and first_non_uuid_string(strings) is not None and len(row) >= 3:
        return "Label"
    return ""


def first_non_uuid_string(strings: list[str]) -> str | None:
    for text in strings:
        if not text or UUID_RE.match(text):
            continue
        if len(text) == 22 and "/" in text:
            continue
        return text
    return None


def find_component_uuid(row: list[Any], context: PrefabContext) -> str:
    for value in flatten(row):
        if isinstance(value, str):
            decoded = decode_cocos_uuid(value)
            if UUID_RE.match(decoded):
                return decoded
        if isinstance(value, list) and len(value) == 1 and isinstance(value[0], int):
            dep_uuid = uuid_from_dep_index(value[0], context)
            if dep_uuid:
                return dep_uuid
    return ""


def uuid_from_dep_index(index: int, context: PrefabContext) -> str:
    if index < 0 or index >= len(context.deps):
        return ""
    decoded = decode_cocos_uuid(context.deps[index])
    return decoded if UUID_RE.match(decoded) else decoded


def extract_event_methods(row: list[Any], context: PrefabContext) -> list[dict[str, Any]]:
    events = []
    strings = [text for text in collect_strings(row) if IDENTIFIER_RE.match(text)]
    for text in strings:
        if text in {"node", "root", "data", "default", "cc"}:
            continue
        if text and text[0].islower() and any(ch.isupper() for ch in text[1:]) or text.lower().startswith(("on", "go", "btn", "click", "touch")):
            events.append({"method": text, "args": [], "target": "unknown"})
    return unique_events(events)


def maybe_event_component(row: list[Any], strings: list[str]) -> bool:
    return any(text.lower().startswith(("on", "go", "click", "touch", "btn")) for text in strings)


def unique_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen = set()
    result = []
    for event in events:
        key = (event.get("method"), tuple(event.get("args") or []))
        if key in seen:
            continue
        seen.add(key)
        result.append(event)
    return result


def collect_strings(value: Any) -> list[str]:
    result = []
    for item in flatten(value):
        if isinstance(item, str):
            result.append(item)
    return result


def flatten(value: Any):
    stack = [value]
    while stack:
        item = stack.pop()
        yield item
        if isinstance(item, list):
            stack.extend(reversed(item))
        elif isinstance(item, dict):
            stack.extend(reversed(list(item.values())))


def attach_parent_paths(records: list[NodeRecord]) -> None:
    if not records:
        return
    for index, record in enumerate(records):
        if index == 0:
            record.parent_index = None
        elif record.parent_index is None or record.parent_index == index or record.parent_index >= len(records):
            record.parent_index = 0

    for index, record in enumerate(records):
        if record.parent_index is not None:
            parent = records[record.parent_index]
            if record.name not in parent.children:
                parent.children.append(record.name)

    def build_path(index: int, visiting: set[int] | None = None) -> str:
        visiting = visiting or set()
        record = records[index]
        if record.path:
            return record.path
        if index in visiting or record.parent_index is None:
            record.path = record.name
            record.parent = ""
            return record.path
        visiting.add(index)
        parent_path = build_path(record.parent_index, visiting)
        record.parent = parent_path
        record.path = f"{parent_path}/{record.name}" if parent_path else record.name
        return record.path

    for i in range(len(records)):
        build_path(i)


def apply_node_hints(record: NodeRecord) -> None:
    hints = []
    if SUSPICIOUS_NAME_RE.search(record.name):
        hints.append("可疑交互节点")
    if any(component.get("type") == "Button" or component.get("events") for component in record.components):
        hints.append("可点击区域")
    if any(component.get("type") == "Label" for component in record.components):
        hints.append("包含文本")
    record.hints = hints


def node_to_report(node: NodeRecord) -> dict[str, Any]:
    result: dict[str, Any] = {
        "id": node.id,
        "name": node.name,
        "path": node.path,
        "parent": node.parent,
        "children": node.children,
        "active": node.active,
        "components": node.components,
        "hints": node.hints,
    }
    for key in ("position", "scale", "rotation", "quaternion", "size"):
        value = getattr(node, key)
        if value is not None:
            result[key] = value
    if node.raw is not None:
        result["raw"] = node.raw
    return result


def build_interactions(records: list[NodeRecord]) -> list[dict[str, Any]]:
    interactions = []
    for record in records:
        has_button = False
        for component in record.components:
            if component.get("type") == "Button":
                has_button = True
            for event in component.get("events") or []:
                interactions.append(
                    {
                        "node": record.name,
                        "path": record.path,
                        "type": "click" if component.get("type") == "Button" else "event",
                        "method": event.get("method"),
                        "args": event.get("args") or [],
                        "evidence": "prefab component event",
                    }
                )
        if has_button:
            interactions.append(
                {
                    "node": record.name,
                    "path": record.path,
                    "type": "click",
                    "method": "",
                    "args": [],
                    "evidence": "prefab button component",
                }
            )
        if SUSPICIOUS_NAME_RE.search(record.name):
            interactions.append(
                {
                    "node": record.name,
                    "path": record.path,
                    "type": infer_interaction_type(record.name),
                    "method": "",
                    "args": [],
                    "evidence": "suspicious node name",
                }
            )
    return dedupe_interactions(interactions)


def infer_interaction_type(name: str) -> str:
    lowered = name.lower()
    if "drag" in lowered:
        return "drag"
    if "touch" in lowered:
        return "touch"
    return "click"


def dedupe_interactions(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen = set()
    result = []
    for item in items:
        key = (item.get("path"), item.get("type"), item.get("method"), item.get("evidence"))
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


def build_asset_index(out_root: Path, assets_report: Any, capture_report: Any) -> dict[str, str]:
    result: dict[str, str] = {}
    images = []
    if isinstance(capture_report, dict):
        images.extend(((capture_report.get("cocos") or {}).get("images") or []))
    for image in images:
        uuid = str(image.get("uuid") or "")
        if not uuid:
            continue
        bundle = str(image.get("bundle") or "")
        asset_path = str(image.get("path") or "")
        ext = str(image.get("extension") or "png")
        local = find_local_asset(out_root, bundle, asset_path, ext)
        if local:
            result[uuid] = local
    return result


def find_local_asset(out_root: Path, bundle: str, asset_path: str, ext: str) -> str:
    candidate = out_root / "_cocos" / bundle / f"{asset_path}.{ext}"
    if candidate.exists():
        return candidate.relative_to(out_root).as_posix()
    stem = Path(asset_path).name
    for path in (out_root / "_cocos").rglob(f"{stem}.{ext}") if (out_root / "_cocos").exists() else []:
        return path.relative_to(out_root).as_posix()
    return ""


def collect_js_hints(out_root: Path, prefabs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    queries = build_js_queries(prefabs)
    js_files = sorted(path for path in out_root.rglob("*.js") if path.is_file())
    hints = []
    for path in js_files:
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        for query in queries:
            start = 0
            hits = 0
            while hits < 3:
                index = text.find(query, start)
                if index < 0:
                    break
                hints.append(
                    {
                        "query": query,
                        "file": path.relative_to(out_root).as_posix(),
                        "line": text.count("\n", 0, index) + 1,
                        "offset": index,
                        "function": infer_function_hint(text, index),
                        "snippet": snippet_around(text, index, len(query)),
                    }
                )
                hits += 1
                start = index + len(query)
    return hints[:500]


def build_js_queries(prefabs: list[dict[str, Any]]) -> list[str]:
    queries: list[str] = [
        "cc.Node.EventType.TOUCH_END",
        "TOUCH_START",
        "TOUCH_MOVE",
        "TOUCH_END",
        ".on(",
    ]
    for prefab in prefabs:
        for node in prefab.get("nodes") or []:
            name = str(node.get("name") or "")
            if len(name) >= 3:
                queries.append(name)
            for component in node.get("components") or []:
                for key in ("type", "rawType", "scriptName"):
                    value = str(component.get(key) or "")
                    if len(value) >= 3 and value not in {"Label", "Sprite", "Button", "UITransform"}:
                        queries.append(value)
                text = str(component.get("text") or "")
                if len(text) >= 2:
                    queries.append(text)
                properties = component.get("properties") if isinstance(component.get("properties"), dict) else {}
                for key in ("string", "handler", "_handler", "customEventData", "_customEventData"):
                    value = str(properties.get(key) or "")
                    if len(value) >= 2:
                        queries.append(value)
                for event in component.get("events") or []:
                    method = str(event.get("method") or "")
                    if method:
                        queries.append(method)
                    script_name = str(event.get("scriptName") or event.get("component") or "")
                    if len(script_name) >= 3:
                        queries.append(script_name)
    return unique_queries(queries)


def unique_queries(queries: list[str]) -> list[str]:
    seen = set()
    result = []
    for query in queries:
        query = query.strip()
        if not query or query in seen or len(query) > 120:
            continue
        seen.add(query)
        result.append(query)
    return result


def infer_function_hint(text: str, index: int) -> str:
    window = text[max(0, index - 2500) : min(len(text), index + 500)]
    rf_matches = list(re.finditer(r"cc\._RF\.push\([^,]+,[^,]+,\s*['\"]([^'\"]+)['\"]", window))
    proto_matches = list(re.finditer(r"\.prototype\.([A-Za-z_$][\w$]*)\s*=\s*function", window))
    assign_matches = list(re.finditer(r"([A-Za-z_$][\w$]*)\s*[:=]\s*function", window))
    hints = []
    if rf_matches:
        hints.append(rf_matches[-1].group(1))
    if proto_matches:
        hints.append(proto_matches[-1].group(1))
    elif assign_matches:
        hints.append(assign_matches[-1].group(1))
    return ".".join(hints)


def snippet_around(text: str, index: int, query_len: int) -> str:
    start = max(0, index - 180)
    end = min(len(text), index + query_len + 220)
    snippet = text[start:end].replace("\n", " ")
    return re.sub(r"\s+", " ", snippet).strip()


def render_markdown(report: dict[str, Any]) -> str:
    lines = ["# Cocos Layout Report", ""]
    summary = report.get("summary") or {}
    engine = report.get("engineGuess") or {}
    lines.append(
        f"- Prefabs: {summary.get('prefabCount', 0)}  Nodes: {summary.get('nodeCount', 0)}  "
        f"Interactions: {summary.get('interactionCount', 0)}  JS hints: {summary.get('jsHintCount', 0)}"
    )
    lines.append(f"- Layout source: {report.get('layoutSource') or 'offline-prefab'}")
    runtime_layout = report.get("runtimeLayout") if isinstance(report.get("runtimeLayout"), dict) else {}
    if runtime_layout:
        available = "yes" if report.get("runtimeAvailable") else "no"
        lines.append(
            f"- Runtime scene: {available}"
            f" · {runtime_layout.get('sceneName') or 'unknown'}"
            f" · {runtime_layout.get('engineVersion') or runtime_layout.get('engineMajor') or 'unknown'}"
        )
    lines.append(f"- Engine guess: {engine.get('major', 'unknown')} ({engine.get('confidence', 'low')} confidence)")
    if engine.get("evidence"):
        lines.append(f"- Evidence: {', '.join(str(item) for item in engine.get('evidence')[:8])}")
    lines.append("")
    js_by_query = group_js_hints(report.get("jsHints") or [])

    for prefab in report.get("prefabs") or []:
        title = "Runtime Scene" if prefab.get("source") == "runtime" else "Prefab"
        lines.append(f"# {title}: {prefab.get('name') or prefab.get('file')}")
        lines.append("")
        lines.append(f"- File: `{prefab.get('file')}`")
        if prefab.get("source"):
            lines.append(f"- Source: `{prefab.get('source')}`")
        if prefab.get("engineVersion") or prefab.get("engineMajor"):
            lines.append(f"- Engine: `{prefab.get('engineVersion') or prefab.get('engineMajor')}`")
        warnings = prefab.get("warnings") or []
        if warnings:
            lines.append(f"- Warnings: {', '.join(warnings)}")
        lines.append("")
        lines.append("## 节点树")
        tree_lines = render_tree(prefab.get("nodes") or [])
        lines.extend(tree_lines or ["- (no nodes)"])
        lines.append("")
        lines.append("## 交互线索")
        interactions = prefab.get("interactions") or []
        if interactions:
            for interaction in interactions[:80]:
                method = interaction.get("method") or ""
                suffix = f" -> `{method}`" if method else ""
                lines.append(f"- `{interaction.get('path') or interaction.get('node')}`: {interaction.get('type')}{suffix} ({interaction.get('evidence')})")
                event_hits = js_by_query.get(method, [])[:3] if method else []
                for hit in event_hits:
                    lines.append(f"  - JS: `{hit.get('file')}` offset {hit.get('offset')}")
        else:
            lines.append("- (none)")
        lines.append("")
        suspicious = [node for node in prefab.get("nodes") or [] if node.get("hints")]
        lines.append("## 可疑点击区域")
        if suspicious:
            for node in suspicious[:80]:
                hint_text = ", ".join(node.get("hints") or [])
                lines.append(f"- `{node.get('path')}`: {hint_text}")
        else:
            lines.append("- (none)")
        lines.append("")

    lines.append("# JS Hints")
    if report.get("jsHints"):
        for hint in (report.get("jsHints") or [])[:120]:
            function = f" `{hint.get('function')}`" if hint.get("function") else ""
            lines.append(f"- `{hint.get('query')}` in `{hint.get('file')}`:{hint.get('line')} offset {hint.get('offset')}{function}")
            lines.append(f"  - `{hint.get('snippet')}`")
    else:
        lines.append("- (none)")
    lines.append("")
    return "\n".join(lines)


def group_js_hints(hints: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    result: dict[str, list[dict[str, Any]]] = {}
    for hint in hints:
        result.setdefault(str(hint.get("query") or ""), []).append(hint)
    return result


def render_tree(nodes: list[dict[str, Any]]) -> list[str]:
    by_parent: dict[str, list[dict[str, Any]]] = {}
    roots = []
    for node in nodes:
        parent = str(node.get("parent") or "")
        by_parent.setdefault(parent, []).append(node)
        if not parent:
            roots.append(node)

    lines = []

    def visit(node: dict[str, Any], depth: int) -> None:
        prefix = "  " * depth
        details = []
        if node.get("position"):
            pos = node["position"]
            details.append(f"pos=({pos.get('x')},{pos.get('y')})")
        if node.get("size"):
            size = node["size"]
            details.append(f"size=({size.get('width')}x{size.get('height')})")
        if not node.get("active", True):
            details.append("inactive")
        suffix = f" [{', '.join(details)}]" if details else ""
        lines.append(f"{prefix}- {node.get('name')}{suffix}")
        for child in by_parent.get(str(node.get("path") or ""), []):
            visit(child, depth + 1)

    for root in roots:
        visit(root, 0)
    return lines


def compact_raw(value: Any, max_length: int = 900) -> Any:
    try:
        text = json.dumps(value, ensure_ascii=False)
    except Exception:
        text = repr(value)
    if len(text) <= max_length:
        return value
    return json.loads(json.dumps(text[:max_length] + "...", ensure_ascii=False))
