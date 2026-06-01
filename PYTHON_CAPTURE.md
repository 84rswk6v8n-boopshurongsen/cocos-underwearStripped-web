# Python Cocos 网页资源抓取工具使用文档

这个工具用于抓取网页游戏资源，重点支持 Cocos Creator 网页项目。它会用 Playwright 打开目标页面，收集页面加载的网络资源，再进一步解析 Cocos settings/config、图片、Spine、prefab、JSON 资产和 JS bundle，并可生成场景结构分析报告。

它的目标不是反编译源码，也不是恢复完整 Cocos 工程，而是把网页项目里能抓到的资源和结构线索整理出来，方便后续人工或 AI/MCP 还原场景。

## 主要功能

- 抓取网页加载的普通资源：JS、CSS、图片、JSON、音频等。
- 解析 Cocos Creator 配置和资源映射。
- 保存 Cocos 图片资源到 `_cocos/<bundle>/...`。
- 提取 prefab JSON 到 `prefabs/<bundle>/...`。
- 提取普通 JSON 资产到 `json-assets/<bundle>/...`。
- 重建 Spine 资源：`.json`、`.atlas`、贴图。
- 支持手动关卡抓取，只记录进入目标关卡期间新增加载的资源。
- 支持按 Cocos 资源名保存图片。
- 支持生成 zip 包。
- 支持离线布局报告：`layout-report.json` 和 `layout-report.md`。
- 支持运行时场景快照：带 URL 抓取时尝试读取 `cc.director.getScene()`，导出真实节点树、组件、Label、Sprite、Button、点击/触摸线索。
- 支持 Cocos Creator 2.x / 3.x 的 best-effort 识别和结构提取。

## 安装

建议使用项目自带虚拟环境或新建虚拟环境。

```bash
cd /Users/shurongsen/Documents/网页逆向

python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m playwright install chromium
```

如果项目里已经有 `.venv`，可以直接使用：

```bash
./.venv/bin/python capture.py --help
```

## 基础用法

```bash
./.venv/bin/python capture.py "https://example.com/game/index.html"
```

默认输出到：

```text
web-capture/
```

常用写法：

```bash
./.venv/bin/python capture.py "https://example.com/game/index.html" \
  --out web-capture-demo \
  --scan-concurrency 6 \
  --download-concurrency 3 \
  --wait-ms 3000 \
  --only all
```

## 参数说明

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `url` | 无 | 目标网页 URL。离线布局分析时可以不传 URL。 |
| `--out <目录>` | `web-capture` | 输出根目录。 |
| `--scan-concurrency <数字>` | `6` | Cocos config 扫描并发数。 |
| `--download-concurrency <数字>` | `3` | 文件下载/保存并发数。 |
| `--timeout <秒>` | `30` | 网络和浏览器操作超时时间。 |
| `--headless` / `--no-headless` | `--no-headless` | 是否无头运行 Chromium。普通抓取可用 headless；手动关卡抓取不能用 headless。 |
| `--profile-dir <目录>` | `.browser-profile` | Playwright 持久浏览器用户数据目录，用于保留 Cookie/登录态。传空字符串可禁用持久 profile。 |
| `--wait-ms <毫秒>` | `3000` | 页面加载后额外等待时间，给游戏继续加载资源。 |
| `--only resources\|cocos\|spine\|all` | `all` | 保存范围。 |
| `--resume` | 关闭 | 兼容保留参数。当前会根据已存在文件大小自动跳过重复文件。 |
| `--level-capture` | 关闭 | 手动关卡抓取：清缓存后打开页面，只记录你进入关卡期间新加载的资源。 |
| `--zip-output <zip路径>` | 空 | 把本次输出目录打包成 zip。 |
| `--clean-out` | 关闭 | 运行前清空 `--out` 目录。适合每个关卡单独打包。 |
| `--flat` | 关闭 | 普通资源直接保存到输出根目录，不按域名/URL 路径分类。 |
| `--cocos-names` | 关闭 | 按 Cocos config 里的资源路径还原图片文件名。 |
| `--extract-layout` | 关闭 | 生成 Cocos 场景结构和交互线索报告。无 URL 时为离线模式；有 URL 时会在抓取后生成报告。 |

## `--only` 保存范围

```bash
--only resources
```

只保存页面直接加载到的普通资源。

```bash
--only cocos
```

只保存 Cocos 映射出来的图片、prefab、JSON 资产等。

```bash
--only spine
```

只处理 Spine 资源。

```bash
--only all
```

保存普通资源、Cocos 图片和 Spine，默认推荐。

## 普通抓取示例

```bash
./.venv/bin/python capture.py \
  "https://battle-game-1301729538.cos.ap-shanghai.myqcloud.com/shaDiaoBaoGengWang/V0/index.html" \
  --out web-capture-shaDiaoBaoGengWang \
  --extract-layout \
  --cocos-names
```

这个命令会：

- 打开目标网页。
- 扫描页面资源。
- 解析 Cocos config。
- 下载普通资源和 Cocos 资源。
- 尝试读取运行时 Cocos 场景。
- 生成 `capture-report.json`、`assets-report.json`、`layout-report.json`、`layout-report.md`。

## 手动关卡抓取

如果网页是选关页面，且你只想抓“进入某个关卡后实际加载的资源”，使用：

```bash
./.venv/bin/python capture.py \
  "https://example.com/game/index.html" \
  --level-capture \
  --out web-capture-level5 \
  --clean-out \
  --flat \
  --zip-output level5.zip \
  --extract-layout \
  --cocos-names
```

流程：

1. 工具会尝试清理/禁用本次浏览器缓存。
2. 浏览器打开目标页面。
3. 先停在选关/进入关卡前的页面。
4. 回终端按 Enter 开始记录。
5. 去浏览器里进入目标关卡。
6. 关卡加载完成后，回终端按 Enter 停止记录并保存。

注意：

- `--level-capture` 必须使用可视浏览器，不能加 `--headless`。
- 这个模式会更适合单关卡抓取。
- 结束记录时会尝试读取当前运行时场景，所以请停在目标关卡画面。

## 离线布局报告

如果已经有抓取输出目录，可以不传 URL，直接生成或重新生成布局报告：

```bash
./.venv/bin/python capture.py \
  --extract-layout \
  --out web-capture-level5
```

会读取：

```text
prefabs/**/*.json
assets-report.json
capture-report.json
_cocos/**/*
所有已保存的 .js 文件
```

输出：

```text
web-capture-level5/layout-report.json
web-capture-level5/layout-report.md
```

如果 `capture-report.json` 里已经保存了运行时快照，报告会优先使用运行时节点树；否则使用离线 prefab 解析。

## 运行时场景快照

带 URL 抓取时，工具会尝试在页面中读取 Cocos runtime：

```text
cc / cclegacy
cc.director.getScene()
```

如果成功，会提取：

- 引擎版本：`engineVersion` / `engineMajor`。
- 场景名。
- 节点树：name、path、parent、children、active、siblingIndex。
- Transform：position、scale、rotation、euler、quaternion、worldPosition。
- UITransform：size、anchor。
- 组件：Label、Sprite、Button、UITransform、Widget、Layout、Mask、Animation、Skeleton、自定义脚本组件摘要。
- 交互：Button clickEvents、touch/click/mouse 监听线索。

运行时快照会写入：

```text
capture-report.json -> cocos.runtimeLayout
```

布局报告会显示：

```text
layoutSource: runtime
runtimeAvailable: true
```

如果页面没有暴露 Cocos runtime、场景没加载完成，或读取失败，工具不会中断抓取，会自动降级到离线 prefab/JS 分析。

## 输出目录说明

常见输出结构：

```text
web-capture-level5/
  capture-report.json
  assets-report.json
  layout-report.json
  layout-report.md
  prefabs/
    <bundle>/
      ...
  json-assets/
    <bundle>/
      ...
  _cocos/
    <bundle>/
      ...
  spine/
    <spine-name>/
      <spine-name>.json
      <spine-name>.atlas
      *.png
  <普通网页资源>
```

### `capture-report.json`

抓取总报告，包含：

- 原始 URL 和最终 URL。
- 普通资源列表。
- Cocos config 解析结果。
- Cocos 图片、Spine、资产摘要。
- 运行时场景快照 `cocos.runtimeLayout`。
- 保存统计和失败信息。

### `assets-report.json`

Cocos 资产报告，包含：

- prefab 输出路径。
- JSON 资产输出路径。
- 图片/Spine 资产映射。
- import/config 相关线索。

### `layout-report.json`

结构化场景报告，适合继续给 Codex/AI/MCP 使用，包含：

- `engineGuess`：Cocos 2.x/3.x 判断。
- `layoutSource`：`runtime` 或 `offline-prefab`。
- `runtimeAvailable`：是否成功读取运行时场景。
- `prefabs` 或 runtime scene 节点树。
- 节点 position、scale、rotation、size、anchor。
- Label 文本。
- Sprite/SpriteFrame 线索。
- Button 事件。
- 可疑交互节点。
- JS bundle 命中片段。

### `layout-report.md`

面向人阅读的场景分析报告，包含：

- 引擎版本判断。
- 节点树。
- 交互线索。
- 可疑点击/拖拽区域。
- JS hints 摘要。

## `--flat` 输出模式

默认情况下，普通网页资源会按域名和 URL 路径保存，例如：

```text
web-capture/<host>/<url-path>
```

使用 `--flat` 后，普通资源会尽量直接保存到输出根目录：

```bash
./.venv/bin/python capture.py "https://example.com/game/index.html" \
  --out web-capture-level5 \
  --flat
```

重名文件会自动追加短 hash，避免覆盖。

`--flat` 常用于单关卡打包，目录更短，更方便交给 AI/MCP 分析。

## `--cocos-names` 命名模式

开启后，工具会尽量按 Cocos config 中的资源路径命名图片：

```bash
./.venv/bin/python capture.py "https://example.com/game/index.html" \
  --out web-capture-level5 \
  --cocos-names
```

这有助于后续根据图片名、Sprite 名、节点名匹配资源。

注意：即使图片文件名被还原，新的 Cocos 项目里仍然需要重新导入图片并绑定新的 SpriteFrame。原网页里的 UUID 不能直接当成新项目资源 UUID 使用。

## zip 打包

```bash
./.venv/bin/python capture.py "https://example.com/game/index.html" \
  --out web-capture-level5 \
  --zip-output level5.zip
```

会把 `--out` 目录整体打包成 zip，方便提交给 Codex、MCP 或其他机器。

## 推荐命令模板

### 抓完整网页项目

```bash
./.venv/bin/python capture.py \
  "https://example.com/game/index.html" \
  --out web-capture-full \
  --extract-layout \
  --cocos-names
```

### 抓单个关卡并打包

```bash
./.venv/bin/python capture.py \
  "https://example.com/game/index.html" \
  --level-capture \
  --out web-capture-level5 \
  --clean-out \
  --flat \
  --zip-output level5.zip \
  --extract-layout \
  --cocos-names
```

### 只重新生成布局报告

```bash
./.venv/bin/python capture.py \
  --extract-layout \
  --out web-capture-level5
```

### 无头抓取

```bash
./.venv/bin/python capture.py \
  "https://example.com/game/index.html" \
  --headless \
  --out web-capture-headless
```

注意：`--level-capture` 不能和 `--headless` 一起使用。

## 给 Codex/MCP 还原 Cocos 场景时的建议

推荐把以下文件一起交给 Codex/MCP：

```text
layout-report.json
layout-report.md
capture-report.json
assets-report.json
_cocos/
prefabs/
json-assets/
```

建议流程：

1. 先读取 `layout-report.json`，判断 `engineGuess`、`layoutSource`、`runtimeAvailable`。
2. 如果 `layoutSource` 是 `runtime`，优先按 runtime 节点树还原。
3. 如果只有 `offline-prefab`，要谨慎处理父子关系，并结合 `layout-report.md`。
4. 先创建节点层级和 UITransform。
5. 再挂 Label、Sprite、Button。
6. Sprite 不要直接使用原网页 UUID；需要把抓取图片导入当前 Cocos 项目后，重新绑定项目内真实 SpriteFrame。
7. Button 事件只做占位和线索记录，不要声称恢复了完整源码逻辑。

## 常见问题

### 为什么 `SpriteFrame` 显示 Missing Asset？

因为原网页 Cocos 工程里的 `spriteUuid` 不能直接用于新 Cocos 项目。新项目导入图片后会生成新的资源 UUID。需要建立映射：

```text
原始 spriteUuid / resolvedAsset / 图片名
  -> 当前 Cocos 项目中导入后的 SpriteFrame
```

然后重新绑定 `cc.Sprite.spriteFrame`。

### 为什么离线解析出来的节点层级和真实 Cocos 层级不完全一致？

Cocos prefab/import JSON 可能是压缩数组格式，不同 2.x/3.x 小版本字段差异很大。离线解析是 best-effort。带 URL 抓取时，如果能读取运行时场景，`layoutSource: runtime` 的结果通常更准确。

### 为什么没有抓到某些关卡资源？

可能资源是在进入关卡后才加载的。使用 `--level-capture`，并在进入目标关卡前后按提示开始/停止记录。

### 可以直接还原 TypeScript 源码吗？

不可以。工具只提取资源、场景结构、组件和 JS 线索，不反编译 TypeScript 源码。

### 可以直接生成 Cocos prefab 吗？

不建议。更稳的方式是使用 `layout-report.json` 作为中间格式，让 Codex/MCP 在 Cocos 项目中逐步创建节点、组件和资源绑定。

## 注意事项

- 不要提交 `.browser-profile/`、`.venv/`、抓取输出目录或 zip 到源码仓库。
- 带账号登录的网站建议使用默认 `.browser-profile` 保留登录态。
- 如果页面加载慢，可以增大 `--wait-ms`。
- 如果 Cocos config 扫描不完整，可以增大 `--scan-concurrency` 或改用 `--level-capture`。
- 生成的报告是辅助还原用，不代表完整工程。
