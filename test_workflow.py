#!/usr/bin/env python3
"""FrameFlow API regression suite + workspace anti-proliferation & 3-version release gate.

Usage:
  python3 -B test_workflow.py                        # Run all isolated regression + hygiene tests
  python3 -B test_workflow.py --guard [--staged]     # Validate file whitelist (and staged commit rules)
  python3 -B test_workflow.py --install-hooks        # Install local .git/hooks/pre-commit & pre-push
  python3 -B test_workflow.py --release vX.Y.Z "msg" # Fold version commit & keep latest 3 versions/tags
"""
import argparse
import base64
import copy
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import wave
import render
from worker import Worker
from providers.base import ProviderError
from providers.cloud_media import CloudMediaProvider, get_path
from providers.macos_say import MacSayProvider
from providers.openai_compat import OpenAICompatProvider
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.parse
import urllib.request
import zipfile

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent
WORKSPACE = ROOT.parent
TEST_DIR = ROOT / "_tmp" / "latest-regression"

# .DS_Store is macOS metadata, gitignored and never a deliverable; allow it so
# Finder browsing does not fail the content whitelist.
ALLOWED_WORKSPACE_ITEMS = {
    "AGENTS.md",
    "启动视频工作台.command",
    ROOT.name,
    ".workbuddy",
    ".DS_Store",
}
ALLOWED_DOCS = {
    "README.md",
    "使用说明.md",
    "AI接手说明.md",
    "待完成与后续执行清单.md",
    "迭代升级说明.md",
    "AI台账.md",
}
ALLOWED_ROOT_FILES = ALLOWED_DOCS | {
    ".gitignore",
    ".env.example",
    "config.local.json",
    "server.py",
    "test_workflow.py",
    "worker.py",
    "render.py",
    ".DS_Store",
}
ALLOWED_DIRS = {
    ".git",
    ".github",
    "web",
    "providers",
    "migrations",
    "render",
    "data",
    "_tmp",
    "logs",
    "backups",
    "__pycache__",
}
ALLOWED_WEB_FILES = {"index.html", "app.js", "style.css", ".DS_Store"}
FORBIDDEN_STAGE_PREFIXES = ("data/", "_tmp/", "backups/", "logs/")
FORBIDDEN_NAME_PATTERNS = re.compile(
    r"(副本|copy|backup|未命名|temp|旧|(?:^|[_-])(?:new|final|old)$|2$)",
    re.IGNORECASE,
)


def check_workspace_hygiene(workspace=WORKSPACE, project=ROOT):
    """Return list of human-readable rule violations across workspace and project."""
    errors = []
    if workspace.exists():
        for item in sorted(workspace.iterdir()):
            if item.name not in ALLOWED_WORKSPACE_ITEMS:
                errors.append(f"外层工作区存在未授权文件或平行目录：{item.name}")

    for item in sorted(project.iterdir()):
        if item.is_dir():
            if item.name not in ALLOWED_DIRS:
                errors.append(f"主项目根目录存在未授权子目录：{item.name}/")
        else:
            if item.name not in ALLOWED_ROOT_FILES:
                errors.append(f"主项目根目录存在未授权文件：{item.name}（请归口到既有唯一文件）")

    web_dir = project / "web"
    if web_dir.is_dir():
        for item in sorted(web_dir.iterdir()):
            if item.name not in ALLOWED_WEB_FILES:
                errors.append(f"web/ 目录仅允许 index.html、app.js、style.css，发现：{item.name}")

    gh_dir = project / ".github"
    if gh_dir.is_dir():
        for sub in sorted(gh_dir.rglob("*")):
            if sub.is_file() and sub.relative_to(gh_dir).as_posix() != "workflows/retain-3-versions.yml":
                errors.append(f".github/ 存在未授权文件：{sub.relative_to(project)}")

    migrations_dir = project / "migrations"
    if migrations_dir.is_dir():
        for item in sorted(migrations_dir.iterdir()):
            if item.name in {"__pycache__", ".DS_Store", "__init__.py"}:
                continue
            if not (item.is_file() and re.fullmatch(r"\d{3}_[^/]+\.py", item.name)):
                errors.append(f"migrations/ 文件必须按 NNN_说明.py 命名，发现：{item.name}")

    for sub_name in ("providers", "render"):
        sub_dir = project / sub_name
        if sub_dir.is_dir():
            for item in sorted(sub_dir.iterdir()):
                if item.name in {"__pycache__", ".DS_Store"}:
                    continue
                if not (item.is_file() and item.suffix == ".py"):
                    errors.append(f"{sub_name}/ 目录仅允许单个模块 .py 文件，发现：{item.name}")

    tmp_dir = project / "_tmp"
    if tmp_dir.is_dir():
        for item in sorted(tmp_dir.iterdir()):
            if item.name.startswith("API回归-"):
                errors.append(f"_tmp/ 存在旧式随机回归目录 {item.name}，测试必须固定复用 _tmp/latest-regression/")

    skip_roots = {".git", "data", "_tmp", "backups", "logs", "__pycache__"}
    for path in sorted(project.rglob("*")):
        rel = path.relative_to(project)
        if rel.parts[0] in skip_roots or path.name == ".DS_Store":
            continue
        if path.is_file() and path.suffix.lower() == ".md" and len(rel.parts) > 1:
            errors.append(f"子目录禁止新建 Markdown 文档：{rel}")
        if path.is_file() and path.suffix.lower() == ".md" and path.name not in ALLOWED_DOCS:
            errors.append(f"禁止新增非归口文档：{rel}（仅允许修改既有6份文档）")
        if FORBIDDEN_NAME_PATTERNS.search(path.stem):
            errors.append(f"文件名含禁止后缀或临时字样：{rel}")

    readme = project / "README.md"
    if readme.is_file() and len(readme.read_text(encoding="utf-8").splitlines()) > 15:
        errors.append("README.md 必须保持 <=15 行静态仓库入口，详细内容请写进 使用说明.md 或 AI接手说明.md")

    return errors


def git_run(repo, *args, env=None, check=True):
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        env=merged_env,
        text=True,
        capture_output=True,
        check=check,
    )


def check_staged_commit(repo=ROOT, workspace=WORKSPACE):
    """Validate git staged files before commit: whitelist, secrets/data block, static README, ledger co-update."""
    errors = check_workspace_hygiene(workspace=workspace, project=repo)
    res = git_run(repo, "diff", "--cached", "--name-only", check=False)
    if res.returncode != 0:
        return errors + [f"无法读取 Git 暂存区：{res.stderr.strip()}"]
    staged = [line.strip().strip('"') for line in res.stdout.splitlines() if line.strip()]
    # Use -z to decode UTF-8 Chinese filenames accurately across git core.quotepath settings
    res_z = git_run(repo, "diff", "--cached", "--name-only", "-z", check=False)
    if res_z.returncode == 0:
        staged = [p for p in res_z.stdout.split("\0") if p]
    if not staged:
        return errors

    for rel in staged:
        if rel.startswith(FORBIDDEN_STAGE_PREFIXES):
            errors.append(f"禁止提交运行时数据、备份或临时目录：{rel}")
        if rel == "config.local.json" or rel == ".DS_Store" or rel.endswith((".key", ".pem")):
            errors.append(f"禁止提交本地配置、系统文件或密钥文件：{rel}")
        if Path(rel).name.startswith(".env") and Path(rel).name != ".env.example":
            errors.append(f"禁止提交环境变量密钥文件：{rel}")
        if rel == "README.md" and os.environ.get("FRAMEFLOW_ALLOW_README") != "1":
            errors.append("README.md 为锁定的静态仓库首页，常规升级禁止修改（确需改动请设 FRAMEFLOW_ALLOW_README=1）")

    if "AI台账.md" not in staged:
        errors.append("提交被拦截：本次暂存区未包含 AI台账.md，请先将所有新建/修改/清理记录追加到 AI台账.md 并 git add")

    return errors


def release_version(tag, summary, repo=ROOT, workspace=WORKSPACE, max_versions=3):
    """Package current state as version `tag` and trim `main` history & `v*` tags to latest `max_versions`."""
    if not re.fullmatch(r"v\d+\.\d+\.\d+(?:-[a-z0-9.]+)?", tag):
        raise ValueError("版本号格式必须为 vX.Y.Z（如 v0.1.2、v0.2.0）")
    summary = summary.strip()
    if not summary:
        raise ValueError("请提供简明版本说明")

    hygiene_errors = check_workspace_hygiene(workspace=workspace, project=repo)
    if hygiene_errors:
        raise RuntimeError("工作区未通过规范检查：\n- " + "\n- ".join(hygiene_errors))

    # Stage all tracked/allowed files (gitignore protects data/, _tmp/, backups/, logs/, config.local.json)
    git_run(repo, "add", "-A")
    staged_z = git_run(repo, "diff", "--cached", "--name-only", "-z").stdout
    staged = [p for p in staged_z.split("\0") if p]
    for rel in staged:
        if rel.startswith(FORBIDDEN_STAGE_PREFIXES) or rel == "config.local.json" or rel.endswith((".key", ".pem")):
            raise RuntimeError(f"发现禁止入库文件被暂存：{rel}")

    new_tree = git_run(repo, "write-tree").stdout.strip()

    # Collect existing v* tags ordered oldest -> newest
    tags_out = git_run(repo, "for-each-ref", "--sort=creatordate", "--format=%(refname:short)", "refs/tags/v*").stdout
    existing_tags = [t.strip() for t in tags_out.splitlines() if t.strip() and t.strip() != tag]
    prior = []
    for t in existing_tags:
        commit_id = git_run(repo, "rev-parse", f"{t}^{{commit}}").stdout.strip()
        tree_id = git_run(repo, "rev-parse", f"{t}^{{tree}}").stdout.strip()
        meta = git_run(repo, "show", "-s", "--format=%ct%n%aI%n%B", commit_id).stdout.splitlines()
        ct = int(meta[0])
        iso_date = meta[1]
        msg = "\n".join(meta[2:]).strip() or f"release({t})"
        prior.append({"tag": t, "tree": tree_id, "ct": ct, "date": iso_date, "msg": msg})
    prior.sort(key=lambda x: (x["ct"], x["tag"]))

    keep_count = max(0, max_versions - 1)
    kept_prior = prior[-keep_count:] if keep_count else []
    dropped_prior = prior[:-keep_count] if keep_count else prior

    parent = None
    rebuilt_tags = []
    for item in kept_prior:
        cmd = ["commit-tree", item["tree"]]
        if parent:
            cmd.extend(["-p", parent])
        cmd.extend(["-m", item["msg"]])
        c_hash = git_run(
            repo,
            *cmd,
            env={"GIT_AUTHOR_DATE": item["date"], "GIT_COMMITTER_DATE": item["date"]},
        ).stdout.strip()
        parent = c_hash
        rebuilt_tags.append((item["tag"], c_hash))

    new_msg = f"release({tag}): {summary}"
    cmd = ["commit-tree", new_tree]
    if parent:
        cmd.extend(["-p", parent])
    cmd.extend(["-m", new_msg])
    head_commit = git_run(repo, *cmd).stdout.strip()

    git_run(repo, "update-ref", "refs/heads/main", head_commit)
    git_run(repo, "symbolic-ref", "HEAD", "refs/heads/main")
    git_run(repo, "reset", "--mixed", head_commit)

    for t_name, c_hash in rebuilt_tags:
        git_run(repo, "tag", "-f", t_name, c_hash)
    git_run(repo, "tag", "-f", tag, head_commit)
    for item in dropped_prior:
        git_run(repo, "tag", "-d", item["tag"], check=False)

    kept_names = [t for t, _ in rebuilt_tags] + [tag]
    dropped_names = [item["tag"] for item in dropped_prior]
    return {"head": head_commit, "kept": kept_names, "dropped": dropped_names}


def install_git_hooks(repo=ROOT):
    hooks_dir = repo / ".git" / "hooks"
    if not hooks_dir.is_dir():
        raise RuntimeError(f"未找到 Git hooks 目录：{hooks_dir}")

    pre_commit = hooks_dir / "pre-commit"
    pre_commit.write_text(
        '#!/bin/sh\n'
        'set -e\n'
        'REPO_ROOT="$(git rev-parse --show-toplevel)"\n'
        'python3 -B "$REPO_ROOT/test_workflow.py" --guard --staged\n',
        encoding="utf-8",
    )
    pre_commit.chmod(0o755)

    pre_push = hooks_dir / "pre-push"
    pre_push.write_text(
        '#!/bin/sh\n'
        'set -e\n'
        'REPO_ROOT="$(git rev-parse --show-toplevel)"\n'
        'python3 -B "$REPO_ROOT/test_workflow.py" --guard\n'
        'COUNT="$(git rev-list --count HEAD 2>/dev/null || echo 0)"\n'
        'TAGS="$(git tag -l "v*" | wc -l | tr -d " ")"\n'
        'if [ "$COUNT" -gt 3 ] || [ "$TAGS" -gt 3 ]; then\n'
        '  echo "推送被拦截：仓库当前有 $COUNT 个提交、$TAGS 个版本标签（上限为最近 3 个版本）。" >&2\n'
        '  echo "请先运行：python3 -B \\"$REPO_ROOT/test_workflow.py\\" --release vX.Y.Z \\"版本说明\\"" >&2\n'
        '  exit 1\n'
        'fi\n',
        encoding="utf-8",
    )
    pre_push.chmod(0o755)
    return [str(pre_commit.relative_to(repo)), str(pre_push.relative_to(repo))]


spec = importlib.util.spec_from_file_location("frameflow_server", ROOT / "server.py")
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a4xkAAAAASUVORK5CYII=")
CHECKS = dict.fromkeys(["picture", "audio", "rights", "spec"], True)


class WorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        assert TEST_DIR.name == "latest-regression" and TEST_DIR.parent == ROOT / "_tmp"
        if TEST_DIR.exists():
            shutil.rmtree(TEST_DIR)
        TEST_DIR.mkdir(parents=True)
        server.DATA = TEST_DIR
        server.init_db()
        cls.http = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.http.server_port}"
        cls.thread = threading.Thread(target=cls.http.serve_forever, daemon=True)
        cls.thread.start()
        cls.checks = []

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.http.server_close()
        cls.thread.join(timeout=3)
        report = {
            "test_data": str(TEST_DIR),
            "checks": cls.checks,
            "notice": "测试复用固定隔离目录 _tmp/latest-regression/，不再生成随机目录；未改动 data/ 中的用户项目。",
        }
        (TEST_DIR / "测试记录.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print("\n测试数据固定覆写于：" + str(TEST_DIR))

    def req(self, path, body=None, raw=None, headers=None):
        h = headers.copy() if headers else {}
        data = raw
        if body is not None:
            h["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        request = urllib.request.Request(self.base+path, data=data, headers=h)
        try:
            with urllib.request.urlopen(request, timeout=5) as r:
                payload = r.read()
                return r.status, json.loads(payload) if "application/json" in r.headers.get("Content-Type", "") else payload
        except urllib.error.HTTPError as e:
            content = e.read()
            return e.code, json.loads(content) if content and "application/json" in e.headers.get("Content-Type", "") else content

    def check(self, name, actual, expected):
        self.assertEqual(actual, expected, name)
        self.checks.append(name)

    def update(self, p, action, body, expected=200):
        code, result = self.req(f"/api/projects/{p['id']}/{action}", {**body, "rev": p["rev"]})
        self.check(action, code, expected)
        return result if expected == 200 else p

    def make_project(self, name, budget=4, duration=10):
        code, p = self.req("/api/projects", {"name": name})
        self.check("创建项目 " + name, code, 201)
        p = self.update(p, "brief", {"name": name, "brief": {"topic": "回归验证", "audience": "测试",
            "style": "自然光", "ratio": "9:16", "duration": duration, "budget": budget}})
        return self.update(p, "approve", {"stage": "brief"})

    def make_shots(self, p, count, duration=2):
        p = self.update(p, "script", {"script": "\n".join(f"旁白{i+1}" for i in range(count))})
        p = self.update(p, "approve", {"stage": "script"})
        p = self.update(p, "split_script", {})
        for i, shot in enumerate(list(p["shots"])):
            p = self.update(p, "shot", {"shot_id": shot["id"], "title": shot["title"],
                "visual": f"画面{i+1}", "narration": f"旁白{i+1}", "prompt": f"提示词{i+1}", "duration": duration})
        return self.update(p, "approve", {"stage": "storyboard"})

    def configure(self, p, role_id, model="test-model", seed=False):
        return self.update(p, "role", {"role_id": role_id, "provider": "test",
            "model": model, "notes": "隔离测试", "seed": seed})

    def upload_candidate(self, p, shot, job=None, name="候选.png"):
        query = {"name": name, "rev": p["rev"], "shot_id": shot["id"]}
        if job:
            query["job_id"] = job["id"]
        url = f"/api/projects/{p['id']}/upload?{urllib.parse.urlencode(query)}"
        return self.req(url, raw=PNG, headers={"Content-Type": "application/octet-stream"})

    def upload_final(self, p, name="成片.mp4", raw=None):
        query = {"name": name, "rev": p["rev"], "target": "final"}
        url = f"/api/projects/{p['id']}/upload?{urllib.parse.urlencode(query)}"
        return self.req(url, raw=raw or b"\x00\x00\x00\x18ftypisom" + b"\x00"*32,
                        headers={"Content-Type": "application/octet-stream"})

    def upload_raw(self, p, shot, job, name, raw, target=None):
        query = {"name": name, "rev": p["rev"]}
        if shot:
            query["shot_id"] = shot["id"]
        if job:
            query["job_id"] = job["id"]
        if target:
            query["target"] = target
        url = f"/api/projects/{p['id']}/upload?{urllib.parse.urlencode(query)}"
        return self.req(url, raw=raw, headers={"Content-Type": "application/octet-stream"})

    def prepare_adopted(self, name, count=1, budget=4, duration=2):
        p = self.make_project(name, budget=budget, duration=count*duration)
        p = self.make_shots(p, count, duration=duration)
        p = self.configure(p, "image", "test-image")
        p = self.update(p, "batch", {"role_id": "image", "shot_ids": [s["id"] for s in p["shots"]],
                                     "count": 1, "seed": 1, "unit_cost": 0})
        for shot in list(p["shots"]):
            code, p = self.upload_candidate(p, shot)
            self.check("候选回填 " + name, code, 201)
            asset = next(s for s in p["shots"] if s["id"] == shot["id"])["candidates"][-1]
            p = self.update(p, "select", {"shot_id": shot["id"], "asset_id": asset["id"]})
        return self.update(p, "approve", {"stage": "assets"})

    def test_end_to_end_and_guards(self):
        code, health = self.req("/api/health")
        self.check("健康状态", code, 200)
        self.check("健康标识属于FrameFlow", health.get("app"), "frameflow")
        self.check("健康数据目录一致", health.get("data_dir"), str(TEST_DIR))
        for path in ["/", "/app.js", "/style.css"]:
            self.check("静态资源 "+path, self.req(path)[0], 200)
        self.check("拒绝外部Host", self.req("/api/health", headers={"Host": "evil.example"})[0], 403)
        self.check("拒绝跨源写入", self.req("/api/projects", {"name": "blocked"}, headers={"Origin": "https://evil.example"})[0], 403)
        code, p = self.req("/api/projects", {"name": "隔离回归项目"})
        self.check("项目创建", code, 201)
        self.check("空项目无素材", len(p["shots"]), 0)
        p = self.update(p, "approve", {"stage": "script"}, 400)
        p = self.update(p, "approve", {"stage": "brief"}, 400)
        p = self.update(p, "brief", {"name": p["name"], "brief": {"topic": "回归验证", "audience": "测试", "style": "自然光", "ratio": "9:16", "duration": 10, "budget": 4}})
        stale = p["rev"]
        p = self.update(p, "approve", {"stage": "brief"})
        self.check("旧版本写入冲突", self.req(f"/api/projects/{p['id']}/script", {"rev": stale, "script": "冲突"})[0], 409)
        p = self.update(p, "script", {"script": "第一句\n第二句"})
        p = self.update(p, "approve", {"stage": "script"})
        p = self.update(p, "split_script", {})
        self.check("按行建立2个镜头", len(p["shots"]), 2)
        p = self.update(p, "split_script", {}, 400)
        for s in list(p["shots"]):
            p = self.update(p, "shot", {"shot_id": s["id"], "title": s["title"], "visual": "真实待生成画面", "duration": 5})
        p = self.update(p, "approve", {"stage": "storyboard"})
        p = self.update(p, "role", {"role_id": "image", "provider": "test", "model": "test-image", "seed": True, "notes": "隔离测试"})
        batch = {"role_id": "image", "shot_ids": [s["id"] for s in p["shots"]], "count": 2, "seed": 100, "unit_cost": 2}
        p = self.update(p, "batch", batch, 400)
        batch["unit_cost"] = 1
        p = self.update(p, "batch", batch)
        self.check("4个任务种子", [j["seed"] for j in p["jobs"]], [100, 101, 100, 101])
        self.check("无自动提交状态", p["jobs"][0]["status"], "waiting_external")
        p = self.update(p, "batch", batch, 400)
        p = self.update(p, "approve", {"stage": "assets"}, 400)
        for s in list(p["shots"]):
            j = next(j for j in p["jobs"] if j["shot_id"] == s["id"])
            query = urllib.parse.urlencode({"name": "候选.png", "rev": p["rev"], "shot_id": s["id"], "job_id": j["id"]})
            url = f"/api/projects/{p['id']}/upload?{query}"
            self.check("拒绝伪PNG", self.req(url, raw=b"invalid", headers={"Content-Type": "application/octet-stream"})[0], 400)
            code, p = self.req(url, raw=PNG, headers={"Content-Type": "application/octet-stream"})
            self.check("候选回填", code, 201)
            a = next(s2 for s2 in p["shots"] if s2["id"] == s["id"])["candidates"][0]
            self.check("回填任务成功", next(j2 for j2 in p["jobs"] if j2["id"]==j["id"])["status"], "completed")
            self.check("文件下载", self.req("/media/"+a["file"])[1], PNG)
            self.check("分段请求", self.req("/media/"+a["file"], headers={"Range": "bytes=0-7"})[1], PNG[:8])
            self.check("拒绝越界Range", self.req("/media/"+a["file"], headers={"Range": "bytes=9999-"})[0], 416)
            p = self.update(p, "candidate", {"shot_id": s["id"], "asset_id": a["id"], "rating": 4, "notes": "人工评价"})
            p = self.update(p, "select", {"shot_id": s["id"], "asset_id": a["id"]})
        p = self.update(p, "approve", {"stage": "assets"})
        p = self.update(p, "approve", {"stage": "assembly"}, 400)
        for i in range(2):
            q = urllib.parse.urlencode({"name": f"成片{i}.mp4", "rev": p["rev"], "target": "final"})
            code, p = self.req(f"/api/projects/{p['id']}/upload?{q}", raw=b"\x00\x00\x00\x18ftypisom" + bytes([i])*32, headers={"Content-Type": "application/octet-stream"})
            self.check("导入成片签名fixture", code, 201)
        self.check("保留历史成片", len(p["final_history"]), 1)
        p = self.update(p, "approve", {"stage": "assembly"})
        p = self.update(p, "approve", {"stage": "review"}, 400)
        p = self.update(p, "review", {"notes": "人工确认", "checks": dict.fromkeys(["picture", "audio", "rights", "spec"], True)})
        p = self.update(p, "approve", {"stage": "review"})
        self.check("6阶段全部确认", len(p["approvals"]), 6)
        self.check("SQLite重读一致", self.req(f"/api/projects/{p['id']}")[1]["rev"], p["rev"])
        self.check("任务包可下载", self.req(f"/api/projects/{p['id']}/tasks")[0], 200)
        self.check("字幕10秒覆盖", b"00:00:10,000" in self.req(f"/api/projects/{p['id']}/subtitles")[1], True)
        code, bundle = self.req(f"/api/projects/{p['id']}/export")
        self.check("ZIP项目包", code, 200)
        with zipfile.ZipFile(io.BytesIO(bundle)) as z:
            self.check("包括历史成片及2个候选", len([n for n in z.namelist() if n.startswith("media/")]), 4)
            doc = json.loads(z.read("project.json"))
            self.check("时间线顺序", doc["timeline"][1]["start"], 5)
        p = self.update(p, "shot", {"shot_id": p["shots"][0]["id"], "visual": "修改画面"})
        self.check("上游修改重置下游", sorted(p["approvals"]), ["brief", "script"])
        self.check("原素材仍保留", len(p["shots"][0]["candidates"]), 1)

    def test_review_binding_requires_reimport(self):
        p = self.prepare_adopted("审核绑定回归")
        code, p = self.upload_final(p)
        self.check("导入成片", code, 201)
        self.check("成片绑定有效", p["binding_valid"], True)
        p = self.update(p, "approve", {"stage": "assembly"})
        p = self.update(p, "review", {"notes": "通过", "checks": CHECKS})
        p = self.update(p, "approve", {"stage": "review"})
        self.check("六阶段全部确认", len(p["approvals"]), 6)
        code, items = self.req("/api/projects")
        item = next(x for x in items if x["id"] == p["id"])
        self.check("列表有成片", item["has_final"], True)
        self.check("列表绑定有效", item["binding_valid"], True)
        self.check("列表任务数", item["job_count"], 1)
        p = self.update(p, "shot", {"shot_id": p["shots"][0]["id"], "visual": "修改后的画面"})
        self.check("修改镜头清除审核勾选", p["review"]["checks"], {})
        self.check("修改镜头撤销审核确认", "review" in p["approvals"], False)
        self.check("旧成片绑定失效", p["binding_valid"], False)
        code, items = self.req("/api/projects")
        item = next(x for x in items if x["id"] == p["id"])
        self.check("列表显示旧片失效", item["binding_valid"], False)
        p = self.update(p, "review", {"notes": "旧片说明", "checks": CHECKS})
        self.check("旧片仅保存意见", p["review"]["notes"], "旧片说明")
        self.check("旧片勾选被清空", p["review"]["checks"], {})
        p = self.update(p, "approve", {"stage": "storyboard"})
        p = self.update(p, "approve", {"stage": "assets"})
        p = self.update(p, "approve", {"stage": "assembly"})
        p = self.update(p, "approve", {"stage": "review"}, 400)
        code, p = self.upload_final(p, name="新成片.mp4")
        self.check("重新导入成片", code, 201)
        self.check("新成片绑定有效", p["binding_valid"], True)
        p = self.update(p, "approve", {"stage": "assembly"})
        p = self.update(p, "review", {"notes": "新版通过", "checks": CHECKS})
        p = self.update(p, "approve", {"stage": "review"})
        self.check("新成片可再次通过", bool(p["approvals"].get("review")), True)

    def test_brief_scope_and_legacy_final(self):
        p = self.prepare_adopted("任务书失效粒度回归")
        code, p = self.upload_final(p)
        self.check("导入成片", code, 201)
        p = self.update(p, "approve", {"stage": "assembly"})
        p = self.update(p, "review", {"notes": "通过", "checks": CHECKS})
        p = self.update(p, "approve", {"stage": "review"})
        self.check("六阶段全部确认", len(p["approvals"]), 6)
        b = p["brief"]

        def brief_body(name, topic, budget):
            return {"name": name, "brief": {"topic": topic, "audience": b["audience"],
                    "style": b["style"], "ratio": b["ratio"], "duration": b["duration"], "budget": budget}}

        p = self.update(p, "brief", brief_body("改名后的项目", b["topic"], 5))
        self.check("改名改预算保留确认", len(p["approvals"]), 6)
        self.check("改名改预算保留binding", p["binding_valid"], True)
        self.check("预算已更新为500分", p["brief"]["budget_cents"], 500)
        p = self.update(p, "brief", brief_body(p["name"], "新主题", 5))
        self.check("改主题重置全部确认", p["approvals"], {})
        self.check("改主题使旧片失效", p["binding_valid"], False)

        doc = server.load_project(p["id"])
        doc["final_asset"]["binding"] = None
        server.save_project(doc)
        p = server.load_project(p["id"])
        self.check("旧片无binding", p["final_asset"]["binding"], None)
        p = self.update(p, "review", {"notes": "旧片说明", "checks": CHECKS})
        self.check("旧片可保存意见", p["review"]["notes"], "旧片说明")
        self.check("旧片勾选被清空", p["review"]["checks"], {})
        self.check("旧片仍保留", bool(p["final_asset"]), True)

    def test_audio_batch_uses_narration(self):
        p = self.make_project("配音任务回归", duration=2)
        p = self.make_shots(p, 1)
        p = self.configure(p, "voice", "test-voice", seed=True)
        p = self.update(p, "batch", {"role_id": "voice", "shot_ids": [p["shots"][0]["id"]],
                                     "count": 2, "seed": 42, "unit_cost": 0}, 400)
        self.check("配音重复任务被拒绝", len(p["jobs"]), 0)
        p = self.update(p, "batch", {"role_id": "voice", "shot_ids": [p["shots"][0]["id"]],
                                     "count": 1, "seed": 42, "unit_cost": 0})
        self.check("配音每镜头只建1条", len(p["jobs"]), 1)
        job = p["jobs"][0]
        self.check("配音任务使用旁白", job["prompt"], "旁白1")
        self.check("配音任务无画面参数", job["parameters"], {})
        self.check("配音任务无参考素材", job["reference_asset_id"], None)
        self.check("配音任务无种子", job["seed"], None)

    def test_fractional_inputs_rejected(self):
        p = self.make_project("小数校验回归", duration=2)
        p = self.make_shots(p, 1)
        p = self.configure(p, "image", "test-image", seed=True)
        base = {"role_id": "image", "shot_ids": [p["shots"][0]["id"]], "unit_cost": 0}
        p = self.update(p, "batch", {**base, "count": 1.9, "seed": 42}, 400)
        p = self.update(p, "batch", {**base, "count": 1, "seed": 42.9}, 400)
        self.check("小数任务未写入", len(p["jobs"]), 0)
        p = self.update(p, "batch", {**base, "count": 1, "seed": 42})
        code, p = self.upload_candidate(p, p["shots"][0])
        self.check("候选回填", code, 201)
        asset = p["shots"][0]["candidates"][0]
        p = self.update(p, "candidate", {"shot_id": p["shots"][0]["id"], "asset_id": asset["id"],
                                         "rating": 3.5, "notes": ""}, 400)
        p = self.update(p, "candidate", {"shot_id": p["shots"][0]["id"], "asset_id": asset["id"],
                                         "rating": True, "notes": ""}, 400)
        p = self.update(p, "candidate", {"shot_id": p["shots"][0]["id"], "asset_id": asset["id"],
                                         "rating": 4, "notes": "人工评价"})
        self.check("整数评分可保存", p["shots"][0]["candidates"][0]["rating"], 4)

    def test_budget_cents_boundary(self):
        p = self.make_project("预算边界回归", budget=0.3, duration=6)
        p = self.make_shots(p, 3)
        p = self.configure(p, "image", "test-image")
        body = {"role_id": "image", "shot_ids": [s["id"] for s in p["shots"]],
                "count": 1, "seed": 1, "unit_cost": 0.1}
        p = self.update(p, "batch", body)
        self.check("0.1×3 在 0.3 预算内", len(p["jobs"]), 3)
        self.check("预算以整数分保存", p["brief"]["budget_cents"], 30)
        self.check("预估费用合计 30 分", sum(j["estimated_cost_cents"] for j in p["jobs"]), 30)
        p = self.update(p, "batch", body, 400)
        self.check("超预算不新增任务", len(p["jobs"]), 3)

    def test_cross_project_daily_limit_and_cost_states(self):
        before = server.daily_budget_summary()
        limit = before["used"] + 100
        config = {"limits": {"daily_budget_cents": limit}}
        with mock.patch.object(server, "load_config", return_value=config):
            first = self.make_project("跨项目限额甲", budget=10, duration=2)
            first = self.make_shots(first, 1)
            first = self.configure(first, "image", "test-image")
            first = self.update(first, "role", {"role_id": "image", "provider": "test", "model": "test-image",
                                                 "notes": "隔离测试", "mode": "api", "seed": False})
            first = self.update(first, "batch", {"role_id": "image", "shot_ids": [first["shots"][0]["id"]],
                                                  "count": 1, "seed": 1, "unit_cost": 0.6, "confirm_paid": True})
            self.check("全库首项目60分可提交", len(first["jobs"]), 1)
            second = self.make_project("跨项目限额乙", budget=10, duration=2)
            second = self.make_shots(second, 1)
            second = self.configure(second, "image", "test-image")
            second = self.update(second, "role", {"role_id": "image", "provider": "test", "model": "test-image",
                                                   "notes": "隔离测试", "mode": "api", "seed": False})
            second = self.update(second, "batch", {"role_id": "image", "shot_ids": [second["shots"][0]["id"]],
                                                    "count": 1, "seed": 1, "unit_cost": 0.5, "confirm_paid": True}, 400)
            self.check("跨项目第二笔超限被拒绝", len(second["jobs"]), 0)
            code, budget = self.req("/api/budget")
            self.check("单日预算接口", code, 200)
            self.check("单日已用60分", budget["used"], before["used"] + 60)
        summary = server.cost_summary([
            {"status": "completed", "cost_status": "confirmed", "actual_cost_cents": 12, "estimated_cost_cents": 20},
            {"status": "unknown_submit", "cost_status": "unknown", "estimated_cost_cents": 30},
            {"status": "queued", "cost_status": "estimated", "estimated_cost_cents": 40},
            {"status": "cancelled", "cost_status": "estimated", "estimated_cost_cents": 50},
        ])
        self.check("三态费用独立统计", [summary["confirmed"], summary["unknown"], summary["estimated"]], [12, 30, 40])

    def test_upload_failure_leaves_no_orphan(self):
        p = self.make_project("上传原子性回归", duration=2)
        p = self.make_shots(p, 1)
        media = TEST_DIR / "media"
        before = {x.name for x in media.iterdir()}
        original = server.save_project

        def broken(*_args, **_kwargs):
            raise RuntimeError("simulated database failure")

        server.save_project = broken
        try:
            code, _ = self.upload_candidate(p, p["shots"][0], name="孤儿候选.png")
            self.check("数据库失败返回500", code, 500)
        finally:
            server.save_project = original
        after = {x.name for x in media.iterdir()}
        self.check("失败上传不留正式文件", after, before)
        self.check("失败上传不留临时文件", [n for n in after if n.endswith(".part")], [])

    def test_text_task_package_context(self):
        p = self.make_project("文本任务回归", duration=2)
        p = self.make_shots(p, 1)
        p = self.configure(p, "writer", "test-writer")
        p = self.update(p, "batch", {"role_id": "writer", "unit_cost": 0})
        job = p["jobs"][0]
        self.check("编剧任务可建立", job["kind"], "text")
        self.check("编剧任务含输出格式", "output_format" in job["parameters"], True)
        code, package = self.req(f"/api/projects/{p['id']}/tasks")
        self.check("任务包下载", code, 200)
        self.check("任务包版本", package["format"], "frameflow-task-package-v2")
        self.check("任务包含任务书", package["brief"]["topic"], "回归验证")
        self.check("任务包含脚本", package["script"], p["script"])
        self.check("任务包含分镜", len(package["shots"]), 1)
        self.check("任务输入依赖", package["jobs"][0]["inputs"]["brief"], "brief")

    def test_storage_media_and_ledger_guards(self):
        with server.connect() as db:
            mode = db.execute("PRAGMA journal_mode").fetchone()[0]
        self.check("SQLite WAL 已开启", mode.lower(), "wal")

        lock_path = TEST_DIR / "instance.lock"
        with server.server_lock(lock_path, port=9999):
            lock_text = lock_path.read_text(encoding="utf-8")
            self.check("锁文件写入pid", lock_text.startswith("pid="), True)
            self.check("锁文件写入端口", "port=9999" in lock_text, True)
            with self.assertRaises(RuntimeError):
                with server.server_lock(lock_path):
                    pass
        self.check("同一数据目录拒绝双实例", True, True)
        self.check("运行实例识别当前数据目录", server.running_instance(self.http.server_port), True)

        class FakeHealth:
            def __init__(self, payload):
                self.payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps(self.payload).encode()

        with mock.patch.object(server.urllib.request, "urlopen",
                               return_value=FakeHealth({"ok": True, "app": "frameflow",
                                                        "data_dir": str(ROOT / "data")})):
            self.check("数据目录不同不得复用实例", server.running_instance(8765), False)
        with mock.patch.object(server.urllib.request, "urlopen",
                               return_value=FakeHealth({"ok": True, "app": "other",
                                                        "data_dir": str(TEST_DIR)})):
            self.check("非FrameFlow不得复用实例", server.running_instance(8765), False)

        ledger = ROOT / "AI台账.md"
        ledger_before = ledger.read_bytes()

        p = self.make_project("媒体容器守卫回归", duration=2)
        p = self.make_shots(p, 1)
        p = self.configure(p, "voice", "test-voice")
        p = self.update(p, "batch", {"role_id": "voice", "shot_ids": [p["shots"][0]["id"]],
                                     "count": 1, "unit_cost": 0})
        job = p["jobs"][0]
        m4a = b"\x00\x00\x00\x18ftypM4A " + b"\x00" * 32
        query = urllib.parse.urlencode({"name": "配音.m4a", "rev": p["rev"],
                                        "shot_id": p["shots"][0]["id"], "job_id": job["id"]})
        code, p = self.req(f"/api/projects/{p['id']}/upload?{query}", raw=m4a,
                           headers={"Content-Type": "application/octet-stream"})
        self.check("M4A 回填成功", code, 201)
        asset = p["shots"][0]["candidates"][-1]
        self.check("M4A 固定为 audio/mp4", asset["mime"], "audio/mp4")
        with urllib.request.urlopen(self.base + "/media/" + asset["file"]) as response:
            self.check("M4A 播放类型固定", response.headers.get_content_type(), "audio/mp4")

        # The same audio-only container renamed to .mp4 must be rejected at the
        # candidate entry, even without a job_id and before target=final.
        bad = urllib.parse.urlencode({"name": "伪装候选.mp4", "rev": p["rev"],
                                      "shot_id": p["shots"][0]["id"]})
        code, _ = self.req(f"/api/projects/{p['id']}/upload?{bad}", raw=m4a,
                           headers={"Content-Type": "application/octet-stream"})
        self.check("纯音频MP4候选直接拒绝", code, 400)
        bad_m4a = urllib.parse.urlencode({"name": "坏容器.m4a", "rev": p["rev"],
                                          "shot_id": p["shots"][0]["id"]})
        code, _ = self.req(f"/api/projects/{p['id']}/upload?{bad_m4a}",
                           raw=b"\x00\x00\x00\x14moov" + b"\x00" * 32,
                           headers={"Content-Type": "application/octet-stream"})
        self.check("M4A必须ftyp开头", code, 400)

        p = self.prepare_adopted("MOV容器与假成片回归")
        fake_mp4 = b"\x00\x00\x00\x18ftypM4A " + b"\x00" * 32
        code, _ = self.upload_final(p, name="纯音频伪装.mp4", raw=fake_mp4)
        self.check("纯音频改名为MP4被拒绝", code, 400)
        mov = b"\x00\x00\x00\x14moov" + b"\x00" * 32
        code, p = self.upload_final(p, name="标准QuickTime.mov", raw=mov)
        self.check("moov开头的MOV可导入", code, 201)
        self.check("MOV 类型为 video/quicktime", p["final_asset"]["mime"], "video/quicktime")
        self.check("MOV 成片绑定有效", p["binding_valid"], True)

        self.check("上传与初始化不改AI台账", ledger.read_bytes(), ledger_before)

    def test_provider_local_reference_paths_and_macos_say(self):
        reference_id = "asset_abcdef123456"
        (TEST_DIR / "media" / (reference_id + ".png")).write_bytes(PNG)
        captured = []

        class MockHandler(server.BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def reply(self, payload, status=200, mime="application/json"):
                raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                captured.append(("GET", self.path, None))
                if self.path == "/models":
                    return self.reply({"data": []})
                if self.path == "/poll/task-1":
                    return self.reply({"data": {"status": "succeeded", "result": {"url": f"http://127.0.0.1:{self.server.server_port}/result"}}})
                if self.path == "/result":
                    return self.reply(b"\x00\x00\x00\x18ftypisom" + b"\x00" * 32, mime="video/mp4")
                return self.reply({"error": "not found"}, 404)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
                captured.append(("POST", self.path, body))
                if self.path == "/chat/completions":
                    return self.reply({"choices": [{"message": {"content": "预检通过"}}]})
                if self.path == "/images/generations":
                    return self.reply({"data": [{"b64_json": base64.b64encode(PNG).decode()}]})
                if self.path == "/video":
                    return self.reply({"data": {"task": {"id": "task-1"}}})
                return self.reply({"error": "not found"}, 404)

        mock_http = server.ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
        thread = threading.Thread(target=mock_http.serve_forever, daemon=True)
        thread.start()
        endpoint = f"http://127.0.0.1:{mock_http.server_port}"
        try:
            local = OpenAICompatProvider({"endpoint": endpoint, "model": "local-model"})
            local.data_dir = TEST_DIR
            self.check("本地Ollama免Key连接", local.test_connection()["ok"], True)
            review = local.submit({"kind": "review", "prompt": "检查画面", "reference_asset_id": reference_id}, "req-review")
            self.check("本地预检返回文本", review["text"], "预检通过")
            review_payload = next(item[2] for item in captured if item[0] == "POST" and item[1] == "/chat/completions")
            content = review_payload["messages"][1]["content"]
            self.check("预检附带图片Base64", content[1]["image_url"]["url"].startswith("data:image/png;base64,"), True)
            image = local.submit({"kind": "image", "prompt": "主体", "seed": 3,
                                  "parameters": {"style": "暖色", "style_anchor": "蓝色外套"}}, "req-image")
            self.check("图片生成内容真实返回", image["content"], PNG)
            image_payload = next(item[2] for item in captured if item[0] == "POST" and item[1] == "/images/generations")
            self.check("生成提示词拼入风格锚点", "暖色" in image_payload["prompt"] and "蓝色外套" in image_payload["prompt"], True)

            remote = OpenAICompatProvider({"endpoint": "https://example.invalid/v1", "model": "remote"})
            with self.assertRaises(ProviderError):
                remote._headers()

            cloud = CloudMediaProvider({
                "video_endpoint": endpoint + "/video", "poll_endpoint": endpoint + "/poll/{task_id}",
                "task_id_path": "data.task.id", "status_path": "data.status",
                "result_url_path": "data.result.url", "reference_field": "reference_image",
                "key_ref": "env:FRAMEFLOW_TEST_MEDIA_KEY", "video_model": "video-model"})
            cloud.data_dir = TEST_DIR
            with mock.patch.dict(os.environ, {"FRAMEFLOW_TEST_MEDIA_KEY": "unit-test-secret"}):
                submitted = cloud.submit({"kind": "video", "prompt": "主体", "reference_asset_id": reference_id,
                                          "parameters": {"style": "自然光", "style_anchor": "红围巾", "ratio": "9:16", "duration": 2}},
                                         "req-video")
                self.check("点号路径读取任务ID", submitted["task_id"], "task-1")
                video_payload = next(item[2] for item in captured if item[0] == "POST" and item[1] == "/video")
                self.check("视频请求带关键帧Base64", video_payload["reference_image"].startswith("data:image/png;base64,"), True)
                self.check("视频请求带风格锚点", "红围巾" in video_payload["prompt"], True)
                polled = cloud.poll("task-1")
                self.check("点号路径读取状态与结果", polled["status"], "completed")
                self.check("异步视频结果下载", polled["content"].startswith(b"\x00\x00\x00\x18ftyp"), True)
            self.check("嵌套路径工具", get_path({"a": [{"b": 2}]}, "a.0.b"), 2)
        finally:
            mock_http.shutdown()
            mock_http.server_close()
            thread.join(timeout=3)

        say = MacSayProvider({"voice": "Tingting"})
        if say.test_connection()["ok"]:
            spoken = say.submit({"kind": "audio", "prompt": "你好，帧流。"}, "req-say")
            self.check("macOS say真实合成", spoken["mime"], "audio/wav")
            with wave.open(io.BytesIO(spoken["content"]), "rb") as wav:
                self.check("macOS say音频非空", wav.getnframes() > 0, True)
        else:
            self.check("macOS say不可用时明确跳过", True, True)

    def test_render_command_and_missing_dependency(self):
        project = server.new_project("渲染命令回归")
        shot = server.new_shot(0, "渲染镜头", "画面", "旁白", 2)
        asset = {"id": "asset_ffffffffffff", "file": "asset_ffffffffffff.png",
                 "mime": "image/png", "sha256": "f" * 64}
        shot["candidates"] = [asset]
        shot["slots"]["keyframe"] = asset["id"]
        shot["selected"] = asset["id"]
        project["shots"] = [shot]
        command = render.build_command(project, TEST_DIR, TEST_DIR / "out.mp4", "ffmpeg")
        self.check("渲染命令含ffmpeg", command[0], "ffmpeg")
        self.check("渲染命令含输出", str(TEST_DIR / "out.mp4"), command[-1])
        self.check("渲染命令含画幅", any("1080:1920" in item for item in command), True)
        result = render.render_project(project, TEST_DIR, TEST_DIR / "out.mp4", {})
        if not shutil.which("ffmpeg"):
            self.check("无ffmpeg明确报错", result["ok"], False)
            self.check("无ffmpeg错误含指引", "ffmpeg" in result["error"].lower(), True)
        else:
            self.check("ffmpeg存在时返回结构", "ok" in result, True)

    def test_render_audio_bgm_and_atomic_binding(self):
        p = self.prepare_adopted("渲染完整链回归", count=2, duration=2)
        first = p["shots"][0]
        code, p = self.upload_raw(p, first, None, "动态镜头.mp4",
                                  b"\x00\x00\x00\x18ftypisom" + b"\x00" * 64)
        self.check("渲染用视频候选上传", code, 201)
        first = next(s for s in p["shots"] if s["id"] == first["id"])
        video_asset = first["candidates"][-1]
        p = self.update(p, "select", {"shot_id": first["id"], "asset_id": video_asset["id"], "slot": "clip"})

        wav_buffer = io.BytesIO()
        with wave.open(wav_buffer, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(8000)
            wav.writeframes(b"\x00\x00" * 16000)
        code, p = self.upload_raw(p, first, None, "旁白.wav", wav_buffer.getvalue())
        self.check("渲染用配音上传", code, 201)
        first = next(s for s in p["shots"] if s["id"] == first["id"])
        voice_asset = first["candidates"][-1]
        p = self.update(p, "select", {"shot_id": first["id"], "asset_id": voice_asset["id"], "slot": "voice"})
        code, p = self.upload_raw(p, None, None, "背景.wav", wav_buffer.getvalue(), target="bgm")
        self.check("渲染用BGM上传", code, 201)

        fake_dir = TEST_DIR / "fake-bin"
        fake_dir.mkdir(exist_ok=True)
        log_path = TEST_DIR / "ffmpeg-args.json"
        marker_path = TEST_DIR / "ffmpeg-started"
        log_path.unlink(missing_ok=True)
        marker_path.unlink(missing_ok=True)
        fake_ffmpeg = fake_dir / "ffmpeg"
        fake_ffmpeg.write_text(
            "#!/usr/bin/env python3\n"
            "import json, pathlib, sys, time\n"
            f"pathlib.Path({str(log_path)!r}).write_text(json.dumps(sys.argv[1:]))\n"
            f"pathlib.Path({str(marker_path)!r}).write_text('started')\n"
            "time.sleep(1.0)\n"
            "pathlib.Path(sys.argv[-1]).write_bytes(b'\\x00\\x00\\x00\\x18ftypisom' + b'\\x00'*64)\n",
            encoding="utf-8")
        fake_ffprobe = fake_dir / "ffprobe"
        fake_ffprobe.write_text(
            "#!/usr/bin/env python3\n"
            "import json\n"
            "print(json.dumps({'format': {'duration': '4.0'}, 'streams': ["
            "{'codec_type': 'video', 'width': 1080, 'height': 1920}, {'codec_type': 'audio'}]}))\n",
            encoding="utf-8")
        fake_ffmpeg.chmod(0o755)
        fake_ffprobe.chmod(0o755)
        config = {"limits": {"ffmpeg_path": str(fake_ffmpeg), "ffprobe_path": str(fake_ffprobe),
                             "burn_subtitles": True}}
        result_box = {}

        def run_render():
            result_box["value"] = self.req(f"/api/projects/{p['id']}/render",
                                           {"rev": p["rev"], "confirm_render": True})

        with mock.patch.object(server, "load_config", return_value=config):
            thread = threading.Thread(target=run_render)
            thread.start()
            deadline = time.time() + 3
            while not marker_path.exists() and time.time() < deadline:
                time.sleep(0.02)
            self.check("假ffmpeg已进入渲染", marker_path.exists(), True)
            started = time.time()
            self.check("渲染期间健康检查不被阻塞", self.req("/api/health")[0], 200)
            self.check("渲染未持有全局阻塞锁", time.time() - started < 0.5, True)
            thread.join(timeout=5)
        code, rendered = result_box["value"]
        self.check("完整渲染接口成功", code, 201)
        self.check("渲染成片入库", rendered["final_asset"]["source"], "ffmpeg_local")
        self.check("渲染成片绑定当前时间线", rendered["binding_valid"], True)
        args = json.loads(log_path.read_text(encoding="utf-8"))
        filter_complex = args[args.index("-filter_complex") + 1]
        self.check("视频不使用-loop 1", "-stream_loop" in args, True)
        video_path = str(TEST_DIR / "media" / video_asset["file"])
        video_index = args.index(video_path)
        video_prefix = args[max(0, video_index - 6):video_index]
        self.check("MP4入口无-loop 1", "-loop" not in video_prefix and "-stream_loop" in video_prefix, True)
        self.check("缺配音镜头补静音", any(item.startswith("anullsrc") for item in args), True)
        self.check("BGM压低混音", "volume=0.18" in filter_complex and "amix" in filter_complex, True)
        self.check("可选字幕烧录", "subtitles=filename" in filter_complex, True)
        self.check("输出H264与AAC", "libx264" in args and "aac" in args, True)

    def test_model_library_local_http_and_role_binding(self):
        calls = []

        class LocalAPI(server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                calls.append(self.path)
                raw = json.dumps({"data": [{"id": "local-text"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append((self.path, body))
                raw = json.dumps({"choices": [{"message": {"content": "第一句\n第二句"}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        local = server.ThreadingHTTPServer(("127.0.0.1", 0), LocalAPI)
        thread = threading.Thread(target=local.serve_forever, daemon=True)
        thread.start()
        try:
            endpoint = f"http://127.0.0.1:{local.server_port}/v1"
            code, result = self.req("/api/models/create", {"name": "本地文本", "provider_name": "Ollama",
                "access": "local", "protocol": "openai_compat", "endpoint": endpoint, "model": "local-text",
                "capabilities": ["text"], "category": "编剧"})
            self.check("添加本地模型", code, 201)
            model = result["model"]
            self.check("模型ID由服务生成", model["id"].startswith("model_"), True)
            self.check("本地模型无需Key", model["key_ready"], True)
            code, tested = self.req("/api/models/test", {"id": model["id"]})
            self.check("真实本地HTTP连接测试", (code, tested["ok"]), (200, True))
            code, defaults = self.req("/api/models/defaults", {"defaults": {"writer": model["id"]}})
            self.check("设置岗位默认模型", code, 200)
            code, project = self.req("/api/projects", {"name": "默认模型项目"})
            self.check("新建项目读取默认模型", project["roles"][0]["model_id"], model["id"])
            project = self.update(project, "brief", {"name": "默认模型项目", "brief": {"topic": "测试", "audience": "测试",
                "style": "自然", "ratio": "9:16", "duration": 10, "budget": 1}})
            project = self.update(project, "role", {"role_id": "writer", "model_id": model["id"], "mode": "api"})
            project = self.update(project, "batch", {"role_id": "writer", "unit_cost": 0, "confirm_paid": True})
            job = project["jobs"][-1]
            self.check("岗位冻结模型ID", job["model_id"], model["id"])
            self.check("任务冻结模型名称", job["model"], "local-text")
            self.check("任务快照不含前端可见Key", "key_ref" in job["provider_snapshot"], False)
            provider = server.provider_for_job(job)
            answer = provider.submit(job, job["request_id"])
            self.check("真实本地HTTP模型调用", answer["text"], "第一句\n第二句")
            self.check("实际请求携带模型ID", calls[-1][1]["model"], "local-text")
            code, blocked = self.req("/api/models/archive", {"id": model["id"]})
            self.check("被默认和岗位引用不能删除", code, 409)
            code, listing = self.req("/api/models")
            self.check("模型列表自动包含新模型", any(m["id"] == model["id"] for m in listing["models"]), True)
        finally:
            local.shutdown()
            local.server_close()
            thread.join(timeout=3)

    def test_model_key_redaction_and_capability_guards(self):
        key = "sk-test-model-secret-9462"
        with mock.patch.object(server, "write_model_key") as write_key, \
             mock.patch.object(server, "secret", return_value=key):
            code, result = self.req("/api/models/create", {"name": "远程文本", "provider_name": "兼容平台",
                "access": "remote", "endpoint": "https://example.invalid/v1", "model": "remote-text",
                "capabilities": ["text"], "key": key})
            self.check("远程模型创建", code, 201)
            model = result["model"]
            write_key.assert_called_once()
            self.check("API响应不回传key_ref", "key_ref" in model, False)
            self.check("API响应不回传Key", key in json.dumps(model), False)
            code, bad = self.req("/api/models/create", {"name": "错误协议", "provider_name": "x",
                "access": "local", "endpoint": "http://127.0.0.1:1/v1", "model": "x", "protocol": "custom"})
            self.check("未知协议拒绝", code, 400)
            code, bad = self.req("/api/models/create", {"name": "远程明文", "provider_name": "x",
                "access": "remote", "endpoint": "http://example.invalid/v1", "model": "x", "key_ref": "env:TEST_KEY"})
            self.check("远程HTTP拒绝", code, 400)
            project = self.make_project("模型能力校验")
            project = self.update(project, "role", {"role_id": "image", "model_id": model["id"]}, 400)
            self.check("能力不匹配拒绝绑定", project["roles"][2].get("model_id"), None)
            with server.connect() as db:
                stored = db.execute("SELECT value FROM settings WHERE key='model_library'").fetchone()[0]
            self.check("数据库不存新Key明文", key in stored, False)
            code, listing = self.req("/api/models")
            self.check("列表不泄露Key", key in json.dumps(listing), False)
            project = self.make_project("模型快照脱敏")
            project = self.update(project, "role", {"role_id": "writer", "model_id": model["id"], "mode": "api"})
            project = self.update(project, "batch", {"role_id": "writer", "unit_cost": 0, "confirm_paid": True})
            code, package = self.req(f"/api/projects/{project['id']}/tasks")
            self.check("任务包不泄露凭据引用", "key_ref" in json.dumps(package), False)
            code, bundle = self.req(f"/api/projects/{project['id']}/export")
            with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
                exported = archive.read("project.json").decode()
            self.check("导出包不泄露凭据引用", "key_ref" in exported, False)
            code, _ = self.req("/api/models/archive", {"id": model["id"]})
            self.check("被岗位和任务引用不能归档", code, 409)
            code, unused = self.req("/api/models/create", {"name": "未引用远程", "provider_name": "兼容平台",
                "access": "remote", "endpoint": "https://example.invalid/v1", "model": "unused",
                "capabilities": ["text"], "key_ref": "env:TEST_KEY"})
            code, _ = self.req("/api/models/archive", {"id": unused["model"]["id"]})
            self.check("未引用模型可归档", code, 200)
            code, listing = self.req("/api/models")
            self.check("归档后默认列表隐藏", any(m["id"] == unused["model"]["id"] for m in listing["models"]), False)

    def test_m6_keychain_atomicity_restore_and_defaults(self):
        secret_key = "sk-m6atomic998877"
        recorded_writes = []
        recorded_deletes = []

        def fake_write(model_id, value):
            recorded_writes.append((model_id, value))

        def fake_delete(model_id):
            recorded_deletes.append(model_id)

        with mock.patch.object(server, "write_model_key", side_effect=fake_write), \
             mock.patch.object(server, "delete_model_key", side_effect=fake_delete), \
             mock.patch.object(server, "secret", side_effect=lambda ref: secret_key if any(ref == f"keychain:{mid}/frameflow" for mid, _ in recorded_writes) else ""):
            code, bad = self.req("/api/models/create", {
                "name": "", "provider_name": "DeepSeek", "access": "remote",
                "endpoint": "https://example.invalid/v1", "model": "deepseek-chat", "key": secret_key,
            })
            self.check("校验失败不写入钥匙串", (code, len(recorded_writes)), (400, 0))

            code, created = self.req("/api/models/create", {
                "name": "原子测试模型", "provider_name": "DeepSeek", "access": "remote",
                "endpoint": "https://example.invalid/v1", "model": "deepseek-chat",
                "capabilities": ["text"], "key": secret_key,
            })
            self.check("创建模型成功", code, 201)
            mid = created["model"]["id"]
            self.check("钥匙串账号ID与模型ID严格一致", recorded_writes[-1][0], mid)

            code, bad_upd = self.req("/api/models/update", {
                "id": mid, "name": "破坏更新", "provider_name": "DeepSeek", "access": "remote",
                "endpoint": "http://example.invalid/v1", "model": "deepseek-chat",
                "capabilities": ["text"], "key": "sk-new-should-not-write",
            })
            self.check("更新校验失败不覆盖原Key", (code, len(recorded_writes)), (400, 1))

            code, _ = self.req("/api/models/defaults", {"defaults": {"writer": mid, "storyboard": mid}})
            self.check("单模型设为多岗位默认", code, 200)
            code, blocked = self.req("/api/models/archive", {"id": mid})
            self.check("默认引用拒绝归档", code, 409)
            code, cleared = self.req("/api/models/defaults", {"defaults": {}})
            self.check("允许清空默认模型", (code, cleared["defaults"]), (200, {}))
            code, archived = self.req("/api/models/archive", {"id": mid})
            self.check("清空默认后可归档", (code, bool(archived["model"]["archived_at"])), (200, True))
            code, restored = self.req("/api/models/restore", {"id": mid})
            self.check("归档模型可恢复", (code, restored["model"]["archived_at"]), (200, None))

            code, deleted = self.req("/api/model-keys", {"id": mid, "action": "delete"})
            self.check("钥匙串可删除且重置状态", (code, deleted["model"]["key_ready"], recorded_deletes[-1]), (200, False, mid))

    def test_m6_multiprotocol_discover_lan_and_video_queue(self):
        from providers.base import ProviderError
        from providers.openai_compat import OpenAICompatProvider

        lan_ok = server.validate_model_endpoint("http://192.168.1.23:11434/v1", "local", "openai_compat")
        self.check("局域网本地服务放行", lan_ok, "http://192.168.1.23:11434/v1")
        with self.assertRaises(ValueError):
            server.validate_model_endpoint("http://example.invalid/v1", "local", "openai_compat")

        calls = []
        poll_count = {"n": 0}
        mp4_bytes = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 32

        class MockMultiHandler(server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, payload, status=200, mime="application/json"):
                raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                calls.append(("GET", self.path, self.headers.get("Authorization", "")))
                if self.path == "/empty/v1/models":
                    return self.reply({"data": []})
                if self.path == "/empty/api/tags":
                    return self.reply({"models": []})
                if self.path == "/ollama/v1/models":
                    return self.reply({"data": []})
                if self.path == "/ollama/api/tags":
                    return self.reply({"models": [{"name": "qwen2.5:7b"}, {"name": "qwen2.5vl:7b"}]})
                if self.path == "/media/tasks/vid-9":
                    poll_count["n"] += 1
                    return self.reply({"data": {"status": "succeeded", "result": {"url": f"http://127.0.0.1:{self.server.server_port}/media/video.mp4"}}})
                if self.path == "/media/video.mp4":
                    return self.reply(mp4_bytes, mime="video/mp4")
                return self.reply({"error": "not found"}, 404)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
                calls.append(("POST", self.path, body))
                if self.path == "/media/submit":
                    return self.reply({"data": {"task": {"id": "vid-9"}}})
                return self.reply({"error": "not found"}, 404)

        srv = server.ThreadingHTTPServer(("127.0.0.1", 0), MockMultiHandler)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{srv.server_port}"
            code, presets = self.req("/api/models/presets")
            self.check("预设列表含云端与本地", (code, len(presets["cloud"]) >= 5, len(presets["local"]) >= 4), (200, True, True))

            ephemeral_secret = "sk-ephemeral-discover-4455"
            code, disc = self.req("/api/models/discover", {
                "access": "local", "protocol": "openai_compat",
                "endpoint": base + "/ollama/v1", "key": ephemeral_secret,
            })
            self.check("在线发现Ollama模型", (code, disc["ok"], "qwen2.5:7b" in disc["models"]), (200, True, True))
            with server.connect() as db:
                settings_dump = json.dumps(db.execute("SELECT key, value FROM settings").fetchall(), ensure_ascii=False)
            self.check("临时探测Key不落盘", ephemeral_secret in settings_dump, False)

            empty_ollama = OpenAICompatProvider({"endpoint": base + "/empty/v1", "model": "qwen2.5:7b"})
            with self.assertRaises(ProviderError):
                empty_ollama.test_connection(verify_model=True)

            code, vid_res = self.req("/api/models/create", {
                "name": "本地视频模型", "provider_name": "本地媒体",
                "access": "local", "protocol": "cloud_media",
                "endpoint": base + "/media/submit",
                "poll_endpoint": base + "/media/tasks/{task_id}",
                "task_id_path": "data.task.id", "status_path": "data.status",
                "result_url_path": "data.result.url", "model": "seedance-test",
                "capabilities": ["video"], "category": "动态镜头",
            })
            self.check("模型库允许添加cloud_media视频模型", code, 201)
            vid_model = vid_res["model"]
            p = self.prepare_adopted("视频模型库队列", duration=2)
            p = self.update(p, "role", {"role_id": "video", "model_id": vid_model["id"], "mode": "api"})
            p = self.update(p, "batch", {"role_id": "video", "shot_ids": [p["shots"][0]["id"]],
                                         "count": 1, "seed": 11, "unit_cost": 0, "confirm_paid": True})
            worker = Worker(server.load_queue_jobs, server.update_queue_job, server.provider_for_job,
                            on_completed=server.ingest_worker_result)
            worker.step()
            worker.step()
            code, after = self.req(f"/api/projects/{p['id']}")
            vid_job = next(j for j in after["jobs"] if j["role_id"] == "video")
            self.check("视频队列原子入库生成MP4候选", (code, vid_job["status"], bool(vid_job["asset_id"]),
                                           any(a["mime"] == "video/mp4" for a in after["shots"][0]["candidates"])),
                       (200, "completed", True, True))

            if shutil.which("say") and shutil.which("afconvert"):
                code, say_disc = self.req("/api/models/discover", {
                    "access": "local", "protocol": "macos_say", "endpoint": "",
                })
                self.check("扫描macOS系统音色", (code, say_disc["ok"], len(say_disc["models"]) > 0), (200, True, True))
                code, say_res = self.req("/api/models/create", {
                    "name": "系统中文配音", "provider_name": "macOS 系统语音",
                    "access": "local", "protocol": "macos_say", "model": say_disc["models"][0],
                    "capabilities": ["audio"],
                })
                self.check("模型库添加macos_say", code, 201)
                p = self.update(after, "role", {"role_id": "voice", "model_id": say_res["model"]["id"], "mode": "api"})
                p = self.update(p, "batch", {"role_id": "voice", "shot_ids": [p["shots"][0]["id"]],
                                             "unit_cost": 0, "confirm_paid": True})
                worker.step()
                _, with_voice = self.req(f"/api/projects/{p['id']}")
                self.check("macos_say入库生成WAV候选", any(a["mime"] == "audio/wav" for a in with_voice["shots"][0]["candidates"]), True)
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=3)

    def test_m6_budget_review_presubmit_and_limits(self):
        from providers.base import redact_secret_text

        self.check("裸sk密钥错误脱敏", "sk-secret999" in redact_secret_text("bad key sk-secret999 rejected"), False)
        cfg_file = TEST_DIR / "config.local.json"
        with mock.patch.object(server, "CONFIG_PATH", cfg_file):
            cfg_file.write_text(json.dumps({"providers": {"keep_me": {"type": "macos_say"}}}, ensure_ascii=False), encoding="utf-8")
            code, runtime = self.req("/api/system/runtime")
            self.check("运行环境接口可用", (code, "ollama" in runtime and "macos_say" in runtime and "ffmpeg" in runtime), (200, True))
            code, saved = self.req("/api/settings/limits", {
                "daily_budget_cents": 250, "ffmpeg_path": "/usr/local/bin/ffmpeg",
                "ffprobe_path": "/usr/local/bin/ffprobe", "burn_subtitles": False,
            })
            self.check("limits原子保存", (code, saved["limits"]["daily_budget_cents"], saved["limits"]["burn_subtitles"]), (200, 250, False))
            raw_cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
            self.check("保留原有providers字段", "keep_me" in raw_cfg.get("providers", {}), True)

            p = self.prepare_adopted("预检单日限额回归", duration=2)
            p = self.update(p, "add_shot", {})
            p = self.update(p, "shot", {"shot_id": p["shots"][1]["id"], "title": "镜头2", "visual": "特写",
                                        "narration": "第二句", "prompt": "特写", "camera": "固定", "notes": "", "duration": 2})
            code, p2 = self.upload_candidate(p, p["shots"][1])
            self.check("第二镜头传图", code, 201)
            p = self.update(p2, "select", {"shot_id": p2["shots"][1]["id"], "asset_id": p2["shots"][1]["candidates"][0]["id"]})
            code, remote_m = self.req("/api/models/create", {
                "name": "预检远程", "provider_name": "兼容站", "access": "remote",
                "protocol": "openai_compat", "endpoint": "https://example.invalid/v1",
                "model": "vision-check", "capabilities": ["review"], "key_ref": "env:FRAMEFLOW_TEST_REVIEW_KEY",
            })
            self.check("创建远程预检模型", code, 201)
            with mock.patch.dict(os.environ, {"FRAMEFLOW_TEST_REVIEW_KEY": "sk-review-test-1234"}):
                p = self.update(p, "role", {"role_id": "reviewer", "model_id": remote_m["model"]["id"], "mode": "api"})
                p = self.update(p, "batch", {"role_id": "reviewer", "shot_ids": [p["shots"][0]["id"], p["shots"][1]["id"]],
                                             "unit_cost": 1.5, "confirm_paid": True}, 400)
                p = self.update(p, "batch", {"role_id": "reviewer", "shot_ids": [p["shots"][0]["id"]],
                                             "unit_cost": 1, "confirm_paid": False}, 400)
                p = self.update(p, "batch", {"role_id": "image", "shot_ids": [p["shots"][0]["id"]],
                                             "count": "bad", "unit_cost": 1, "confirm_paid": True}, 400)
            bad_jobs = [{"id": "job_presubmit_test", "status": "queued", "provider": "兼容站",
                         "request_id": "req_presubmit", "attempts": 0, "provider_task_id": "",
                         "kind": "review", "model": "vision-check",
                         "provider_snapshot": {"protocol": "openai_compat", "endpoint": "https://example.invalid/v1",
                                               "model": "vision-check", "key_ref": "env:NONEXISTENT_KEY_XYZ"}}]
            Worker(lambda statuses: [j for j in bad_jobs if j["status"] in statuses],
                   lambda job: None, server.provider_for_job).step()
            self.check("提交前缺凭据不进入unknown_submit", (bad_jobs[0]["status"], bad_jobs[0]["cost_status"], bad_jobs[0]["actual_cost_cents"]),
                       ("failed", "confirmed", 0))

    def test_worker_idempotency_and_unknown_submit(self):
        jobs = [{"id": "job_worker_test", "status": "queued", "provider": "mock",
                 "request_id": "req_worker_test", "attempts": 0, "provider_task_id": ""}]
        saved = []

        def load(statuses):
            return [j for j in jobs if j["status"] in statuses]

        def update(job):
            saved.append(dict(job))

        class FakeProvider:
            def submit(self, job, request_id):
                return {"status": "running", "task_id": "task-1"}

            def poll(self, task_id, job=None):
                return {"status": "completed", "text": "完成"}

        worker = Worker(load, update, lambda name: FakeProvider())
        worker.step()
        self.check("队列提交后进入running", jobs[0]["status"], "running")
        self.check("provider任务ID落库", jobs[0]["provider_task_id"], "task-1")
        worker.step()
        self.check("轮询完成文本", jobs[0]["result_text"], "完成")
        self.check("完成状态", jobs[0]["status"], "completed")
        self.check("写入次数可追踪", len(saved) >= 2, True)

        unknown = [{"id": "job_unknown", "status": "submitting", "provider": "mock",
                    "request_id": "req_unknown", "attempts": 1, "provider_task_id": ""}]
        Worker(lambda statuses: [j for j in unknown if j["status"] in statuses],
               lambda job: None, lambda name: FakeProvider())
        self.check("重启后中断提交进入unknown_submit", unknown[0]["status"], "unknown_submit")

    def test_multitrack_prompt_text_and_adopted_export(self):
        p = self.prepare_adopted("多轨与文本结果回归", duration=2)
        shot = p["shots"][0]
        self.check("图片进入关键帧槽", shot["slots"]["keyframe"], shot["selected"])
        p = self.configure(p, "video", "test-video")
        p = self.update(p, "batch", {"role_id": "video", "shot_ids": [shot["id"]],
                                     "count": 1, "seed": 7, "unit_cost": 0})
        video_job = p["jobs"][-1]
        self.check("视频批次引用关键帧", video_job["reference_asset_id"], shot["slots"]["keyframe"])
        code, p = self.upload_raw(p, p["shots"][0], video_job, "镜头.mp4",
                                  b"\x00\x00\x00\x18ftypisom" + b"\x00" * 32)
        self.check("视频候选回填", code, 201)
        video_asset = p["shots"][0]["candidates"][-1]
        p = self.update(p, "select", {"shot_id": shot["id"], "asset_id": video_asset["id"], "slot": "clip"})
        self.check("视频进入视频槽", p["shots"][0]["slots"]["clip"], video_asset["id"])
        self.check("关键帧槽不被视频顶替", p["shots"][0]["slots"]["keyframe"], shot["slots"]["keyframe"])
        self.check("selected兼容视频", p["shots"][0]["selected"], video_asset["id"])

        p = self.configure(p, "voice", "test-voice")
        p = self.update(p, "batch", {"role_id": "voice", "shot_ids": [shot["id"]],
                                     "count": 1, "unit_cost": 0})
        voice_job = p["jobs"][-1]
        wav_buffer = io.BytesIO()
        with wave.open(wav_buffer, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(8000)
            wav.writeframes(b"\x00\x00" * 8000)
        code, p = self.upload_raw(p, p["shots"][0], voice_job, "配音.wav", wav_buffer.getvalue())
        self.check("WAV回填", code, 201)
        voice_asset = p["shots"][0]["candidates"][-1]
        self.check("WAV探测真实时长", voice_asset["duration_sec"], 1.0)
        p = self.update(p, "select", {"shot_id": shot["id"], "asset_id": voice_asset["id"], "slot": "voice"})
        self.check("音频进入配音槽", p["shots"][0]["slots"]["voice"], voice_asset["id"])
        self.check("音频不改变画面selected", p["shots"][0]["selected"], video_asset["id"])
        p = self.update(p, "shot", {"shot_id": shot["id"], "duration": 0.5})
        p = self.update(p, "align_durations", {})
        self.check("按配音加0.3秒校时", p["shots"][0]["duration"], 1.3)

        p = self.update(p, "build_prompt", {"shot_id": shot["id"]})
        self.check("提示词包含画面", "画面" in p["shots"][0]["prompt"], True)
        p = self.update(p, "shot", {"shot_id": shot["id"], "visual": "新的画面描述"})
        self.check("提示词待核对标记", p["shots"][0]["prompt_stale"], True)

        p = self.update(p, "insert_shot", {"after_id": shot["id"]})
        inserted = p["shots"][1]
        self.check("中间插入镜头", len(p["shots"]), 2)
        p = self.update(p, "archive_shot", {"shot_id": inserted["id"]})
        self.check("空镜头可归档", p["shots"][1]["archived"], True)

        code, p = self.upload_final(p)
        self.check("多轨成片绑定成功", p["binding_valid"], True)
        code, bundle = self.req(f"/api/projects/{p['id']}/export")
        self.check("多轨项目包", code, 200)
        with zipfile.ZipFile(io.BytesIO(bundle)) as z:
            names = z.namelist()
            self.check("导出可读画面轨道", any(n.startswith("adopted/01_") and "画面" in n for n in names), True)
            self.check("导出可读配音轨道", any(n.startswith("adopted/01_") and "配音" in n for n in names), True)

        p = self.make_project("文本回填回归", duration=2)
        p = self.make_shots(p, 1)
        p = self.configure(p, "writer", "test-writer")
        p = self.update(p, "batch", {"role_id": "writer", "unit_cost": 0})
        job = p["jobs"][0]
        code, p = self.req(f"/api/projects/{p['id']}/job_text_result",
                           {"rev": p["rev"], "job_id": job["id"], "text": "第一行\n第二行"})
        self.check("保存编剧文本结果", code, 200)
        p = self.req(f"/api/projects/{p['id']}/apply_text_result",
                     {"rev": p["rev"], "job_id": job["id"]})[1]
        self.check("编剧结果写入脚本", p["script"], "第一行\n第二行")
        p = self.update(p, "job_status", {"job_id": job["id"], "status": "cancelled"}, 400)

    def test_worker_callback_and_stale_page_preserve_queue(self):
        jobs = [{"id": "job_callback", "status": "queued", "provider": "mock",
                 "request_id": "req_callback", "attempts": 0, "provider_task_id": ""}]
        saved = []

        class FakeProvider:
            def submit(self, job, request_id):
                return {"status": "completed", "text": "ok"}

        def completed(job, result):
            job["asset_id"] = "asset_cccccccccccc"
            return job

        worker = Worker(lambda statuses: [j for j in jobs if j["status"] in statuses],
                        lambda job: saved.append(dict(job)), lambda name: FakeProvider(),
                        on_completed=completed)
        worker.step()
        self.check("worker回调后的asset_id不被旧字典覆盖", saved[-1].get("asset_id"), "asset_cccccccccccc")

        p = self.make_project("队列并发回归", duration=2)
        p = self.make_shots(p, 1)
        p = self.configure(p, "image", "test-image")
        p = self.update(p, "role", {"role_id": "image", "provider": "test", "model": "test-image",
                                     "notes": "隔离测试", "mode": "api", "seed": False})
        p = self.update(p, "batch", {"role_id": "image", "shot_ids": [p["shots"][0]["id"]],
                                     "count": 1, "seed": 1, "unit_cost": 0, "confirm_paid": True})
        stale = server.load_project(p["id"])
        live_job = next(job for job in server.load_queue_jobs(["queued"]) if job["project_id"] == p["id"])
        live_job["status"] = "running"
        server.update_queue_job(live_job)
        stale["name"] = "页面编辑后的项目"
        server.save_project(stale)
        fresh = server.load_project(p["id"])
        self.check("旧页面编辑不把运行中任务重置", fresh["jobs"][0]["status"], "running")
        self.check("任务表没有全表重写或重复", len(fresh["jobs"]), 1)
        self.check("项目编辑仍保存", fresh["name"], "页面编辑后的项目")

        ingest_p = self.make_project("队列素材入库回归", duration=2)
        ingest_p = self.make_shots(ingest_p, 1)
        ingest_p = self.configure(ingest_p, "image", "test-image")
        ingest_p = self.update(ingest_p, "role", {"role_id": "image", "provider": "test", "model": "test-image",
                                                  "notes": "隔离测试", "mode": "api", "seed": False})
        ingest_p = self.update(ingest_p, "batch", {"role_id": "image", "shot_ids": [ingest_p["shots"][0]["id"]],
                                                   "count": 1, "seed": 1, "unit_cost": 0, "confirm_paid": True})
        queued = next(job for job in server.load_queue_jobs(["queued"]) if job["project_id"] == ingest_p["id"])

        class ContentProvider:
            def submit(self, job, request_id):
                return {"status": "completed", "content": PNG, "ext": ".png", "mime": "image/png"}

        Worker(lambda statuses: [job for job in [queued] if job["status"] in statuses],
               server.update_queue_job, lambda name: ContentProvider(),
               on_completed=server.ingest_worker_result).step()
        ingested = server.load_project(ingest_p["id"])
        self.check("真实入库回调保留asset_id", bool(ingested["jobs"][0].get("asset_id")), True)
        self.check("真实入库回调生成候选", len(ingested["shots"][0]["candidates"]), 1)

    def test_storyboard_json_append_and_preview(self):
        p = self.make_project("空分镜JSON回归", duration=6)
        p = self.update(p, "script", {"script": "第一句\n第二句\n第三句"})
        p = self.configure(p, "storyboard", "test-storyboard")
        p = self.update(p, "batch", {"role_id": "storyboard", "unit_cost": 0})
        job = p["jobs"][0]
        self.check("分镜提示词明确JSON数组", "JSON 数组" in job["prompt"], True)
        rows = [
            {"title": "镜头一", "visual": "画面一", "narration": "第一句", "duration": 2, "camera": "固定", "prompt": "提示一"},
            {"title": "镜头二", "visual": "画面二", "narration": "第二句", "duration": 2, "camera": "推进", "prompt": "提示二"},
            {"title": "镜头三", "visual": "画面三", "narration": "第三句", "duration": 2, "camera": "拉远", "prompt": "提示三"},
        ]
        code, p = self.req(f"/api/projects/{p['id']}/job_text_result",
                           {"rev": p["rev"], "job_id": job["id"], "text": json.dumps(rows, ensure_ascii=False)})
        self.check("保存分镜JSON结果", code, 200)
        code, preview = self.req(f"/api/projects/{p['id']}/preview_text_result",
                                 {"rev": p["rev"], "job_id": job["id"]})
        self.check("分镜应用预览接口", code, 200)
        self.check("空分镜预览全部新增", preview["append_count"], 3)
        code, p = self.req(f"/api/projects/{p['id']}/apply_text_result",
                           {"rev": p["rev"], "job_id": job["id"]})
        self.check("空分镜应用JSON成功", code, 200)
        self.check("空分镜自动追加3个镜头", len(p["shots"]), 3)
        self.check("新增镜头字段完整", p["shots"][2]["title"], "镜头三")

        rows.append({"title": "镜头四", "visual": "画面四", "narration": "第四句", "duration": 2})
        code, p = self.req(f"/api/projects/{p['id']}/job_text_result",
                           {"rev": p["rev"], "job_id": job["id"], "text": json.dumps(rows, ensure_ascii=False)})
        self.check("追加更多分镜结果", code, 200)
        code, preview = self.req(f"/api/projects/{p['id']}/preview_text_result",
                                 {"rev": p["rev"], "job_id": job["id"]})
        self.check("已有分镜预览更新3新增1", [preview["update_count"], preview["append_count"]], [3, 1])
        old_ids = [s["id"] for s in p["shots"]]
        code, p = self.req(f"/api/projects/{p['id']}/apply_text_result",
                           {"rev": p["rev"], "job_id": job["id"]})
        self.check("超过现有镜头数不静默丢弃", code, 200)
        self.check("应用后4个镜头", len(p["shots"]), 4)
        self.check("原镜头ID全部保留", [s["id"] for s in p["shots"][:3]], old_ids)

    def test_schema2_rev_stability_and_migration(self):
        with server.connect() as db:
            version = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.check("数据库为schema 2", version, "2")
        self.check("jobs/assets/settings表存在", {"jobs", "assets", "settings"}.issubset(tables), True)

        p = self.make_project("rev稳定性回归", duration=2)
        p = self.make_shots(p, 1)
        p = self.configure(p, "image", "test-image")
        before = p["rev"]
        p = self.update(p, "batch", {"role_id": "image", "shot_ids": [p["shots"][0]["id"]],
                                     "count": 1, "unit_cost": 0})
        self.check("批次不递增项目rev", p["rev"], before)
        code, p = self.upload_candidate(p, p["shots"][0])
        self.check("候选回填不递增项目rev", p["rev"], before)
        asset = p["shots"][0]["candidates"][0]
        p = self.update(p, "candidate", {"shot_id": p["shots"][0]["id"], "asset_id": asset["id"],
                                         "rating": 5, "notes": "评分"})
        self.check("评分不递增项目rev", p["rev"], before)
        p = self.update(p, "select", {"shot_id": p["shots"][0]["id"], "asset_id": asset["id"]})
        self.check("采用槽位递增项目rev", p["rev"], before + 1)

        migration_dir = TEST_DIR / "migration-v1"
        migration_dir.mkdir()
        source = sqlite3.connect(migration_dir / "frameflow.sqlite3")
        source.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        source.execute("CREATE TABLE projects (id TEXT PRIMARY KEY, document TEXT NOT NULL)")
        source.execute("INSERT INTO meta VALUES ('schema_version','1')")
        doc = server.new_project("迁移样本")
        shot = server.new_shot(0, "迁移镜头", "迁移画面", "迁移旁白")
        asset = {"id": "asset_aaaaaaaaaaaa", "name": "样本.png", "file": "asset_aaaaaaaaaaaa.png",
                 "mime": "image/png", "bytes": 1, "sha256": "a" * 64,
                 "created_at": "2026-12-06 10:00:00", "job_id": None, "source": "test",
                 "rating": 0, "notes": ""}
        shot["candidates"] = [asset]
        shot["selected"] = asset["id"]
        doc["shots"] = [shot]
        doc["jobs"] = [{"id": "job_aaaaaaaaaaaa", "batch_id": "batch_a", "shot_id": shot["id"],
                        "shot_title": shot["title"], "kind": "image", "role_id": "image",
                        "provider": "test", "model": "test", "prompt": "p", "seed": 1,
                        "status": "waiting_external", "estimated_cost": 0,
                        "estimated_cost_cents": 0, "created_at": doc["created_at"],
                        "asset_id": None, "reference_asset_id": None, "parameters": {},
                        "execution": "manual", "error": ""}]
        source.execute("INSERT INTO projects VALUES (?,?)",
                       (doc["id"], json.dumps(doc, ensure_ascii=False)))
        source.commit()
        module_path = ROOT / "migrations" / "002_拆表与全局设置.py"
        spec = importlib.util.spec_from_file_location("migration_under_test", module_path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        result = migration.migrate(source, migration_dir, migration_dir / "backups")
        source.commit()
        source.close()
        self.check("迁移前生成备份", Path(result["backup"]).is_dir(), True)
        migrated = sqlite3.connect(migration_dir / "frameflow.sqlite3")
        try:
            self.check("迁移后schema 2", migrated.execute(
                "SELECT value FROM meta WHERE key='schema_version'").fetchone()[0], "2")
            self.check("迁移保留项目", migrated.execute("SELECT COUNT(*) FROM projects").fetchone()[0], 1)
            self.check("迁移拆分任务", migrated.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 1)
            self.check("迁移拆分素材", migrated.execute("SELECT COUNT(*) FROM assets").fetchone()[0], 1)
            self.check("迁移保留摘要", json.loads(migrated.execute(
                "SELECT summary_json FROM projects").fetchone()[0])["shot_count"], 1)
        finally:
            migrated.close()

    def test_frontend_contract_and_version(self):
        code, health = self.req("/api/health")
        self.check("健康检查", code, 200)
        self.check("应用版本0.3.3", health["version"], "0.3.3")
        self.check("双模运行标识", health["mode"], "local-dual")
        js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
        for needle in ["style_anchor: v.style_anchor", 'mode: form.querySelector(`[name="mode-${role.id}"]`)',
                       "function refreshJobsView()", "async function uploadFiles", "data-dropzone",
                       "function lightboxModal", "function compareModal", "function jobDetailModal",
                       "toggle-archived-projects", "toggle-archived-candidates", "upload-bgm",
                       'role-model-select-${r.id}', 'model_id: form.querySelector(\'[name="model_id"]\')',
                       'uploadFile(el.dataset.id, el.dataset.job, false, "candidate")',
                       "discover-models", "restore-model", "role-default", "edit-limits",
                       "remove-reference", "stop-animatic", "data-task-filter",
                       "batch-total-preview", "batch-paid-confirm", "roles_bulk",
                       "parseExtraHeaders", "当前无活跃项目，已自动显示归档项目",
                       "quick-switch-project", "data-model-filter", "save-all-roles",
                       "clone-model", "add-model-for-role", "scan-custom-local",
                       "quick-add-custom-local", "batch-role-warning", "lightbox-nav",
                       "toggle-hide-cancelled", "shot-tracks", "slot-summary",
                       "model-bind-role", "Bionic"]:
            self.check("前端契约 " + needle, needle in js, True)
        self.check("本地模式开放可选Key输入", 'isLocal || isSay ? "none"' in js, False)
        self.check("修复岗位卡片重复id", 'id="model-${r.id}"' in js, False)
        source = (ROOT / "server.py").read_text(encoding="utf-8")
        self.check("save_project不再全表删除jobs", "DELETE FROM jobs WHERE project_id" in source, False)
        self.check("save_project不再全表删除assets", 'DELETE FROM assets WHERE project_id=?"' in source, False)
        self.check("render执行不持全局锁", "never hold the global" in source, True)
        launcher = (WORKSPACE / "启动视频工作台.command").read_text(encoding="utf-8")
        self.check("启动脚本核验frameflow标识", '"frameflow"' in launcher, True)

    def test_v033_bionic_local_key_presets_and_clone_reuse(self):
        from providers.base import redact_secret_text

        code, presets = self.req("/api/models/presets")
        self.check("预设扩展覆盖主流云端与本地", (code, len(presets["cloud"]) >= 12, len(presets["local"]) >= 7), (200, True, True))
        cloud_ids = {item["id"] for item in presets["cloud"]}
        local_ids = {item["id"] for item in presets["local"]}
        self.check("含Bionic与LM Studio本地预设", {"bionic", "lm_studio", "ollama", "open_webui"}.issubset(local_ids), True)
        self.check("含Gemini/智谱/Kimi/MiniMax/OpenRouter/万相生图预设",
                   {"gemini_openai", "zhipu_glm", "moonshot_kimi", "minimax_openai", "openrouter", "dashscope_wanx_img"}.issubset(cloud_ids),
                   True)

        bionic_token = "bionic_local_secret_7788"
        self.check("脱敏覆盖AIza与bionic前缀",
                   "AIzaSyTestKey123456" not in redact_secret_text("err AIzaSyTestKey123456")
                   and bionic_token not in redact_secret_text("err " + bionic_token),
                   True)

        class MockBionicHandler(server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, payload, status=200):
                raw = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.headers.get("Authorization") != f"Bearer {bionic_token}":
                    return self.reply({"error": "missing bearer token"}, 401)
                if self.path == "/v1/models":
                    return self.reply({"data": [{"id": "bionic-qwen"}, {"id": "bionic-vl"}]})
                return self.reply({"error": "not found"}, 404)

        srv = server.ThreadingHTTPServer(("127.0.0.1", 0), MockBionicHandler)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        stored_keys = {}

        def fake_write(model_id, value):
            stored_keys[f"keychain:{model_id}/frameflow"] = value

        def fake_secret(ref):
            return stored_keys.get(ref, "")

        try:
            endpoint = f"http://127.0.0.1:{srv.server_port}/v1"
            code, unauth = self.req("/api/models/discover", {
                "access": "local", "protocol": "openai_compat", "endpoint": endpoint,
            })
            self.check("本地鉴权服务无Key给出提示", (code, "Bionic" in unauth.get("error", "") or "API Key" in unauth.get("error", "")), (400, True))

            code, disc = self.req("/api/models/discover", {
                "access": "local", "protocol": "openai_compat", "endpoint": endpoint, "key": bionic_token,
            })
            self.check("本地Bionic带Key拉取模型成功", (code, disc["ok"], "bionic-qwen" in disc["models"]), (200, True, True))

            with mock.patch.object(server, "write_model_key", side_effect=fake_write), \
                 mock.patch.object(server, "secret", side_effect=fake_secret), \
                 mock.patch("providers.base.secret", side_effect=fake_secret):
                code, created = self.req("/api/models/create", {
                    "name": "Bionic · Qwen", "provider_name": "Bionic", "access": "local",
                    "protocol": "openai_compat", "endpoint": endpoint, "model": "bionic-qwen",
                    "capabilities": ["text"], "key": bionic_token,
                })
                self.check("本地Bionic带Key创建入钥匙串", (code, created["model"]["auth_mode"], created["model"]["key_ready"]), (201, "keychain", True))
                m1 = created["model"]
                code, tested = self.req("/api/models/test", {"id": m1["id"]})
                self.check("本地Bionic连接测试通过", (code, tested["ok"]), (200, True))

                code, disc_clone = self.req("/api/models/discover", {
                    "access": "local", "protocol": "openai_compat", "endpoint": endpoint, "clone_key_from": m1["id"],
                })
                self.check("同主机clone_key_from免输Key拉取列表", (code, disc_clone["ok"], "bionic-vl" in disc_clone["models"]), (200, True, True))

                code, cloned = self.req("/api/models/create", {
                    "name": "Bionic · VL", "provider_name": "Bionic", "access": "local",
                    "protocol": "openai_compat", "endpoint": endpoint, "model": "bionic-vl",
                    "capabilities": ["review"], "clone_key_from": m1["id"],
                })
                self.check("同主机clone_key_from创建第二个模型", (code, cloned["model"]["auth_mode"], cloned["model"]["key_ready"]), (201, "keychain", True))
                self.check("克隆模型写入独立钥匙串账号", f"keychain:{cloned['model']['id']}/frameflow" in stored_keys, True)

                code, bad_clone = self.req("/api/models/create", {
                    "name": "跨主机盗用测试", "provider_name": "Bionic", "access": "local",
                    "protocol": "openai_compat", "endpoint": "http://127.0.0.1:9999/v1", "model": "evil",
                    "capabilities": ["text"], "clone_key_from": m1["id"],
                })
                self.check("禁止跨主机复用凭据", code, 400)

                with server.connect() as db:
                    raw_lib = db.execute("SELECT value FROM settings WHERE key='model_library'").fetchone()[0]
                self.check("数据库绝不存本地Bionic明文Key", bionic_token in raw_lib, False)
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=3)

    def test_v032_prompts_storyboard_fences_and_review_keyframe(self):
        from providers.base import PreSubmitError

        captured = []

        class MockPromptHandler(server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
                captured.append(body)
                resp = json.dumps({"choices": [{"message": {"content": [{"type": "text", "text": "第一行"}, {"type": "text", "text": "第二行"}]}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        srv = server.ThreadingHTTPServer(("127.0.0.1", 0), MockPromptHandler)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            provider = OpenAICompatProvider({"endpoint": f"http://127.0.0.1:{srv.server_port}/v1", "model": "local-llm"})
            provider.data_dir = TEST_DIR
            writer_res = provider.submit({
                "kind": "text", "role_id": "writer", "prompt": "撰写脚本",
                "parameters": {"brief": {"topic": "咖啡清晨", "audience": "年轻人", "style": "自然光", "style_anchor": "陶瓷杯", "ratio": "9:16", "duration": 15}},
            }, "req-w1")
            self.check("兼容list结构文本响应", writer_res["text"], "第一行\n第二行")
            self.check("本地模型返回0元confirmed", (writer_res["cost_status"], writer_res["actual_cost_cents"]), ("confirmed", 0))
            writer_msg = captured[-1]["messages"][1]["content"]
            self.check("编剧提示词注入任务书主题与锚点", "咖啡清晨" in writer_msg and "陶瓷杯" in writer_msg, True)

            provider.submit({
                "kind": "text", "role_id": "storyboard", "prompt": "拆镜头",
                "parameters": {"brief": {"topic": "咖啡清晨"}, "script": "镜头一旁白\n镜头二旁白"},
            }, "req-s1")
            sb_msg = captured[-1]["messages"][1]["content"]
            self.check("分镜提示词注入完整脚本", "镜头一旁白" in sb_msg and "镜头二旁白" in sb_msg, True)

            fenced = "<think>内部思考</think>\n```json\n[{\"title\":\"开场\",\"visual\":\"窗边光\",\"narration\":\"早安\",\"duration\":3}]\n```"
            parsed_rows = server.storyboard_result_rows({"result_text": fenced})
            self.check("自动剥离think与markdown围栏", (len(parsed_rows), parsed_rows[0]["title"]), (1, "开场"))
            with self.assertRaises(ValueError):
                server.storyboard_result_rows({"result_text": '[{"title": "截断未闭合"'})

            p = self.prepare_adopted("预检关键帧回退回归", duration=2)
            shot = p["shots"][0]
            keyframe_id = shot["slots"]["keyframe"]
            code, p = self.upload_raw(p, shot, None, "动态.mp4", b"\x00\x00\x00\x18ftypisom" + b"\x00" * 32)
            self.check("上传动态视频候选", code, 201)
            clip_id = p["shots"][0]["candidates"][-1]["id"]
            p = self.update(p, "select", {"shot_id": shot["id"], "asset_id": clip_id, "slot": "clip"})
            p = self.configure(p, "reviewer", "vision-model")
            p = self.update(p, "batch", {"role_id": "reviewer", "shot_ids": [shot["id"]], "unit_cost": 0})
            review_job = next(j for j in p["jobs"] if j["role_id"] == "reviewer")
            self.check("预检任务记录keyframe兜底ID", review_job["parameters"].get("keyframe_asset_id"), keyframe_id)
            provider.submit(review_job, "req-rev1")
            rev_content = captured[-1]["messages"][1]["content"]
            self.check("预检视频自动回退发送关键帧图片", rev_content[1]["image_url"]["url"].startswith("data:image/png;base64,"), True)
            self.check("预检文本注入分镜画面与核查项", "画面1" in rev_content[0]["text"] and "角色一致性" in rev_content[0]["text"], True)

            no_kf_job = copy.deepcopy(review_job)
            no_kf_job["parameters"]["keyframe_asset_id"] = None
            with self.assertRaises(PreSubmitError):
                provider.submit(no_kf_job, "req-rev2")
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=3)

    def test_v032_copy_refs_remove_ref_roles_sync_and_cloud_media_headers(self):
        p1 = self.make_project("参考图源项目", duration=4)
        code, p1 = self.upload_raw(p1, None, None, "参考A.png", PNG, target="reference")
        self.check("上传参考图A", code, 201)
        code, p1 = self.upload_raw(p1, None, None, "参考B.png", PNG, target="reference")
        self.check("上传参考图B", code, 201)
        self.check("源项目有2张参考图", len(p1["reference_assets"]), 2)

        code, p2 = self.req("/api/projects", {"name": "参考图复制项目", "copy_from": p1["id"]})
        self.check("复制项目成功", code, 201)
        self.check("新项目独立拥有2张参考图", len(p2["reference_assets"]), 2)
        p1_ids = {a["id"] for a in p1["reference_assets"]}
        p2_ids = {a["id"] for a in p2["reference_assets"]}
        self.check("复制参考图生成独立资产ID", p1_ids.isdisjoint(p2_ids), True)
        self.check("复制参考图物理文件存在", all((TEST_DIR / "media" / a["file"]).is_file() for a in p2["reference_assets"]), True)

        p2 = self.update(p2, "remove_reference", {"asset_id": p2["reference_assets"][0]["id"]})
        self.check("移除新项目参考图剩1张", len(p2["reference_assets"]), 1)
        _, p1_fresh = self.req(f"/api/projects/{p1['id']}")
        self.check("源项目参考图未被抢占或删除", len(p1_fresh["reference_assets"]), 2)

        code, mres = self.req("/api/models/create", {
            "name": "同步测试模型", "provider_name": "Ollama", "access": "local",
            "protocol": "openai_compat", "endpoint": "http://127.0.0.1:11434/v1",
            "model": "qwen2.5:7b", "capabilities": ["text"],
        })
        self.check("创建本地文本模型", code, 201)
        mid = mres["model"]["id"]
        bulk_roles = copy.deepcopy(p2["roles"])
        bulk_roles[0].update(model_id=mid, mode="api")
        p2 = self.update(p2, "roles_bulk", {"roles": bulk_roles})
        self.check("批量更新岗位落库", (p2["roles"][0]["model_id"], p2["roles"][0]["mode"]), (mid, "api"))
        code, set_res = self.req("/api/settings", {"default_roles": p2["roles"]})
        self.check("保存default_roles同步model_defaults", (code, set_res["defaults"].get("writer")), (200, mid))
        p2_clear = copy.deepcopy(p2["roles"])
        p2_clear[0].pop("model_id", None)
        p2_clear[0].update(provider="待选择", model="", mode="manual")
        p2 = self.update(p2, "roles_bulk", {"roles": p2_clear})
        code, blocked = self.req("/api/models/archive", {"id": mid})
        self.check("仅被默认岗位引用也禁止归档", code, 409)
        code, _ = self.req("/api/models/defaults", {"defaults": {}})
        self.check("清空defaults同步清空default_roles", code, 200)
        code, _ = self.req("/api/models/archive", {"id": mid})
        self.check("清空后允许归档", code, 200)

        with mock.patch.object(server, "write_model_key"), \
             mock.patch.object(server, "secret", return_value="sk-remote-old-key"):
            code, rm = self.req("/api/models/create", {
                "name": "切本地清Key", "provider_name": "云端", "access": "remote",
                "protocol": "openai_compat", "endpoint": "https://example.invalid/v1",
                "model": "m1", "capabilities": ["text"], "key": "sk-remote-old-key",
            })
            self.check("创建远程模型", code, 201)
            code, switched = self.req("/api/models/update", {
                "id": rm["model"]["id"], "name": "切本地清Key", "provider_name": "Ollama",
                "access": "local", "protocol": "openai_compat",
                "endpoint": "http://127.0.0.1:11434/v1", "model": "m1", "capabilities": ["text"],
            })
            self.check("远程改本地自动清旧key_ref", (code, switched["model"]["auth_mode"]), (200, "none"))

        code, _ = self.req("/api/models/create", {
            "name": "缺占位符", "provider_name": "媒体", "access": "local", "protocol": "cloud_media",
            "endpoint": "http://127.0.0.1:8188/submit", "poll_endpoint": "http://127.0.0.1:8188/tasks/fixed",
            "model": "v1", "capabilities": ["video"],
        })
        self.check("拒绝缺少task_id占位符的轮询地址", code, 400)
        code, _ = self.req("/api/models/create", {
            "name": "非法请求头", "provider_name": "媒体", "access": "local", "protocol": "cloud_media",
            "endpoint": "http://127.0.0.1:8188/submit", "poll_endpoint": "http://127.0.0.1:8188/tasks/{task_id}",
            "model": "v1", "capabilities": ["video"], "extra_headers": {"Authorization": "Bearer hack"},
        })
        self.check("拒绝覆盖受保护Authorization头", code, 400)

        seen_headers = []

        class AsyncImgHandler(server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                seen_headers.append(self.headers.get("X-DashScope-Async"))
                raw = json.dumps({"output": {"task_id": "img-task-7"}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path == "/tasks/img-task-7":
                    raw = json.dumps({"output": {"task_status": "SUCCEEDED", "url": f"http://127.0.0.1:{self.server.server_port}/img.png"}}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(PNG)))
                    self.end_headers()
                    self.wfile.write(PNG)

        srv = server.ThreadingHTTPServer(("127.0.0.1", 0), AsyncImgHandler)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{srv.server_port}"
            cm = CloudMediaProvider({
                "image_endpoint": base + "/submit", "poll_endpoint": base + "/tasks/{task_id}",
                "task_id_path": "output.task_id", "status_path": "output.task_status",
                "result_url_path": "output.url", "extra_headers": {"X-DashScope-Async": "enable"},
                "model": "wanx-img",
            })
            sub = cm.submit({"kind": "image", "prompt": "晨光咖啡"}, "req-img-async")
            self.check("cloud_media异步生图提交与自定义请求头", (sub["task_id"], seen_headers[-1]), ("img-task-7", "enable"))
            polled = cm.poll("img-task-7", {"kind": "image"})
            self.check("cloud_media异步生图轮询下载PNG", (polled["status"], polled["mime"], polled["content"]), ("completed", "image/png", PNG))
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=3)

    def test_v032_worker_resilience_retry_cancel_and_render_fixes(self):
        jobs = [{"id": "job_ingest_err", "status": "queued", "provider": "mock",
                 "request_id": "req_ie", "attempts": 0, "provider_task_id": ""}]

        class GoodProvider:
            def submit(self, job, request_id):
                return {"status": "completed", "content": PNG, "ext": ".png", "mime": "image/png"}

        def bad_ingest(_job, _result):
            raise RuntimeError("模拟入库磁盘满")

        Worker(lambda s: [j for j in jobs if j["status"] in s], lambda j: None,
               lambda _j: GoodProvider(), on_completed=bad_ingest).step()
        self.check("on_completed异常转failed不卡死", (jobs[0]["status"], "模拟入库磁盘满" in jobs[0]["error"]), ("failed", True))
        self.check("无actual_cost_cents不伪造confirmed", jobs[0]["cost_status"], "unknown")

        poll_calls = {"n": 0}
        running_jobs = [{"id": "job_backoff", "status": "running", "provider": "mock",
                         "request_id": "req_bo", "attempts": 1, "provider_task_id": "t-bo"}]

        class SlowProvider:
            def poll(self, task_id, job=None):
                poll_calls["n"] += 1
                return {"status": "running", "task_id": task_id}

        w = Worker(lambda s: [j for j in running_jobs if j["status"] in s], lambda j: None, lambda _j: SlowProvider())
        w.step(respect_backoff=True)
        w.step(respect_backoff=True)
        self.check("轮询退避抑制连续高频调用", poll_calls["n"], 1)

        p = self.make_project("重试与取消回归", duration=4)
        p = self.make_shots(p, 1)
        p = self.configure(p, "writer", "test-w")
        p = self.update(p, "role", {"role_id": "writer", "provider": "missing-p", "model": "test-w", "mode": "api"})
        p = self.update(p, "batch", {"role_id": "writer", "unit_cost": 0, "confirm_paid": True})
        job_id = p["jobs"][0]["id"]
        Worker(server.load_queue_jobs, server.update_queue_job, server.provider_for_job).step()
        _, p = self.req(f"/api/projects/{p['id']}")
        self.check("缺供应商归类提交前0元失败", (p["jobs"][0]["status"], p["jobs"][0]["cost_status"], p["jobs"][0]["actual_cost_cents"]), ("failed", "confirmed", 0))
        p = self.update(p, "job_status", {"job_id": job_id, "status": "queued"})
        self.check("提交前0元失败API任务允许重试入队", (p["jobs"][0]["status"], p["jobs"][0]["cost_status"]), ("queued", "estimated"))

        cancelled_ids = []

        class CancelProvider:
            def cancel(self, task_id):
                cancelled_ids.append(task_id)

        live = server.load_project(p["id"])
        live["jobs"][0]["status"] = "running"
        live["jobs"][0]["provider_task_id"] = "remote-task-88"
        server.update_queue_job(live["jobs"][0])
        _, p = self.req(f"/api/projects/{p['id']}")
        with mock.patch.object(server, "provider_for_job", return_value=CancelProvider()):
            p = self.update(p, "job_status", {"job_id": job_id, "status": "cancelled"})
        self.check("取消运行中API任务通知provider.cancel", (p["jobs"][0]["status"], cancelled_ids), ("cancelled", ["remote-task-88"]))

        proj = server.new_project("渲染细节回归")
        shot = server.new_shot(0, "静图镜头", "画面", "旁白", 3)
        shot["candidates"] = [{"id": "asset_111111111111", "file": "asset_111111111111.png", "mime": "image/png", "sha256": "1" * 64}]
        shot["slots"]["keyframe"] = "asset_111111111111"
        shot["selected"] = "asset_111111111111"
        proj["shots"] = [shot]
        proj["bgm_asset"] = {"id": "asset_222222222222", "file": "asset_222222222222.wav", "mime": "audio/wav", "sha256": "2" * 64}
        cmd = render.build_command(proj, TEST_DIR, TEST_DIR / "out.mp4", "ffmpeg", subtitles_path=Path("/tmp/a[1],b;c.srt"))
        self.check("静图补齐framerate 30", "-framerate" in cmd and "30" in cmd, True)
        fc = cmd[cmd.index("-filter_complex") + 1]
        self.check("BGM混音开启normalize=0", "normalize=0" in fc, True)
        self.check("字幕路径转义方括号逗号分号", r"\[" in fc and r"\," in fc and r"\;" in fc, True)
        with self.assertRaises(ValueError):
            render.build_command(proj, TEST_DIR, TEST_DIR / "out.mp4", "ffmpeg", verify_files=True)

        fake_bin = TEST_DIR / "fake-ffprobe-v032"
        fake_bin.write_text('#!/usr/bin/env python3\nimport json\nprint(json.dumps({"format":{"duration":"7.25"},"streams":[{"width":640,"height":360}]}))\n', encoding="utf-8")
        fake_bin.chmod(0o755)
        with mock.patch.object(server, "load_config", return_value={"limits": {"ffprobe_path": str(fake_bin)}}):
            probed = server.probe_media(TEST_DIR / "dummy.mp4", "video/mp4", ".mp4")
        self.check("probe_media读取config中的ffprobe_path", (probed["duration_sec"], probed["width"], probed["height"]), (7.25, 640, 360))

    def test_workspace_guardrails_and_release_window(self):
        self.check("当前真实工作区符合唯一文件白名单", check_workspace_hygiene(), [])
        sandbox_ws = TEST_DIR / "guard_ws"
        sandbox_proj = sandbox_ws / ROOT.name
        sandbox_proj.mkdir(parents=True)
        try:
            (sandbox_ws / "AGENTS.md").write_text("# rules\n", encoding="utf-8")
            (sandbox_ws / "启动视频工作台.command").write_text("#!/bin/zsh\n", encoding="utf-8")
            for doc in ALLOWED_DOCS:
                (sandbox_proj / doc).write_text("# doc\n", encoding="utf-8")
            (sandbox_proj / "server.py").write_text("# app\n", encoding="utf-8")
            self.check("干净沙盒通过门禁", check_workspace_hygiene(sandbox_ws, sandbox_proj), [])

            # 1. Extra markdown proliferation must be caught
            bad_doc = sandbox_proj / "修复总结.md"
            bad_doc.write_text("bad\n", encoding="utf-8")
            self.check("拦截新增冗余md文件", bool(check_workspace_hygiene(sandbox_ws, sandbox_proj)), True)
            bad_doc.unlink()

            # 2. Git staged commit without AI台账.md must be blocked
            git_run(sandbox_proj, "init", "-b", "main")
            git_run(sandbox_proj, "config", "user.email", "test@local")
            git_run(sandbox_proj, "config", "user.name", "FrameFlow Gate")
            git_run(sandbox_proj, "add", "server.py")
            errs_no_ledger = check_staged_commit(repo=sandbox_proj, workspace=sandbox_ws)
            self.check("未改台账拦截提交", any("AI台账.md" in e for e in errs_no_ledger), True)

            # 3. 4 sequential version releases must retain ONLY latest 3 commits & 3 tags
            for idx, ver in enumerate(["v0.1.0", "v0.1.1", "v0.1.2", "v0.2.0"]):
                (sandbox_proj / "server.py").write_text(f"VERSION = '{ver}'\n", encoding="utf-8")
                (sandbox_proj / "AI台账.md").write_text(f"# 台账 {idx}\n", encoding="utf-8")
                info = release_version(ver, f"里程碑 {ver}", repo=sandbox_proj, workspace=sandbox_ws, max_versions=3)
            commit_count = int(git_run(sandbox_proj, "rev-list", "--count", "HEAD").stdout.strip())
            tags_now = sorted(t.strip() for t in git_run(sandbox_proj, "tag", "-l", "v*").stdout.splitlines() if t.strip())
            self.check("main分支仅保留最近3个版本提交", commit_count, 3)
            self.check("标签仅保留最近3个版本", tags_now, ["v0.1.1", "v0.1.2", "v0.2.0"])
            self.check("第4版自动淘汰最早版本v0.1.0", info["dropped"], ["v0.1.0"])
        finally:
            shutil.rmtree(sandbox_ws, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser(description="FrameFlow 隔离回归与工作区硬门禁")
    parser.add_argument("--guard", action="store_true", help="执行工作区唯一文件白名单检查")
    parser.add_argument("--staged", action="store_true", help="连同 Git 暂存区检查台账联动与敏感路径")
    parser.add_argument("--install-hooks", action="store_true", help="安装本地 .git/hooks/pre-commit 与 pre-push")
    parser.add_argument("--release", nargs=2, metavar=("TAG", "SUMMARY"), help="打包版本并裁剪为最近3个版本")
    args, remaining = parser.parse_known_args()

    if args.install_hooks:
        installed = install_git_hooks(ROOT)
        print("已安装 Git 本地门禁钩子：" + ", ".join(installed))
        return
    if args.guard:
        errors = check_staged_commit(ROOT, WORKSPACE) if args.staged else check_workspace_hygiene(WORKSPACE, ROOT)
        if errors:
            for err in errors:
                print("[门禁拦截] " + err, file=sys.stderr)
            raise SystemExit(1)
        print("工作区门禁检查通过。")
        return
    if args.release:
        tag, summary = args.release
        res = release_version(tag, summary, repo=ROOT, workspace=WORKSPACE, max_versions=3)
        drop_args = " ".join(f":refs/tags/{t}" for t in res["dropped"])
        keep_args = " ".join(res["kept"])
        print(f"已完成版本打包 {tag} -> {res['head'][:8]}")
        print(f"当前保留的最近版本（最多3个）：{', '.join(res['kept'])}")
        if res["dropped"]:
            print(f"已自动移除的久远版本：{', '.join(res['dropped'])}")
        print(f"同步远端命令：git push --force-with-lease origin main {keep_args} {drop_args}".strip())
        return

    unittest.main(argv=[sys.argv[0], *remaining], verbosity=2)


if __name__ == "__main__":
    main()
