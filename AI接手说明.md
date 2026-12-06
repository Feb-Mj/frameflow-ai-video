# 给下一位 AI 的接手与方案执行说明

本文档是**唯一**的接手执行手册与标准操作流程（SOP）。工作区红线与文件白名单以 `/Users/majian/视频流/AGENTS.md` 为准；待解决的全部缺陷（已完成的 G1～G20 与本轮新审出的 **B1～B12**）与升级方案（已完成的 M1～M5 与下一阶段 **M6**）以 `待完成与后续执行清单.md` 为准；架构与数据库演进记录以 `迭代升级说明.md` 为准。

---

## 一、当前交付基线（接手前必读）

- **代码与数据状态**：应用版本 `v0.3.2`，M1～M6 及 `v0.3.2` 全量审查检出的 16 项实操缺陷与体验优化已全部实现，28 个隔离回归与 `--guard` 全部通过，数据库 `schema_version=2`。真实库迁移前备份在 `backups/2026-12-06-v0.1.1/` 与 `backups/2026-12-06-v0.1.1-media/`。真实用户数据位于 `data/frameflow.sqlite3` 与 `data/media/`（当前含示例项目“一杯咖啡的清晨”，严禁清空或拿真实库跑测试）。
- **本轮交付总结（v0.3.2）**：修复了编剧/分镜/预检上下文注入与 Markdown JSON 围栏解析、视觉预检 MP4 回退关键帧、项目复制参考图独立克隆与移除参考图、全归档启动兜底、`roles_bulk` 与 `default_roles`/`model_defaults` 双向同步、`worker` 回调容错/轮询指数退避/提交前 0 元失败重试/取消通知、`cloud_media` 异步生图与 `extra_headers`、远程切本地清旧凭据、`probe_media` 读取 `ffprobe_path`、`render.py` 帧率/混音/字幕转义、故事板连播防叠音与停止按钮、任务中心三维筛选与批次实时总价试算，并加固了根目录 `启动视频工作台.command` 的 `frameflow` 标识核验。
- **运行环境**：macOS 本地独立运行，仅需 Python 3.9+ 标准库（系统 `/usr/bin/python3` 3.9.6 已实测通过），监听 `http://127.0.0.1:8765`；唯一双击启动入口为外层 `/Users/majian/视频流/启动视频工作台.command`（已校验 `/api/health` 返回 `"frameflow"` 标识后自动打开浏览器）。本机当前无 `ffmpeg`/`ffprobe`/`Homebrew`；`/usr/bin/say` 已真实合成 WAV 通过回归，`/usr/local/bin/ollama` 存在但未启动。云端 API Key 未配置。
- **Git 现状提示**：已通过 `--release v0.3.2` 维护本地最近 3 个版本（`v0.2.0`、`v0.3.1`、`v0.3.2`）；因本地与 `origin/main` 分叉，推送需待用户明确确认后再执行 `--release` 给出的同步指令。
- **已生效的硬门禁（切勿绕过）**：
  1. **目录与文件白名单门禁**：`test_workflow.py` 内置 `check_workspace_hygiene()`，外层只允许 `AGENTS.md`、`启动视频工作台.command` 与本主项目目录；主项目文档锁定 6 份（`README.md` 为 <=15 行静态首页禁改，其余只改既有 5 份归口文档），代码入口锁定 `AGENTS.md` 第 13 条列表。任何私自新建的 `.md`、平行脚本、`*2.*`、`*副本*` 都会直接令回归与提交报错失败。
  2. **固定测试沙盒**：`test_workflow.py` 固定覆写单一目录 `_tmp/latest-regression/`，严禁改回随机后缀目录。
  3. **Git 提交与三版本保留门禁**：本地 `.git/hooks/pre-commit` 强制拦截非白名单文件、敏感数据与未同步更新 `AI台账.md` 的提交；`pre-push` 与 `.github/workflows/retain-3-versions.yml` 强制保证本地 `main` 分支、标签与 GitHub Releases **最多只保留最近 3 个正式版本**。

---

## 二、标准接手执行步骤（严格按此顺序操作）

### 第 1 步：开工自检、激活钩子与跑通基线回归

接手后不改任何代码前，先依次执行以下命令确认门禁与基线健康：

```bash
# 1. 确保本地 Git 提交/推送门禁钩子处于激活状态，并校验当前工作区零违规文件
python3 -B "/Users/majian/视频流/2026-12-05-AI视频工作台/test_workflow.py" --install-hooks
python3 -B "/Users/majian/视频流/2026-12-05-AI视频工作台/test_workflow.py" --guard

# 2. 运行隔离回归测试（28个用例，测试产物仅覆写 _tmp/latest-regression/）
python3 -B "/Users/majian/视频流/2026-12-05-AI视频工作台/test_workflow.py"

# 3. 可选前端语法检查（若当前环境装有 node）
command -v node >/dev/null 2>&1 && node --check "/Users/majian/视频流/2026-12-05-AI视频工作台/web/app.js" || echo "未安装 node，跳过语法检查"
```

> **沙箱提示**：`test_workflow.py` 会在 `127.0.0.1` 随机端口启动隔离 HTTP 服务；若你的执行沙箱禁止绑定本地端口导致 `URLError: Operation not permitted`，请放行本地回环端口后重跑，**严禁删改测试逻辑绕过**。

开工前用不超过三句话向用户说明本轮拟修改的文件清单及“无不可逆操作”。

### 第 2 步：按依赖顺序执行 `待完成与后续执行清单.md` 的 M6-1 → M6-5 方案

不要推倒重做已完成的 M1～M5 与 `v0.3.0` 模型库底座；严格按以下先后依赖推进 **M6（v0.3.1 自助式云端 API 与本地模型全协议接入中心）**：

1. **M6-1（先止血修高危漏洞）**：
   - 修复 `server.py` 的 `model_mutation()`：先固定 `model_id` 并完整通过 `validate_model_payload()` 后再调用 `write_model_key()`，彻底消除 Keychain ID 错配与校验失败污染钥匙串；`POST /api/model-keys` 更新后重置 `connection_status="untested"` 并支持删除钥匙串项；
   - 新增 `POST /api/models/restore`；重做默认模型 UI 为顶部「6 岗位默认模型总览条」（可取消默认、支持一模型多岗位默认），解除单模型默认后无法归档死锁；
   - 修复 `models()` 重复 `id="model-${r.id}"`、`save-default-roles` 丢 `model_id`、`batch` 单日限额漏算 `review` 多镜头与 `count` 校验顺序、`ingest_worker_result()` 原子 `.part` 落盘与 `assets` 并发增量保存、`worker.py` 区分发包前 `PreSubmitError` 与发包后 `unknown_submit`、`redact_secret_text` 补遮盖 `sk-...`、`case "upload"` 补传 `"candidate"` 恢复按钮多选，以及清理过时 v0.1 文案。
2. **M6-2（全协议打通：补齐视频、macOS 配音与局域网本地模型）**：
   - 在模型库中同时开放 `openai_compat`（`text/image/audio/review`）、`cloud_media`（`image/video/audio`，彻底补齐动态镜头 VIDEO 与自定义异步媒体 API）、`macos_say`（`local/audio`，自动扫描 `/usr/bin/say -v '?'` 音色）；
   - 修复 `openai_compat.py` 与 `cloud_media.py` 模型名优先级为 `job.get("model") or self.config.get("model")`，`test_connection()` 校验目标模型是否真实存在（防止 Ollama 空库假通过），`cloud_media.py` 支持本地免 Key、透传 `seed/ratio/size`、全路径错误处理与脱敏；
   - `validate_model_endpoint` 使用标准库 `ipaddress` 对 `access="local"` 放行回环与私网局域网地址（`10/8`、`172.16/12`、`192.168/16`、`*.local`），公网 `remote` 维持强制 HTTPS。
3. **M6-3（自助接入中心 UI 与探测/预算入口）**：
   - 新增 `GET /api/models/presets`（云端常用预设 + 本地模型预设，无真实密钥）、`POST /api/models/discover`（保存前实时探测连通并拉取模型/音色清单，临时 Key 仅驻内存绝不落盘/写日志）、`GET /api/system/runtime` 与 `POST /api/settings/limits`（查看本机 `Ollama/say/ffmpeg` 状态并在页面配置单日预算与 `ffmpeg_path`）；
   - 升级「模型岗位」页：顶部环境条与「添加云端 API / 添加本地模型 / 一键扫描本机模型 / 预算与 FFmpeg 设置」入口；双标签向导弹窗支持“选预设 → 填 Key（直写钥匙串）→ 拉取模型点选 → 测试并保存”；6 个岗位卡片支持一键试跑测试（含旧 `config.local.json` 兼容测试）与快捷切换 API 自动执行。
4. **M6-4（全量回归与零泄露验收）**：在 `test_workflow.py` 中补齐 M6-1～M6-3 的隔离回归用例（Mock HTTP 模拟云端/Ollama/异步视频 + 本机真实 `say` + Keychain mock），确保全量回归、`--guard`、`node --check` 100% 通过，且数据库/接口/任务包/ZIP/日志零密钥残留。
5. **M6-5（文档同步与三版本发版）**：应用版本升至 `0.3.1`（数据库保持 `schema_version=2`），更新 `使用说明.md`（写清用户自助接入云端 API 与本地模型的完整步骤）、勾选清单并记录 `AI台账.md`，再执行 `--release v0.3.1`。

### 第 3 步：文件记录、版本打包与 GitHub 推送（严格保留最近 3 个版本）

1. **台账同步（硬拦截）**：每新建、修改或经用户确认移入废纸篓一个文件，必须立即在 `AI台账.md` 追加一行；漏记台账时 `.git/hooks/pre-commit` 会直接拒绝提交。**严禁使用 `--no-verify` 绕过钩子！**
2. **里程碑版本打包（自动维持最多 3 个版本）**：
   当完成 M6 交付并跑通全量回归与门禁检查后，统一执行内置版本打包命令（不要手工乱堆零碎提交直接推送）：
   ```bash
   cd "/Users/majian/视频流/2026-12-05-AI视频工作台"
   python3 -B test_workflow.py
   python3 -B test_workflow.py --guard
   python3 -B test_workflow.py --release v0.3.1 "交付v0.3.1自助式云端API与本地模型接入中心"
   ```
   - `--release` 会自动校验白名单、排除 `data/`/`_tmp/`/`config.local.json` 等非入库文件，将当前完整交付生成 1 个干净的版本提交并打标签，同时自动将本地 `main` 分支提交历史与 `v*` 标签裁剪为**最近 3 个版本**（第 4 个及更早版本自动淘汰）。
3. **同步到 GitHub 远端仓库**：
   推送涉及重写/同步已分叉的远端三版本窗口，必须先向用户交代推送命令与影响范围并获明确确认后再执行 `--release` 给出的推送指令。推送到达 GitHub 后，`.github/workflows/retain-3-versions.yml` 会自动同步 Release 并删除超出最近 3 个版本的久远 Release 与标签。

---

## 三、现行代码核心结构与 API 速查（v0.3.2）

- **模型库（v0.3.2）**：`settings.model_library` 保存全局模型，`settings.model_defaults` 与 `settings.default_roles` 双向同步保存岗位默认模型；不升 schema。模型字段含 access(remote/local)、protocol(`openai_compat`/`cloud_media`/`macos_say`)、endpoint、model、capabilities、key_ref、连接状态及 `cloud_media` 专属 `poll_endpoint`/`extra_headers` 等。原始 Key 只进钥匙串，远程切本地自动清除旧 `key_ref`，API 仅返回 `key_ready`/`auth_mode`；已存 Key 不回传，临时探测 Key 仅驻内存绝不落盘。
- **模型接口（已全部落地）**：`GET /api/models`、`GET /api/models/presets`、`POST /api/models/discover`、`POST /api/models/create|update|archive|restore`、`POST /api/models/test`、`POST /api/models/defaults`、`POST /api/model-keys`（支持更新与删除）、`GET /api/system/runtime`、`POST /api/settings/limits`。归档模型被默认、默认岗位、项目岗位或未终结任务引用时返回 409。
- **调用兼容与队列健壮性**：岗位绑定 `model_id`，任务冻结 `provider_snapshot`。`worker.py` 通过 `provider_for_job(job)` 优先按快照解析，支持异步轮询指数退避与完成回调异常兜底，发包前错误抛出 `PreSubmitError`（记 0 费用 `failed`，支持在任务中心一键重试入队，不占 `unknown`），取消运行中任务尽力调用 `provider.cancel()`，旧任务仍按 `provider` 走 `config.local.json`。
- **协议覆盖**：`openai_compat`（编剧/分镜上下文注入、视觉预检视频自动回退关键帧、生图/配音）、`cloud_media`（同步/异步生图、异步视频、配音、`extra_headers` 自定义请求头与 `{task_id}` 校验）、`macos_say`（零成本本机音色扫描配音），支持本机回环与私网局域网服务。


- **当前表结构（schema 2）**：`meta(key,value)`、`projects(id,name,updated_at,summary_json,document)`、`jobs(...)`、`assets(...)`、`settings(key,value)`。jobs/assets 独立读写，不再随项目编辑全表重写。
- **核心接口**：
  - `GET /api/health`：健康状态、版本、数据目录与 `local-dual` 模式；`GET /api/budget`：全库当日三态费用与限额。
  - `GET /api/projects`、`POST /api/projects`（`copy_from` 独立克隆参考图文件与资产 ID）、`GET /api/projects/{id}`：项目列表、新建与详情（含派生 `binding_valid`、`cost_summary`）。
  - `POST /api/projects/{id}/{action}`（JSON 必带 `rev`，冲突返 `409`）：支持任务书、`remove_reference`、脚本、分镜编排、岗位/`roles_bulk`、批次、任务状态（含零扣费失败重试 `queued`）、候选评分/采用/归档、多轨/BGM、文本结果保存/预览/应用（自动剥离 `<think>` 与 Markdown 围栏）、审核等动作。
  - `POST /api/projects/{id}/upload?name=...&rev=...&target=candidate|final|reference|bgm&shot_id=...&job_id=...`：流式上传。
  - `GET /api/projects/{id}/tasks`（任务包 v2）、`/subtitles`（SRT）、`/export`（ZIP 交接包）、`GET /media/asset_xxxx.ext`（支持 HTTP Range）。
  - `POST /api/projects/{id}/render`：确认后本地渲染；执行期间不持全局锁，回写前校验 `rev` 与 `cut_revision`。

---

## 四、可直接复制发给下一位 AI 的开工提示词

> 请接手 `/Users/majian/视频流/` 内的独立本地 AI 视频工作台（FrameFlow），当前基线为 `v0.3.2`（M1～M6 及 `v0.3.2` 全部 16 项实操缺陷修复与体验优化已完成，28 项隔离回归通过，数据库 `schema_version=2`）。不要重做已完成的 M1～M6 与 `v0.3.2`。
> 1. 先完整阅读 `/Users/majian/视频流/AGENTS.md`，再读 `2026-12-05-AI视频工作台/AI接手说明.md`、`待完成与后续执行清单.md` 和 `迭代升级说明.md`，对照现有 `server.py`、`worker.py`、`render.py`、`providers/`、`web/` 与 `test_workflow.py`。
> 2. 所有开发、测试与说明必须在 `/Users/majian/视频流/` 内完成，严禁新建白名单外的 `.md` 文档、平行脚本或副本目录（`test_workflow.py --guard` 与 Git 钩子会硬拦截违规文件与漏记 `AI台账.md` 的提交，严禁 `--no-verify`）。保护好 `data/` 真实用户数据，不要擅自清理 `_tmp/` 既有日志，回归测试只覆写 `_tmp/latest-regression/`。
> 3. 先执行 `AI接手说明.md` 第二节第 1 步的自检与 28 项回归命令，再根据用户的实际扩展需求（如对接新云端平台、接入真实 `ffmpeg` 后验证实拍成片、项目包安全回导等）推进，改后同步补齐回归测试与 `AI台账.md`。
> 4. 里程碑完成后使用 `python3 -B test_workflow.py --release vX.Y.Z "..."` 打包版本（保持本地与 GitHub 最近 3 个版本），推送前须先与我确认。
