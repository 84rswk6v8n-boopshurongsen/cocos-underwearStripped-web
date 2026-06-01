from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


COLLECT_PAGE_RESOURCES_JS = r"""
(() => {
  const resources = [];
  const seen = new Set();

  add(location.href, "document");

  try {
    for (const entry of performance.getEntriesByType("resource")) {
      add(entry.name, entry.initiatorType || "performance", {
        transferSize: entry.transferSize || 0,
        encodedBodySize: entry.encodedBodySize || 0,
        decodedBodySize: entry.decodedBodySize || 0
      });
    }
  } catch (_error) {}

  scanAttribute("img", "currentSrc", "img");
  scanAttribute("img", "src", "img");
  scanSrcset("img", "srcset", "img");
  scanAttribute("script[src]", "src", "script");
  scanAttribute("link[href]", "href", "link");
  scanAttribute("source[src]", "src", "source");
  scanSrcset("source[srcset]", "srcset", "source");
  scanAttribute("video", "currentSrc", "video");
  scanAttribute("video[src]", "src", "video");
  scanAttribute("video[poster]", "poster", "img");
  scanAttribute("audio", "currentSrc", "audio");
  scanAttribute("audio[src]", "src", "audio");
  scanAttribute("track[src]", "src", "track");
  scanAttribute("object[data]", "data", "object");
  scanAttribute("embed[src]", "src", "embed");

  try {
    for (const element of document.querySelectorAll("[style]")) {
      collectCssUrls(element.getAttribute("style"), "inline-style");
    }
  } catch (_error) {}

  try {
    for (const sheet of document.styleSheets) {
      try {
        for (const rule of sheet.cssRules || []) {
          collectCssUrls(rule.cssText, "css-rule");
        }
      } catch (_error) {}
    }
  } catch (_error) {}

  return { resources };

  function scanAttribute(selector, attribute, source) {
    try {
      for (const element of document.querySelectorAll(selector)) {
        const value = attribute in element ? element[attribute] : element.getAttribute(attribute);
        add(value, source);
      }
    } catch (_error) {}
  }

  function scanSrcset(selector, attribute, source) {
    try {
      for (const element of document.querySelectorAll(selector)) {
        const value = element.getAttribute(attribute) || "";
        for (const part of value.split(",")) {
          add(part.trim().split(/\s+/)[0], source);
        }
      }
    } catch (_error) {}
  }

  function collectCssUrls(text, source) {
    const value = String(text || "");
    const pattern = /url\((['"]?)(.*?)\1\)/g;
    let match = pattern.exec(value);
    while (match) {
      add(match[2], source);
      match = pattern.exec(value);
    }
  }

  function add(value, source, extra = {}) {
    try {
      const url = new URL(String(value || ""), location.href);
      if (!["http:", "https:"].includes(url.protocol) || seen.has(url.href)) {
        return;
      }
      seen.add(url.href);
      resources.push({ url: url.href, source, ...extra });
    } catch (_error) {}
  }
})()
"""


COLLECT_COCOS_RUNTIME_INFO_JS = r"""
(() => {
  const resourceUrls = [];
  const seen = new Set();

  add(location.href);

  try {
    for (const entry of performance.getEntriesByType("resource")) {
      add(entry.name);
    }
  } catch (_error) {}

  try {
    for (const script of document.querySelectorAll("script[src]")) {
      add(script.src);
    }
  } catch (_error) {}

  return {
    settings: readSettings(),
    settingsUrl: findSettingsUrl(resourceUrls),
    resourceUrls
  };

  function readSettings() {
    try {
      if (window._CCSettings && typeof window._CCSettings === "object") {
        return JSON.parse(JSON.stringify(window._CCSettings));
      }
    } catch (_error) {}
    return null;
  }

  function add(value) {
    try {
      const url = new URL(String(value || ""), location.href);
      if (!["http:", "https:"].includes(url.protocol) || seen.has(url.href)) {
        return;
      }
      seen.add(url.href);
      resourceUrls.push(url.href);
    } catch (_error) {}
  }

  function findSettingsUrl(urls) {
    for (const url of urls) {
      if (/\/src\/settings(?:\.[^/?#]+)?\.(?:js|json)(?:[?#].*)?$/.test(url)) {
        return url;
      }
    }
    return "";
  }
})()
"""


COLLECT_COCOS_RUNTIME_LAYOUT_JS = r"""
(() => {
  const warnings = [];
  const global = globalThis || window;
  const cocos = findCocos();
  const engineVersion = readString(cocos, "ENGINE_VERSION") || readString(global, "CocosEngine");
  const engineMajor = inferEngineMajor(engineVersion, cocos);

  if (!cocos || !cocos.director || typeof cocos.director.getScene !== "function") {
    return {
      source: "runtime",
      available: false,
      engineVersion,
      engineMajor,
      sceneName: "",
      nodes: [],
      interactions: [],
      warnings: ["Cocos runtime scene is unavailable"]
    };
  }

  let scene = null;
  try {
    scene = cocos.director.getScene();
  } catch (error) {
    warnings.push(`director.getScene failed: ${String(error && error.message || error)}`);
  }
  if (!scene) {
    return {
      source: "runtime",
      available: false,
      engineVersion,
      engineMajor,
      sceneName: "",
      nodes: [],
      interactions: [],
      warnings: warnings.concat(["Cocos scene is not loaded"])
    };
  }

  const nodeIdMap = new WeakMap();
  const nodes = [];
  const interactions = [];
  let nextId = 0;

  try {
    visit(scene, "", null, 0);
  } catch (error) {
    warnings.push(`scene traversal failed: ${String(error && error.message || error)}`);
  }

  return {
    source: "runtime",
    available: nodes.length > 0,
    engineVersion,
    engineMajor,
    sceneName: safeName(scene) || "Scene",
    nodes,
    interactions: dedupeInteractions(interactions),
    warnings
  };

  function findCocos() {
    const candidates = [
      global.cc,
      global.cclegacy,
      global.cc && global.cc.cclegacy,
      global.CocosEngine && global.cc
    ];
    for (const candidate of candidates) {
      if (candidate && candidate.director && typeof candidate.director.getScene === "function") {
        return candidate;
      }
    }
    return global.cc || global.cclegacy || null;
  }

  function inferEngineMajor(version, ccLike) {
    const text = String(version || "");
    if (/^3\./.test(text)) return "3.x";
    if (/^2\./.test(text)) return "2.x";
    if (ccLike && ccLike.UITransform) return "3.x";
    if (ccLike && ccLike.Node && ccLike.Node.EventType && ccLike.Component) return "2.x";
    return "unknown";
  }

  function visit(node, parentPath, parentId, siblingIndex) {
    if (!node || typeof node !== "object") return;
    const name = safeName(node) || `Node${nextId}`;
    const id = nodeId(node);
    const path = parentPath ? `${parentPath}/${name}` : name;
    const children = safeChildren(node);
    const components = readComponents(node);
    const record = {
      id,
      uuid: readString(node, "uuid") || readString(node, "_uuid") || id,
      name,
      path,
      parent: parentPath || "",
      parentId: parentId || "",
      children: children.map((child) => safeName(child) || ""),
      active: readBool(node, "active", readBool(node, "_active", true)),
      siblingIndex: readSiblingIndex(node, siblingIndex),
      position: readPosition(node),
      scale: readScale(node),
      rotation: readRotation(node),
      euler: readEuler(node),
      quaternion: readQuaternion(node),
      worldPosition: readWorldPosition(node),
      size: readSize(node),
      anchor: readAnchor(node),
      components,
      hints: [],
      rawSummary: summarizeObject(node)
    };
    record.hints = buildNodeHints(record);
    nodes.push(stripEmpty(record));
    collectNodeInteractions(record, node, components);
    children.forEach((child, index) => visit(child, path, id, index));
  }

  function nodeId(node) {
    if (nodeIdMap.has(node)) return nodeIdMap.get(node);
    const id = readString(node, "uuid") || readString(node, "_uuid") || `runtime-${nextId}`;
    nextId += 1;
    nodeIdMap.set(node, id);
    return id;
  }

  function safeName(node) {
    return readString(node, "name") || readString(node, "_name");
  }

  function safeChildren(node) {
    try {
      const children = node.children || node._children || [];
      return Array.isArray(children) ? children.filter(Boolean) : [];
    } catch (_error) {
      return [];
    }
  }

  function readComponents(node) {
    let list = [];
    try {
      list = node.components || node._components || [];
    } catch (_error) {
      list = [];
    }
    if (!Array.isArray(list)) return [];
    return list.filter(Boolean).map((component) => stripEmpty(readComponent(node, component)));
  }

  function readComponent(node, component) {
    const rawType = componentTypeName(component);
    const type = normalizeComponentType(rawType);
    const result = {
      type,
      rawType,
      enabled: readBool(component, "enabled", readBool(component, "_enabled", true)),
      nodeUuid: readString(node, "uuid") || readString(node, "_uuid") || "",
      properties: readComponentProperties(type, component),
      rawSummary: summarizeObject(component)
    };
    if (type === "Label") {
      const text = readString(component, "string") || readString(component, "_string");
      if (text !== "") result.text = text;
    }
    if (type === "Sprite") {
      const frame = safeGet(component, "spriteFrame") || safeGet(component, "_spriteFrame");
      const spriteFrame = summarizeAsset(frame);
      if (spriteFrame) {
        result.spriteFrame = spriteFrame;
        if (spriteFrame.uuid) result.spriteUuid = spriteFrame.uuid;
      }
    }
    if (type === "Button") {
      const events = readClickEvents(component);
      if (events.length) result.events = events;
    }
    return result;
  }

  function componentTypeName(component) {
    const candidates = [
      component && component.__classname__,
      component && component.name,
      component && component.constructor && component.constructor.__classname__,
      component && component.constructor && component.constructor.name
    ];
    for (const value of candidates) {
      if (typeof value === "string" && value && value !== "Object") return value;
    }
    return "Component";
  }

  function normalizeComponentType(rawType) {
    const short = String(rawType || "Component").split(".").pop();
    if (/Label$/i.test(short)) return "Label";
    if (/Sprite$/i.test(short)) return "Sprite";
    if (/Button$/i.test(short)) return "Button";
    if (/UITransform$/i.test(short)) return "UITransform";
    if (/Widget$/i.test(short)) return "Widget";
    if (/Layout$/i.test(short)) return "Layout";
    if (/Mask$/i.test(short)) return "Mask";
    if (/Animation$/i.test(short)) return "Animation";
    if (/Skeleton$/i.test(short)) return "Skeleton";
    return short || "Component";
  }

  function readComponentProperties(type, component) {
    const props = {};
    if (type === "Label") {
      assignIfValue(props, "string", readString(component, "string") || readString(component, "_string"));
      assignIfValue(props, "fontSize", readNumber(component, "fontSize", readNumber(component, "_fontSize", null)));
      assignIfValue(props, "lineHeight", readNumber(component, "lineHeight", readNumber(component, "_lineHeight", null)));
    } else if (type === "Sprite") {
      assignIfValue(props, "spriteFrame", summarizeAsset(safeGet(component, "spriteFrame") || safeGet(component, "_spriteFrame")));
      assignIfValue(props, "color", summarizeColor(safeGet(component, "color") || safeGet(component, "_color")));
    } else if (type === "Button") {
      assignIfValue(props, "interactable", readBool(component, "interactable", readBool(component, "_interactable", null)));
      assignIfValue(props, "transition", readNumber(component, "transition", readNumber(component, "_transition", null)));
      assignIfValue(props, "clickEventsCount", readArray(component, "clickEvents", "_clickEvents").length);
    } else if (type === "UITransform") {
      assignIfValue(props, "contentSize", sizeFromObject(safeGet(component, "contentSize") || safeGet(component, "_contentSize")));
      assignIfValue(props, "anchorPoint", vecFromObject(safeGet(component, "anchorPoint") || safeGet(component, "_anchorPoint")));
    } else if (type === "Layout" || type === "Widget" || type === "Mask" || type === "Animation") {
      copyPrimitiveProps(component, props, 12);
    } else {
      copyPrimitiveProps(component, props, 16);
    }
    return props;
  }

  function readClickEvents(component) {
    const source = readArray(component, "clickEvents", "_clickEvents");
    return source.map((event) => {
      const target = safeGet(event, "target") || safeGet(event, "_target");
      const method = readString(event, "handler") || readString(event, "_handler");
      const componentName = readString(event, "component") || readString(event, "_componentName");
      const customEventData = readString(event, "customEventData") || readString(event, "_customEventData");
      return stripEmpty({
        method,
        args: customEventData ? [customEventData] : [],
        target: summarizeNodeRef(target),
        component: componentName,
        scriptName: componentName,
        customEventData,
        rawSummary: summarizeObject(event)
      });
    });
  }

  function collectNodeInteractions(record, node, components) {
    for (const component of components) {
      if (component.type === "Button") {
        const events = component.events || [];
        if (!events.length) {
          interactions.push({
            node: record.name,
            path: record.path,
            type: "click",
            method: "",
            args: [],
            evidence: "runtime Button component"
          });
        }
        for (const event of events) {
          interactions.push({
            node: record.name,
            path: record.path,
            type: "click",
            method: event.method || "",
            args: event.args || [],
            target: event.target || "",
            component: event.component || "",
            scriptName: event.scriptName || "",
            evidence: "runtime Button.clickEvents"
          });
        }
      }
    }
    for (const event of readNodeEventHints(node)) {
      interactions.push({
        node: record.name,
        path: record.path,
        type: event.type,
        method: event.method || "",
        args: [],
        evidence: event.evidence,
        rawSummary: event.rawSummary
      });
    }
    if (/click|btn|button|answer|anser|drag|touch|door|lock|key|tap|close|open/i.test(record.name)) {
      interactions.push({
        node: record.name,
        path: record.path,
        type: /drag/i.test(record.name) ? "drag" : /touch/i.test(record.name) ? "touch" : "click",
        method: "",
        args: [],
        evidence: "suspicious node name"
      });
    }
  }

  function readNodeEventHints(node) {
    const hints = [];
    const sources = [
      ["2.x bubbling", safeGet(safeGet(node, "_bubblingListeners"), "_callbackTable")],
      ["2.x capturing", safeGet(safeGet(node, "_capturingListeners"), "_callbackTable")],
      ["3.x bubbling", safeGet(safeGet(safeGet(node, "_eventProcessor"), "bubblingTarget"), "_callbackTable")],
      ["3.x capturing", safeGet(safeGet(safeGet(node, "_eventProcessor"), "capturingTarget"), "_callbackTable")]
    ];
    for (const [label, table] of sources) {
      if (!table || typeof table !== "object") continue;
      for (const key of Object.keys(table)) {
        if (!/touch|mouse|click|tap/i.test(key)) continue;
        const callbacks = Array.isArray(table[key]) ? table[key] : [table[key]];
        for (const callback of callbacks.slice(0, 8)) {
          hints.push({
            type: /move|drag/i.test(key) ? "drag" : /touch/i.test(key) ? "touch" : "click",
            method: callbackName(callback),
            evidence: `runtime node event ${label}:${key}`,
            rawSummary: summarizeObject(callback)
          });
        }
      }
    }
    return hints;
  }

  function callbackName(callback) {
    if (typeof callback === "function") return callback.name || "";
    if (!callback || typeof callback !== "object") return "";
    const fn = safeGet(callback, "callback") || safeGet(callback, "_callback");
    if (typeof fn === "function") return fn.name || "";
    return readString(callback, "handler") || readString(callback, "_handler");
  }

  function readPosition(node) {
    const direct = vecFromObject(safeGet(node, "position") || safeGet(node, "_position") || safeCall(node, "getPosition"));
    if (direct) return direct;
    const x = readNumber(node, "x", null);
    const y = readNumber(node, "y", null);
    const z = readNumber(node, "z", 0);
    return x === null && y === null ? null : stripEmpty({ x: x || 0, y: y || 0, z });
  }

  function readScale(node) {
    const direct = vecFromObject(safeGet(node, "scale") || safeGet(node, "_scale") || safeCall(node, "getScale"));
    if (direct) return direct;
    const x = readNumber(node, "scaleX", null);
    const y = readNumber(node, "scaleY", null);
    const z = readNumber(node, "scaleZ", 1);
    return x === null && y === null ? null : stripEmpty({ x: x || 1, y: y || 1, z });
  }

  function readRotation(node) {
    const angle = readNumber(node, "angle", readNumber(node, "_angle", null));
    const rotation = readNumber(node, "rotation", readNumber(node, "_rotation", null));
    if (angle !== null) return { z: angle };
    if (rotation !== null) return { z: rotation };
    return null;
  }

  function readEuler(node) {
    return vecFromObject(safeGet(node, "eulerAngles") || safeGet(node, "_euler") || safeCall(node, "getRotation"));
  }

  function readQuaternion(node) {
    return quatFromObject(safeGet(node, "rotation") || safeGet(node, "_rotation") || safeGet(node, "_quat"));
  }

  function readWorldPosition(node) {
    return vecFromObject(safeGet(node, "worldPosition") || safeCall(node, "getWorldPosition"));
  }

  function readSize(node) {
    const ui = getComponentByNames(node, ["cc.UITransform", "UITransform"]);
    const uiSize = ui && sizeFromObject(safeGet(ui, "contentSize") || safeGet(ui, "_contentSize"));
    if (uiSize) return uiSize;
    const direct = sizeFromObject(safeCall(node, "getContentSize") || safeGet(node, "_contentSize"));
    if (direct) return direct;
    const width = readNumber(node, "width", null);
    const height = readNumber(node, "height", null);
    return width === null && height === null ? null : { width: width || 0, height: height || 0 };
  }

  function readAnchor(node) {
    const ui = getComponentByNames(node, ["cc.UITransform", "UITransform"]);
    const uiAnchor = ui && vecFromObject(safeGet(ui, "anchorPoint") || safeGet(ui, "_anchorPoint"));
    if (uiAnchor) return uiAnchor;
    const direct = vecFromObject(safeCall(node, "getAnchorPoint") || safeGet(node, "_anchorPoint"));
    if (direct) return direct;
    const x = readNumber(node, "anchorX", null);
    const y = readNumber(node, "anchorY", null);
    return x === null && y === null ? null : { x: x || 0, y: y || 0 };
  }

  function getComponentByNames(node, names) {
    if (!node || typeof node.getComponent !== "function") return null;
    for (const name of names) {
      try {
        const value = node.getComponent(name);
        if (value) return value;
      } catch (_error) {}
    }
    try {
      if (cocos && cocos.UITransform) {
        const value = node.getComponent(cocos.UITransform);
        if (value) return value;
      }
    } catch (_error) {}
    return null;
  }

  function readSiblingIndex(node, fallback) {
    try {
      if (typeof node.getSiblingIndex === "function") return node.getSiblingIndex();
    } catch (_error) {}
    return fallback;
  }

  function vecFromObject(value) {
    if (!value || typeof value !== "object") return null;
    const x = numberValue(value.x);
    const y = numberValue(value.y);
    const z = numberValue(value.z);
    if (x === null && y === null && z === null) return null;
    return stripEmpty({ x: x || 0, y: y || 0, z: z === null ? undefined : z });
  }

  function quatFromObject(value) {
    if (!value || typeof value !== "object") return null;
    const x = numberValue(value.x);
    const y = numberValue(value.y);
    const z = numberValue(value.z);
    const w = numberValue(value.w);
    if (x === null && y === null && z === null && w === null) return null;
    return stripEmpty({ x: x || 0, y: y || 0, z: z || 0, w: w === null ? undefined : w });
  }

  function sizeFromObject(value) {
    if (!value || typeof value !== "object") return null;
    const width = numberValue(value.width);
    const height = numberValue(value.height);
    if (width === null && height === null) return null;
    return { width: width || 0, height: height || 0 };
  }

  function summarizeAsset(asset) {
    if (!asset || typeof asset !== "object") return null;
    const texture = safeGet(asset, "texture") || safeGet(asset, "_texture");
    return stripEmpty({
      uuid: readString(asset, "uuid") || readString(asset, "_uuid"),
      name: readString(asset, "name") || readString(asset, "_name"),
      type: componentTypeName(asset),
      textureUuid: texture ? (readString(texture, "uuid") || readString(texture, "_uuid")) : "",
      textureName: texture ? (readString(texture, "name") || readString(texture, "_name")) : ""
    });
  }

  function summarizeNodeRef(node) {
    if (!node || typeof node !== "object") return "";
    return stripEmpty({
      uuid: readString(node, "uuid") || readString(node, "_uuid"),
      name: safeName(node),
      path: nodePath(node)
    });
  }

  function nodePath(node) {
    const names = [];
    let current = node;
    let guard = 0;
    while (current && guard < 64) {
      const name = safeName(current);
      if (name) names.unshift(name);
      current = safeGet(current, "parent") || safeGet(current, "_parent");
      guard += 1;
    }
    return names.join("/");
  }

  function summarizeColor(value) {
    if (!value || typeof value !== "object") return null;
    const r = numberValue(value.r);
    const g = numberValue(value.g);
    const b = numberValue(value.b);
    const a = numberValue(value.a);
    if (r === null && g === null && b === null && a === null) return null;
    return stripEmpty({ r, g, b, a });
  }

  function summarizeObject(value) {
    if (!value || typeof value !== "object") return null;
    const result = {};
    copyPrimitiveProps(value, result, 10);
    return Object.keys(result).length ? result : null;
  }

  function copyPrimitiveProps(source, target, limit) {
    let count = 0;
    for (const key of Object.keys(source || {})) {
      if (count >= limit) break;
      if (key.startsWith("__") || key === "node" || key === "_node" || key === "children" || key === "_children") continue;
      const value = safeGet(source, key);
      if (value === null || value === undefined) continue;
      if (["string", "number", "boolean"].includes(typeof value)) {
        target[key] = value;
        count += 1;
      }
    }
  }

  function buildNodeHints(record) {
    const hints = [];
    if (/click|btn|button|answer|anser|drag|touch|door|lock|key|tap|close|open/i.test(record.name)) hints.push("可疑交互节点");
    if ((record.components || []).some((component) => component.type === "Button" || (component.events || []).length)) hints.push("可点击区域");
    if ((record.components || []).some((component) => component.type === "Label")) hints.push("包含文本");
    return hints;
  }

  function dedupeInteractions(items) {
    const seen = new Set();
    const result = [];
    for (const item of items) {
      const key = [item.path, item.type, item.method, item.evidence].join("|");
      if (seen.has(key)) continue;
      seen.add(key);
      result.push(stripEmpty(item));
    }
    return result;
  }

  function readArray(object, publicKey, privateKey) {
    const value = safeGet(object, publicKey) || safeGet(object, privateKey);
    return Array.isArray(value) ? value : [];
  }

  function readString(object, key) {
    const value = safeGet(object, key);
    return typeof value === "string" ? value : "";
  }

  function readNumber(object, key, fallback) {
    const value = numberValue(safeGet(object, key));
    return value === null ? fallback : value;
  }

  function readBool(object, key, fallback) {
    const value = safeGet(object, key);
    return typeof value === "boolean" ? value : fallback;
  }

  function numberValue(value) {
    return typeof value === "number" && Number.isFinite(value) ? round(value) : null;
  }

  function round(value) {
    return Math.round(value * 1000000) / 1000000;
  }

  function assignIfValue(object, key, value) {
    if (value !== null && value !== undefined && value !== "") object[key] = value;
  }

  function safeGet(object, key) {
    try {
      return object ? object[key] : undefined;
    } catch (_error) {
      return undefined;
    }
  }

  function safeCall(object, method) {
    try {
      if (object && typeof object[method] === "function") return object[method]();
    } catch (_error) {}
    return undefined;
  }

  function stripEmpty(value) {
    if (!value || typeof value !== "object" || Array.isArray(value)) return value;
    const result = {};
    for (const [key, item] of Object.entries(value)) {
      if (item === null || item === undefined || item === "") continue;
      if (Array.isArray(item) && !item.length) continue;
      if (typeof item === "object" && !Array.isArray(item) && !Object.keys(item).length) continue;
      result[key] = item;
    }
    return result;
  }
})()
"""


@dataclass
class BrowserScanResult:
    candidates: list[dict[str, Any]]
    runtime_info: dict[str, Any]
    runtime_layout: dict[str, Any] | None
    cookies: list[dict[str, Any]]
    user_agent: str
    final_url: str


async def manual_level_capture_page(
    url: str,
    profile_dir: Path | None,
    headless: bool,
    wait_ms: int,
    timeout_seconds: int,
) -> BrowserScanResult:
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise RuntimeError("缺少 playwright，请先运行：python -m pip install -r requirements.txt && python -m playwright install chromium") from exc

    if headless:
        raise RuntimeError("--level-capture 需要打开浏览器操作页面，请不要加 --headless。")

    timeout_ms = timeout_seconds * 1000
    async with async_playwright() as playwright:
        if profile_dir:
            context = await playwright.chromium.launch_persistent_context(
                str(profile_dir),
                headless=False,
                viewport={"width": 1280, "height": 900},
            )
        else:
            browser = await playwright.chromium.launch(headless=False)
            context = await browser.new_context(viewport={"width": 1280, "height": 900})

        page = context.pages[0] if context.pages else await context.new_page()
        page.set_default_timeout(timeout_ms)
        captured: dict[str, dict[str, Any]] = {}
        try:
            try:
                cdp = await context.new_cdp_session(page)
                await cdp.send("Network.enable")
                await cdp.send("Network.clearBrowserCache")
                await cdp.send("Network.setCacheDisabled", {"cacheDisabled": True})
                origin = origin_from_url(url)
                if origin:
                    await cdp.send(
                        "Storage.clearDataForOrigin",
                        {
                            "origin": origin,
                            "storageTypes": "appcache,cache_storage,shader_cache,service_workers",
                        },
                    )
                print("已清理/禁用本次浏览器缓存。")
            except Exception:
                print("浏览器缓存清理失败，继续抓取当前会话加载资源。")

            await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            try:
                await page.wait_for_load_state("networkidle", timeout=min(timeout_ms, 15000))
            except Exception:
                pass
            if wait_ms > 0:
                await page.wait_for_timeout(wait_ms)

            baseline = await collect_frame_resources(page)
            baseline_urls = {item["url"] for item in baseline if item.get("url")}

            print("\n浏览器已打开。请先停在选关/进入关卡前的页面。")
            await asyncio.to_thread(input, "准备开始记录后，回到终端按 Enter；然后去网页里选择目标关卡...")
            captured.clear()
            try:
                await page.evaluate("performance.clearResourceTimings && performance.clearResourceTimings()")
            except Exception:
                pass

            def on_response(response) -> None:
                if response.request.method.upper() != "GET":
                    return
                if not response.url.startswith(("http://", "https://")):
                    return
                captured[response.url] = {
                    "url": response.url,
                    "source": response.request.resource_type or "network",
                    "status": response.status,
                }

            page.on("response", on_response)
            await asyncio.to_thread(input, "关卡加载完成后，回到终端按 Enter 停止记录并保存...")
            page.remove_listener("response", on_response)

            final_scan = await collect_frame_resources(page)
            for item in final_scan:
                url_value = item.get("url")
                if url_value and url_value not in baseline_urls:
                    captured.setdefault(url_value, item)

            runtime_layout = await collect_frame_runtime_layout(page)
            user_agent = await page.evaluate("navigator.userAgent")
            cookies = await context.cookies()
            return BrowserScanResult(
                candidates=list(captured.values()),
                runtime_info={"settings": None, "settingsUrl": "", "resourceUrls": [item["url"] for item in captured.values()]},
                runtime_layout=runtime_layout,
                cookies=cookies,
                user_agent=user_agent,
                final_url=page.url,
            )
        finally:
            await context.close()
            await asyncio.sleep(0)


def origin_from_url(url: str) -> str:
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}"


async def collect_frame_resources(page) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for frame in page.frames:
        try:
            result = await frame.evaluate(COLLECT_PAGE_RESOURCES_JS)
            if isinstance(result, dict) and isinstance(result.get("resources"), list):
                candidates.extend(result["resources"])
        except Exception:
            continue
    return candidates


async def collect_frame_runtime_layout(page) -> dict[str, Any]:
    errors: list[str] = []
    fallback: dict[str, Any] | None = None
    for frame in page.frames:
        try:
            result = await frame.evaluate(COLLECT_COCOS_RUNTIME_LAYOUT_JS)
        except Exception as exc:
            errors.append(str(exc))
            continue
        if not isinstance(result, dict):
            continue
        if result.get("available") and result.get("nodes"):
            return result
        fallback = result
    if fallback:
        warnings = list(fallback.get("warnings") or [])
        warnings.extend(error for error in errors[:3] if error)
        fallback["warnings"] = warnings
        return fallback
    return {
        "source": "runtime",
        "available": False,
        "engineVersion": "",
        "engineMajor": "unknown",
        "sceneName": "",
        "nodes": [],
        "interactions": [],
        "warnings": ["Cocos runtime layout was not collected", *errors[:3]],
    }


async def scan_page(
    url: str,
    profile_dir: Path | None,
    headless: bool,
    wait_ms: int,
    timeout_seconds: int,
) -> BrowserScanResult:
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise RuntimeError("缺少 playwright，请先运行：python -m pip install -r requirements.txt && python -m playwright install chromium") from exc

    timeout_ms = timeout_seconds * 1000
    async with async_playwright() as playwright:
        if profile_dir:
            context = await playwright.chromium.launch_persistent_context(
                str(profile_dir),
                headless=headless,
                viewport={"width": 1280, "height": 900},
            )
        else:
            browser = await playwright.chromium.launch(headless=headless)
            context = await browser.new_context(viewport={"width": 1280, "height": 900})

        page = context.pages[0] if context.pages else await context.new_page()
        page.set_default_timeout(timeout_ms)
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            try:
                await page.wait_for_load_state("networkidle", timeout=min(timeout_ms, 15000))
            except Exception:
                pass
            if wait_ms > 0:
                await page.wait_for_timeout(wait_ms)

            candidates: list[dict[str, Any]] = []
            runtime_info = {"settings": None, "settingsUrl": "", "resourceUrls": []}
            for frame in page.frames:
                try:
                    result = await frame.evaluate(COLLECT_PAGE_RESOURCES_JS)
                    if isinstance(result, dict) and isinstance(result.get("resources"), list):
                        candidates.extend(result["resources"])
                except Exception:
                    continue

                if runtime_info.get("settings") or runtime_info.get("settingsUrl"):
                    continue
                try:
                    frame_runtime = await frame.evaluate(COLLECT_COCOS_RUNTIME_INFO_JS)
                    if isinstance(frame_runtime, dict):
                        runtime_info = {
                            "settings": frame_runtime.get("settings"),
                            "settingsUrl": frame_runtime.get("settingsUrl") or "",
                            "resourceUrls": frame_runtime.get("resourceUrls") or [],
                        }
                except Exception:
                    pass

            runtime_layout = await collect_frame_runtime_layout(page)
            user_agent = await page.evaluate("navigator.userAgent")
            cookies = await context.cookies()
            final_url = page.url
            return BrowserScanResult(candidates, runtime_info, runtime_layout, cookies, user_agent, final_url)
        finally:
            await context.close()
            await asyncio.sleep(0)
