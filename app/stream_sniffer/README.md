# 网页资源嗅探工作台 (`app/stream_sniffer`)

基于开源项目 **[rumoii/streamfirefly](https://github.com/rumoii/streamfirefly)**（MIT 许可证，见 [LICENSE_STREAMFIREFLY.txt](LICENSE_STREAMFIREFLY.txt)）的探测与规则思想移植实现，作为 `link-downloader` 的桌面端内置独立模块运行，无需安装额外浏览器扩展或第三方 Python 依赖。

## 架构与功能

- **`models.py`**：媒体候选模型（`MediaCandidate`）、内联清单（`InlineManifest`）、内存态 AES-128 密钥（`AesKeyCandidate`）以及识别/提取规则数据结构；实现了与 StreamFirefly 一致的候选合并优先级（MIME 优先度、`Content-Range` vs `Content-Length`、请求头与封面保留）。
- **`rules.py`**：移植 StreamFirefly 的 `shared/discovery.ts` 与 `shared/extraction.ts`，支持排除优先的站点/后缀/MIME/正则/大小过滤规则、规则调试解释器、假阳性命名空间路径过滤，以及 `$0`–`$99` 捕获组 URL 提取（支持 URL 解码与相对地址解析，配置保存在 `settings.extra['stream_sniffer']`）。
- **`probes.py`**：适配 StreamFirefly 的页面探针（`page-probe.js`、`page-probe-advanced.js`、`content.js`），通过 CDP `Runtime.addBinding` 向 Python 上报：
  - `fetch` / `XMLHttpRequest` / `URL.createObjectURL(Blob)` / 内联 `<script>` / `data:...;base64,...` 中的媒体地址与内存级 HLS/DASH 清单
  - 资源时序回补（`performance.getEntriesByType('resource')`）与当前正在播放视频焦点识别
  - **深度搜索**：拦截 `JSON.parse`、`atob`、`TextDecoder.decode`、`Response.arrayBuffer`、`String.fromCharCode`、`Array.prototype.join` 与同源 `Worker`，捕捉脚本动态拼装的 `#EXTM3U` / `<MPD>` 与疑似 AES-128 密钥（仅保留在内存）
  - **元素拾取**：Shadow DOM 穿透高亮拾取器，直接点击页面视频/音频/图片精准锁定资源
- **`manifest_server.py`**：仅监听 `127.0.0.1` 随机端口的本地回环清单服务器，支持将内存捕获的内联 HLS/DASH 清单与可选 AES-128 密钥注入并交给 `yt-dlp` 下载核心解析。
- **`engine.py`**：基于 `app/browser.py` CDP 会话的嗅探引擎，支持可视浏览器与后台无界面双模式，自动归并 HLS 主/子播放列表与 MSE/TS 分片模板，支持动态开关深度搜索、暂停/继续与规则重评估。
- **`ui_studio.py`**：集成到主窗口侧边栏的「资源嗅探」工作台页面与规则设置对话框。

## 保持与上游仓库 (`MoyerZhang-Claude/link-downloader`) 可合并的 Git 工作流

本功能全部代码隔离在 `app/stream_sniffer/` 与 `tools/test_stream_sniffer.py`，仅在 `app/gui.py`、`app/sidebar.py`、`app/results_page.py` 保留极简的 `# [stream-sniffer]` 挂钩，未改动 `requirements.txt`、`constraints.txt`、`build.spec`、`app/config.py` 或 `notices/`。

日常同步上游并更新本分支的标准三步流程：

```powershell
# 1. 切换回主分支并拉取上游最新代码
git checkout main
git pull upstream main
git push origin main

# 2. 切回功能分支并变基（或 merge）到最新上游 main
git checkout feat/stream-sniffer
git rebase main
# 如需合并式同步，也可用：git merge main

# 3. 如仅在 3 个挂钩处有少量上下文冲突，按 # [stream-sniffer] 标记保留挂钩即可
```
