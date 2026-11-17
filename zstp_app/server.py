"""FastAPI 本地服务：报告任务提交、状态轮询、审核展示、产物下载、设置与新闻检索。

仅面向本机使用：默认绑定 127.0.0.1，不做多用户鉴权。
"""

from __future__ import annotations

import mimetypes
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import config, news, runner, timeline
from .resources import resource_path

STATIC_DIR = resource_path("zstp_app/static")


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    runner.recover_jobs()
    yield


app = FastAPI(title="zstp 报告工具", version="0.1.0", lifespan=_lifespan)


# -- 请求模型 ---------------------------------------------------------------

class CoreSource(BaseModel):
    name: str = Field(default="", max_length=80)
    url: str = Field(default="", max_length=2000)
    quote: str = Field(default="", max_length=2000)


class JobRequest(BaseModel):
    event: str = Field(..., min_length=1, max_length=4000)
    news: list[str] = Field(default_factory=list, max_length=30)
    core_sources: list[CoreSource] = Field(default_factory=list, max_length=8)
    options: dict = Field(default_factory=dict)


class RerunRequest(BaseModel):
    extra_news: list[str] = Field(default_factory=list, max_length=30)
    extra_core_sources: list[CoreSource] = Field(default_factory=list, max_length=8)
    overrides: dict = Field(default_factory=dict)


class SettingsRequest(BaseModel):
    api_key: str | None = Field(default=None, max_length=500)
    clear_api_key: bool = False
    base_url: str | None = Field(default=None, max_length=500)
    model: str | None = Field(default=None, max_length=120)
    org: str | None = Field(default=None, max_length=120)


class NewsQuery(BaseModel):
    query: str = Field(..., min_length=2, max_length=500)
    limit: int = Field(default=8, ge=1, le=12)


class UrlRequest(BaseModel):
    url: str = Field(..., min_length=8, max_length=2000)


# -- 任务接口 ---------------------------------------------------------------

def _job_summary(job: dict) -> dict:
    gate = job.get("gate") or {}
    return {
        "id": job["id"],
        "status": job["status"],
        "created_at": job.get("created_at"),
        "updated_at": job.get("updated_at"),
        "event": job.get("event"),
        "options": job.get("options"),
        "error": job.get("error"),
        "duration_s": job.get("duration_s"),
        "gate_passed": gate.get("passed"),
        "gate_blockers": gate.get("blockers") or [],
        "publication_status": job.get("publication_status") or "",
        "core_source_count": len(job.get("core_sources") or []),
        "news_count": len(job.get("news") or []),
        "artifacts": [a["rel"] for a in job.get("artifacts") or []
                      if a["rel"].startswith("report.")
                      or a["name"].endswith((".md", ".docx", ".pdf"))],
    }


@app.get("/api/health")
def health() -> dict:
    return {"ok": True, "version": app.version}


@app.post("/api/jobs", status_code=201)
def create_job(req: JobRequest) -> dict:
    try:
        job = runner.submit_job(
            req.event,
            req.news,
            [s.model_dump() for s in req.core_sources],
            req.options,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:  # noqa: BLE001 - 把异常原文回传，用户端提示即可定位病因
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500,
                            detail=f"{type(exc).__name__}: {exc}")
    return _job_summary(job)


@app.get("/api/jobs")
def list_jobs(limit: int = 100) -> list[dict]:
    return [_job_summary(j) for j in runner.list_jobs(limit=max(1, min(limit, 500)))]


@app.get("/api/jobs/{job_id}")
def job_detail(job_id: str) -> dict:
    try:
        job = runner.get_job(job_id)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="任务不存在")
    job = dict(job)
    job.pop("command", None)
    job["timeline"] = timeline.build_timeline(runner.read_log(job_id, max_chars=80000))
    return job


@app.get("/api/jobs/{job_id}/log", response_class=PlainTextResponse)
def job_log(job_id: str, chars: int = 20000) -> str:
    try:
        runner.get_job(job_id)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="任务不存在")
    return runner.read_log(job_id, max_chars=max(1000, min(chars, 200000)))


@app.get("/api/jobs/{job_id}/markdown", response_class=PlainTextResponse)
def job_markdown(job_id: str) -> str:
    for name in ("report.md", "report.BLOCKED.md", "report.REJECTED.md"):
        p = runner.job_dir(job_id) / name
        if p.is_file():
            return p.read_text(encoding="utf-8", errors="replace")
    raise HTTPException(status_code=404, detail="暂无报告文本")


_ARTIFACT_LABELS = {
    "report.md": "分析报告", "report.docx": "分析报告", "report.pdf": "分析报告",
    "report.gates.json": "门禁记录", "report.meta.json": "元数据",
    "report.internal.md": "审核附件", "report.BLOCKED.md": "阻断稿",
    "report.REJECTED.md": "拒绝稿", "report.review.json": "审核记录",
}


@app.get("/api/jobs/{job_id}/artifacts/{rel:path}")
def job_artifact(job_id: str, rel: str):
    try:
        path = runner.read_artifact(job_id, rel)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="产物不存在")
    media = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    # 下载文件名带事件摘要（每个事件的报告具备独立性），不再是粗暴的 report.pdf
    try:
        job = runner.get_job(job_id)
        slug = runner.slugify(job.get("event", ""), limit=30)
        label = _ARTIFACT_LABELS.get(rel, "附件")
        filename = f"{slug}_{label}{path.suffix}"
    except Exception:  # noqa: BLE001 - 取名失败回退原名
        filename = path.name
    return FileResponse(str(path), media_type=media, filename=filename)


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str) -> dict:
    try:
        job = runner.cancel_job(job_id)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="任务不存在")
    return _job_summary(job)


@app.post("/api/jobs/{job_id}/rerun", status_code=201)
def rerun_job(job_id: str, req: RerunRequest) -> dict:
    try:
        job = runner.rerun_job(
            job_id,
            extra_news=req.extra_news,
            extra_core_sources=[s.model_dump() for s in req.extra_core_sources],
            overrides=req.overrides,
        )
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="任务不存在")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _job_summary(job)


# -- 设置接口 ---------------------------------------------------------------

@app.get("/api/settings")
def get_settings() -> dict:
    return config.public_config()


@app.put("/api/settings")
def put_settings(req: SettingsRequest) -> dict:
    updates: dict = {}
    if req.clear_api_key:
        config.clear_api_key()
    elif req.api_key is not None and req.api_key.strip():
        updates["api_key"] = req.api_key.strip()
    for key in ("base_url", "model", "org"):
        value = getattr(req, key)
        if value is not None:
            updates[key] = value
    if updates:
        config.save_config(updates)
    return config.public_config()


@app.post("/api/settings/test")
def test_settings() -> dict:
    cfg = config.effective_config()
    if not cfg["api_key"]:
        raise HTTPException(status_code=400, detail="未配置 API Token")
    from report_llm_client import generate_text
    started = time.time()
    try:
        reply = generate_text("只回复四个字：连接正常", api_key=cfg["api_key"],
                              base_url=cfg["base_url"], model=cfg["model"],
                              temperature=0.0, max_tokens=20, retries=0)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"连接失败：{exc}")
    return {"ok": True, "ms": int((time.time() - started) * 1000), "reply": reply[:100]}


# -- 新闻检索与原文抓取 -----------------------------------------------------

@app.post("/api/news/search")
def news_search(req: NewsQuery) -> dict:
    try:
        items = news.search_news(req.query, limit=req.limit)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {"items": items}


@app.post("/api/fetch-quote")
def fetch_quote(req: UrlRequest) -> dict:
    try:
        return news.fetch_excerpt(req.url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc))


# -- 事件簇（聚类归并层）查询 ------------------------------------------------

def _cluster_store():
    try:
        from event_cluster import ClusterStore, default_db_path
        return ClusterStore(default_db_path())
    except Exception as exc:  # noqa: BLE001 - 簇库损坏/不可写时给出可读错误
        raise HTTPException(status_code=500, detail=f"事件簇库不可用：{exc}")


@app.get("/api/clusters")
def api_clusters(all: int = 0) -> dict:
    from event_cluster import cluster_heat, refresh_heat
    store = _cluster_store()
    refresh_heat(store)
    rows = []
    for c in store.load_clusters(status=None if all else "active"):
        heat, trend = cluster_heat(c)
        rows.append({"cluster_id": c.id, "title": (c.title or "")[:120],
                     "size": len(c.members), "heat": heat, "trend": trend,
                     "status": c.status, "updated_at": c.updated_at})
    rows.sort(key=lambda r: (-r["heat"], -r["size"]))
    return {"clusters": rows[:100]}


@app.get("/api/clusters/{cid}")
def api_cluster_detail(cid: int) -> dict:
    from event_cluster import cluster_object
    store = _cluster_store()
    cluster = store.get_cluster(cid)
    if cluster is None:
        raise HTTPException(status_code=404, detail=f"事件簇 {cid} 不存在")
    return cluster_object(cluster, store)


class ClusterStatusRequest(BaseModel):
    status: str


class ClusterFeedbackRequest(BaseModel):
    kind: str
    note: str = ""


@app.delete("/api/clusters/{cid}")
def api_cluster_delete(cid: int) -> dict:
    store = _cluster_store()
    if not store.delete_cluster(cid):
        raise HTTPException(status_code=404, detail=f"事件簇 {cid} 不存在")
    return {"ok": True}


@app.post("/api/clusters/{cid}/status")
def api_cluster_status(cid: int, req: ClusterStatusRequest) -> dict:
    store = _cluster_store()
    try:
        store.set_status(cid, req.status)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return {"ok": True, "status": req.status}


@app.post("/api/clusters/{cid}/feedback")
def api_cluster_feedback(cid: int, req: ClusterFeedbackRequest) -> dict:
    from datetime import datetime
    store = _cluster_store()
    try:
        store.add_feedback(cid, req.kind, req.note, datetime.now().isoformat(timespec="seconds"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return {"ok": True}


@app.get("/healthz")
def healthz() -> dict:
    """容器/进程健康检查（Docker HEALTHCHECK、负载探针用）。"""
    return {"ok": True, "ts": int(time.time())}


@app.get("/api/stats")
def api_stats() -> dict:
    """质量看板：任务成功率、门禁通过率、审核结论分布、阻断原因、近 7 天趋势、簇反馈。"""
    from collections import Counter
    from datetime import datetime, timedelta

    jobs = runner.list_jobs(limit=500)
    finished = [j for j in jobs if j.get("status") in
                ("ok", "gate_blocked", "rejected", "error")]
    by_status = Counter(j.get("status") for j in jobs)
    with_gate = [j for j in jobs if j.get("gate")]
    gate_passed = sum(1 for j in with_gate if j["gate"].get("passed"))
    verdicts = Counter((j.get("review") or {}).get("verdict")
                       for j in jobs if j.get("review"))
    durations = [j["duration_s"] for j in jobs
                 if j.get("status") == "ok" and j.get("duration_s")]

    blocker_rules = [
        ("核心事件未确认", ("核心事件", "无法确认", "事件真实性")),
        ("时效性", ("时效", "未来日期", "基准日")),
        ("信源结构", ("白名单", "官方占比", "权威来源占比")),
        ("引用未溯源", ("引用闭环", "未绑定", "假溯源", "数字-声明")),
        ("表文不一致", ("表文", "矩阵")),
        ("人工审核", ("审批人", "人工审核")),
    ]
    blocker_counts: Counter = Counter()
    for j in jobs:
        for b in (j.get("gate") or {}).get("blockers") or []:
            for name, keys in blocker_rules:
                if any(k in b for k in keys):
                    blocker_counts[name] += 1
                    break
            else:
                blocker_counts["其他"] += 1

    days = []
    today = datetime.now().date()
    for i in range(6, -1, -1):
        day = (today - timedelta(days=i)).isoformat()
        day_jobs = [j for j in jobs if (j.get("created_at") or "").startswith(day)]
        days.append({"date": day[5:], "total": len(day_jobs),
                     "ok": sum(1 for j in day_jobs if j.get("status") == "ok")})

    feedback: Counter = Counter()
    try:
        store = _cluster_store()
        feedback.update(f["kind"] for f in store.list_feedback())
    except Exception:  # noqa: BLE001 - 簇库缺失不影响看板
        pass

    n_fin = len(finished)
    return {
        "total": len(jobs),
        "by_status": dict(by_status),
        "success_rate": round(sum(1 for j in finished if j["status"] == "ok") / n_fin, 3) if n_fin else None,
        "gate_pass_rate": round(gate_passed / len(with_gate), 3) if with_gate else None,
        "review_verdicts": {k: v for k, v in verdicts.items() if k},
        "avg_duration_s": round(sum(durations) / len(durations), 1) if durations else None,
        "top_blockers": blocker_counts.most_common(6),
        "daily": days,
        "cluster_feedback": dict(feedback),
    }


# -- 静态页面 ---------------------------------------------------------------

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
def index():
    return FileResponse(str(STATIC_DIR / "index.html"))
