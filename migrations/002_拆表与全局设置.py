"""Schema 1 -> 2: split jobs/assets/settings and add project summary columns.

Run through `server.init_db()`; the module never deletes user data. A SQLite
backup and a media hash manifest are written before the single transaction.
"""
import hashlib
import json
import sqlite3
import time
from pathlib import Path

SCHEMA_VERSION = "2"


def _summary(doc, shot_count, job_count):
    final = doc.get("final_asset") or {}
    binding = final.get("binding") or {}
    valid = bool(
        final
        and binding.get("final_asset_id") == final.get("id")
        and binding.get("final_sha256") == final.get("sha256")
        and binding.get("cut_revision") == doc.get("cut_revision", 0)
        and binding.get("shots") == [
            {
                "index": i,
                "shot_id": shot.get("id"),
                "duration": round(float(shot.get("duration", 0)), 3),
                "asset_id": shot.get("selected"),
                "asset_sha256": next(
                    (a.get("sha256") for a in shot.get("candidates", []) if a.get("id") == shot.get("selected")),
                    None,
                ),
            }
            for i, shot in enumerate(doc.get("shots", []))
        ]
    )
    return {
        "id": doc["id"],
        "name": doc.get("name", ""),
        "demo": bool(doc.get("demo")),
        "updated_at": doc.get("updated_at", ""),
        "brief": doc.get("brief", {}),
        "shot_count": shot_count,
        "job_count": job_count,
        "has_final": bool(final),
        "binding_valid": valid,
        "approvals": doc.get("approvals", {}),
    }


def _backup(db, data_dir, backup_root):
    stamp = time.strftime("%Y-%m-%d")
    target = Path(backup_root) / f"{stamp}-v0.1.1"
    if target.exists():
        target = Path(backup_root) / f"{stamp}-v0.1.1-{time.strftime('%H%M%S')}"
    target.mkdir(parents=True, exist_ok=False)
    copy = sqlite3.connect(target / "frameflow.sqlite3")
    try:
        db.backup(copy)
    finally:
        copy.close()
    manifest = []
    media = Path(data_dir) / "media"
    if media.is_dir():
        for file in sorted(media.iterdir()):
            if file.is_file():
                digest = hashlib.sha256()
                with file.open("rb") as handle:
                    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                        digest.update(chunk)
                manifest.append({"file": file.name, "bytes": file.stat().st_size, "sha256": digest.hexdigest()})
    (target / "media-manifest.json").write_text(
        json.dumps({"created_at": time.strftime("%Y-%m-%d %H:%M:%S"), "files": manifest},
                   ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return target


def migrate(conn, data_dir, backup_root):
    """Migrate schema 1 to 2. Caller owns commit/rollback."""
    version = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    if not version or version[0] != "1":
        raise RuntimeError("迁移只接受 schema_version=1")
    backup = _backup(conn, data_dir, backup_root)
    rows = conn.execute("SELECT id, document FROM projects").fetchall()

    conn.execute("CREATE TABLE IF NOT EXISTS jobs ("
                 "id TEXT PRIMARY KEY, project_id TEXT NOT NULL, batch_id TEXT, shot_id TEXT, "
                 "kind TEXT, status TEXT, provider_task_id TEXT, request_id TEXT UNIQUE, "
                 "attempts INTEGER NOT NULL DEFAULT 0, estimated_cost_cents INTEGER NOT NULL DEFAULT 0, "
                 "actual_cost_cents INTEGER, cost_status TEXT, updated_at TEXT, document TEXT NOT NULL)")
    conn.execute("CREATE INDEX IF NOT EXISTS jobs_project_status ON jobs(project_id, status)")
    conn.execute("CREATE TABLE IF NOT EXISTS assets ("
                 "id TEXT PRIMARY KEY, project_id TEXT NOT NULL, shot_id TEXT, slot TEXT, "
                 "sha256 TEXT, bytes INTEGER, duration_sec REAL, width INTEGER, height INTEGER, "
                 "created_at TEXT, document TEXT NOT NULL)")
    conn.execute("CREATE INDEX IF NOT EXISTS assets_project_shot ON assets(project_id, shot_id)")
    conn.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")

    conn.execute("ALTER TABLE projects RENAME TO projects_v1")
    conn.execute("CREATE TABLE projects ("
                 "id TEXT PRIMARY KEY, name TEXT NOT NULL, updated_at TEXT NOT NULL, "
                 "summary_json TEXT NOT NULL, document TEXT NOT NULL)")
    for pid, raw in rows:
        doc = json.loads(raw)
        jobs = doc.pop("jobs", [])
        for shot in doc.get("shots", []):
            candidates = shot.pop("candidates", [])
            for asset in candidates:
                conn.execute(
                    "INSERT OR REPLACE INTO assets VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (asset["id"], pid, shot.get("id"), asset.get("slot", "candidate"),
                     asset.get("sha256"), asset.get("bytes"), asset.get("duration_sec"),
                     asset.get("width"), asset.get("height"), asset.get("created_at"),
                     json.dumps(asset, ensure_ascii=False)))
        for job in jobs:
            conn.execute(
                "INSERT OR REPLACE INTO jobs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (job["id"], pid, job.get("batch_id"), job.get("shot_id"), job.get("kind"),
                 job.get("status"), job.get("provider_task_id"), job.get("request_id") or job["id"],
                 int(job.get("attempts", 0)), int(job.get("estimated_cost_cents", 0)),
                 job.get("actual_cost_cents"), job.get("cost_status", "estimated"),
                 job.get("updated_at") or job.get("created_at"), json.dumps(job, ensure_ascii=False)))
        core = json.dumps(doc, ensure_ascii=False)
        summary = json.dumps(_summary(doc, len(doc.get("shots", [])), len(jobs)), ensure_ascii=False)
        conn.execute("INSERT INTO projects VALUES (?,?,?,?,?)",
                     (pid, doc.get("name", ""), doc.get("updated_at", ""), summary, core))
    conn.execute("DROP TABLE projects_v1")
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('schema_version','2')")
    return {"backup": str(backup), "projects": len(rows)}
