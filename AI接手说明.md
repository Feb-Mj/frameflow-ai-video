# 给下一位 AI 的接手与方案执行说明

本文档是**唯一**的接手执行手册与标准操作流程（SOP）。工作区红线与文件白名单以 `/Users/majian/视频流/AGENTS.md` 为准；待解决的全部缺陷（G1～G20）与五阶段升级方案（M1～M5）以 `待完成与后续执行清单.md` 为准；架构与数据库演进记录以 `迭代升级说明.md` 为准。

---

## 一、当前交付基线（接手前必读）

- **代码与数据状态**：应用版本 `v0.2.0`，M1～M5 已全部实现并通过 20 个隔离回归；数据库 `schema_version=2`。真实库迁移前备份在 `backups/2026-12-06-v0.1.1/` 与 `backups/2026-12-06-v0.1.1-media/`。真实用户数据位于 `data/frameflow.sqlite3` 与 `data/media/`（当前含示例项目“一杯咖啡的清晨”，严禁清空或拿真实库跑测试）。
- **运行环境**：macOS 本地独立运行，仅需 Python 3.9+ 标准库（系统 `/usr/bin/python3` 3.9.6 与高版本 Python 均已实测通过），监听 `http://127.0.0.1:8765`；唯一双击启动入口为外层 `/Users/majian/视频流/启动视频工作台.command`（已支持检测 8765 已运行时直接打开浏览器）。本机当前无 `ffmpeg`/`ffprobe`/`Homebrew`；`/usr/bin/say` 已真实合成 WAV 通过回归，`/usr/local/bin/ollama` 存在但未启动。云端 API Key 未配置。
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

# 2. 运行隔离回归测试（20个用例，测试产物仅覆写 _tmp/latest-regression/）
python3 -B "/Users/majian/视频流/2026-12-05-AI视频工作台/test_workflow.py"

# 3. 可选前端语法检查（若当前环境装有 node）
command -v node >/dev/null 2>&1 && node --check "/Users/majian/视频流/2026-12-05-AI视频工作台/web/app.js" || echo "未安装 node，跳过语法检查"
```

> **沙箱提示**：`test_workflow.py` 会在 `127.0.0.1` 随机端口启动隔离 HTTP 服务；若你的执行沙箱禁止绑定本地端口导致 `URLError: Operation not permitted`，请放行本地回环端口后重跑，**严禁删改测试逻辑绕过**。

开工前用不超过三句话向用户说明本轮拟修改的文件清单及“无不可逆操作”。

### 第 2 步：按依赖顺序执行 `待完成与后续执行清单.md` 的 M1 → M5 方案

必须严格遵循以下技术先后依赖，禁止跳步乱改：

1. **M1～M5 已全部完成，不要重复造轮子**：前端保持多行格式，`refreshJobsView()` 已增量刷新任务行；schema 2 已迁移；jobs 不再全表重写，队列回调不会把 `asset_id` 覆空。
2. **并发与文本结果红线**：`worker.py` 完成回调必须返回最新任务；`save_project()` 只新增或单行更新 jobs；队列读写持 `LOCK`。分镜结果必须 JSON 数组逐条校验，应用前预览，多余结果追加，不得用 `zip()` 静默丢弃。
3. **M2/M3 已闭环**：默认岗位、项目复制、画风锚点、分镜增插复制归档、多轨/BGM、文本回填、媒体探测/校时、故事板连播、流式上传、可读轨道导出、灯箱/A-B、拖拽多选、项目归档均已实现。
4. **M4 已闭环**：OpenAI 兼容本地 Ollama 免 Key、review 图片 Base64、cloud_media 关键帧与点号路径、macOS say 真实试音、钥匙串、持久队列、付费确认、全库单日限额与三态费用均已实现。Mock HTTP 与 say 已实测；真实云端 Key 仍未配置。
5. **M5 已按条件验收**：`render.py` 支持图片 loop、视频 stream_loop/trim、逐镜配音/静音、BGM 混音、可选字幕、H.264/AAC、渲染不阻塞服务与冲突保护；假 ffmpeg/ffprobe 完整入库绑定已通过。本机无 ffmpeg，真实编码样片未实测，不得把模拟结果写成真实编码成功。

### 第 3 步：文件记录、版本打包与 GitHub 推送（严格保留最近 3 个版本）

1. **台账同步（硬拦截）**：每新建、修改或经用户确认移入废纸篓一个文件，必须立即在 `AI台账.md` 追加一行；漏记台账时 `.git/hooks/pre-commit` 会直接拒绝提交。**严禁使用 `--no-verify` 绕过钩子！**
2. **里程碑版本打包（自动维持最多 3 个版本）**：
   当完成里程碑交付（如 `v0.1.2` 或完整交付 `v0.2.0`），跑通全量回归与门禁检查后，统一执行内置版本打包命令（不要手工乱堆零碎提交直接推送）：
   ```bash
   cd "/Users/majian/视频流/2026-12-05-AI视频工作台"
   python3 -B test_workflow.py
   python3 -B test_workflow.py --guard
   python3 -B test_workflow.py --release v0.2.0 "交付v0.2.0双模直接可用工作台"
   ```
   - `--release` 会自动校验白名单、排除 `data/`/`_tmp/`/`config.local.json` 等非入库文件，将当前完整交付生成 1 个干净的版本提交并打标签，同时自动将本地 `main` 分支提交历史与 `v*` 标签裁剪为**最近 3 个版本**（第 4 个及更早版本自动淘汰）。
3. **同步到 GitHub 远端仓库**：
   按 `--release` 输出的实际命令推送（其中包含 `main`、当前保留标签和需要删除的旧标签参数）。推送到达 GitHub 后，仓库内的 `.github/workflows/retain-3-versions.yml` 会自动创建对应 GitHub Release，并自动删除 GitHub 上超出最近 3 个版本的久远 Release 与标签。

---

## 三、现行代码核心结构与 API 速查（v0.2.0）

- **当前表结构（schema 2）**：`meta(key,value)`、`projects(id,name,updated_at,summary_json,document)`、`jobs(...)`、`assets(...)`、`settings(key,value)`。jobs/assets 独立读写，不再随项目编辑全表重写。
- **核心接口**：
  - `GET /api/health`：健康状态、版本、数据目录与 `local-dual` 模式；`GET /api/budget`：全库当日三态费用与限额。
  - `GET /api/projects`、`POST /api/projects`、`GET /api/projects/{id}`：项目列表、新建与详情（含派生 `binding_valid`、`cost_summary`）。
  - `POST /api/projects/{id}/{action}`（JSON 必带 `rev`，冲突返 `409`）：支持任务书、脚本、分镜编排、岗位、批次、任务状态、候选评分/采用/归档、多轨/BGM、文本结果保存/预览/应用、审核等动作。
  - `POST /api/projects/{id}/upload?name=...&rev=...&target=candidate|final|reference|bgm&shot_id=...&job_id=...`：流式上传。
  - `GET /api/projects/{id}/tasks`（任务包 v2）、`/subtitles`（SRT）、`/export`（ZIP 交接包）、`GET /media/asset_xxxx.ext`（支持 HTTP Range）。
  - `POST /api/projects/{id}/render`：确认后本地渲染；执行期间不持全局锁，回写前校验 `rev` 与 `cut_revision`。

---

## 四、可直接复制发给下一位 AI 的开工提示词

> 请接手 `/Users/majian/视频流/` 内的独立本地 AI 视频工作台（FrameFlow），把它按既定方案完整升级到“我打开就能直接投入使用的 v0.2.0 双模可用水平”。
> 1. 严格阅读 `/Users/majian/视频流/AGENTS.md`，再读 `2026-12-05-AI视频工作台/AI接手说明.md`、`待完成与后续执行清单.md` 和 `迭代升级说明.md`，对照现有 `server.py`、`web/` 与 `test_workflow.py`。
> 2. 所有开发、测试、备份、迁移和说明必须在 `/Users/majian/视频流/` 内完成，严禁新建任何白名单外的 `.md` 文档、平行脚本或副本目录（`test_workflow.py --guard` 与 Git 钩子会硬拦截违规文件与漏记 `AI台账.md` 的提交，严禁 `--no-verify`）。保护好 `data/` 真实用户数据，测试只用固定沙盒 `_tmp/latest-regression/`。
> 3. 先执行 `AI接手说明.md` 第二节第 1 步的自检与回归命令，然后严格按 `待完成与后续执行清单.md` 第三节的 **M1 → M2 → M3 → M4 → M5** 顺序逐项实现、补齐隔离回归用例并勾选清单、实时追加 `AI台账.md`（数据库升级 schema 2 前必须先备份到 `backups/` 并在 `_tmp/` 演练无损迁移）。
> 4. 全部验收通过后，按 `AI接手说明.md` 用 `python3 -B test_workflow.py --release v0.2.0 "..."` 打包版本（保持 GitHub 与本地只保留最近 3 个版本），最后向我汇报改动文件清单、验证结果及我上手使用的第一步操作。
