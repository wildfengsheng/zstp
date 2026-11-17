"""zstp_app 离线测试：配置、CLI 映射、状态推导、API 全链路（假执行器，不联网不烧 token）。"""

from __future__ import annotations

import json
import os
import time

import pytest
from fastapi.testclient import TestClient

from zstp_app import config, news, runner, timeline


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("ZSTP_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ZSTP_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("ZSTP_CLUSTER_DB", str(tmp_path / "clusters.sqlite"))
    monkeypatch.delenv("QWEN_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    # 状态库连接与派生缓存随测试目录重置（否则跨测试串库）
    runner._DB = None
    runner._DERIVE_CACHE.clear()
    yield
    runner._DB = None
    runner._DERIVE_CACHE.clear()


def _job(event="测试事件：某地发布新政", options=None, news_items=None, sources=None):
    return {
        "id": runner.new_job_id(event),
        "event": event,
        "news": news_items or [],
        "core_sources": sources or [],
        "options": runner.normalize_options(options or {}),
    }


def _write_fake_run(job_id: str, *, blocked=False) -> None:
    """模拟 report_event_impact.py 的产物：门禁通过（或阻断）。"""
    jdir = runner.job_dir(job_id)
    jdir.mkdir(parents=True, exist_ok=True)
    log = [
        "2026-10-29 12:00:00 [INFO] 核心事件核验：status=confirmed 权威源=2",
        "2026-10-29 12:00:01 [INFO] Event profile: nature=policy valence=positive",
        "2026-10-29 12:01:00 [INFO] Fact-check batch 1-6",
        "2026-10-29 12:02:00 [WARNING] 第 1 轮核查回炉：重写模块 ['risk']",
        "2026-10-29 12:03:00 [INFO] done: report.docx (event)",
    ]
    (jdir / "run.log").write_text("\n".join(log) + "\n", encoding="utf-8")
    gates = {
        "passed": not blocked,
        "blockers": ["核心事件未核实"] if blocked else [],
        "warnings": [],
        "checks": [
            {"name": "核心事件真实性", "passed": not blocked, "detail": "",
             "blockers": ["仅 0 个权威来源"] if blocked else [], "warnings": []},
            {"name": "引用闭环", "passed": True, "detail": "", "blockers": [], "warnings": []},
        ],
        "publication_status": "内部稿·待人工审核" if not blocked else "禁止对外",
    }
    (jdir / "report.gates.json").write_text(json.dumps(gates, ensure_ascii=False), encoding="utf-8")
    if not blocked:
        # 阻断稿不产审核结论（核心闸门拦下的任务没走到审核阶段）
        (jdir / "report.meta.json").write_text(json.dumps({
            "review": {"verdict": "pass", "summary": "通过", "issues": []},
        }, ensure_ascii=False), encoding="utf-8")
    md = "# 执行摘要\n\n正文段落。\n"
    if blocked:
        (jdir / "report.BLOCKED.md").write_text(md, encoding="utf-8")
    else:
        (jdir / "report.md").write_text(md, encoding="utf-8")
        (jdir / "report.docx").write_bytes(b"PK\x03\x04fake-docx")
        (jdir / "report.pdf").write_bytes(b"%PDF-1.4 fake-pdf")


def _fake_execute_factory(blocked=False):
    """v2 契约：假执行器扮演 worker——认领（CAS）→ 写产物 → 自己写终态。"""
    def fake(job_id: str) -> None:
        if not runner._state_transition(job_id, (runner.QUEUED,), runner.RUNNING):
            return
        _write_fake_run(job_id, blocked=blocked)
        runner._finalize_state(job_id, 0, 12.0)
    return fake


def _wait(client: TestClient, job_id: str, timeout: float = 6.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        data = client.get(f"/api/jobs/{job_id}").json()
        if data["status"] in runner.TERMINAL:
            return data
        time.sleep(0.05)
    raise AssertionError(f"任务未在 {timeout}s 内结束: {data}")


# -- 配置 -------------------------------------------------------------------

def test_config_file_private_and_masked():
    config.save_config({"api_key": "sk-1234567890abcd", "org": "测试研究院"})
    assert oct(config.config_path().stat().st_mode & 0o777) == "0o600"
    public = config.public_config()
    assert public["api_key_set"] is True
    assert "1234567890" not in public["api_key_masked"]
    assert public["api_key_masked"].startswith("sk-1")
    assert public["org"] == "测试研究院"

    config.clear_api_key()
    assert config.public_config()["api_key_set"] is False


def test_config_env_fallback(monkeypatch):
    monkeypatch.setenv("QWEN_API_KEY", "sk-env-key-0001")
    monkeypatch.setenv("REPORT_MODEL", "qwen-max")
    cfg = config.effective_config()
    assert cfg["api_key"] == "sk-env-key-0001"
    assert cfg["model"] == "qwen-max"
    assert "dashscope" in cfg["base_url"]


def test_config_corrupt_file_ignored():
    config.config_path().parent.mkdir(parents=True, exist_ok=True)
    config.config_path().write_text("{not json", encoding="utf-8")
    assert config.load_config()["api_key"] == ""


# -- 命令行映射 -------------------------------------------------------------

def test_build_command_maps_options_and_sources():
    job = _job(news_items=["舆情一", "  ", "舆情二"],
               sources=[{"name": "国家能源局", "url": "https://www.nea.gov.cn/a.htm", "quote": "原文摘录"}],
               options={"template": "modules", "engine": "graph", "export": "docx",
                        "search": True, "org": "产业研究院", "report_no": "R-001",
                        "approved_by": "张三", "cover": True, "no_factcheck": True,
                        "allow_unverified": True, "no_review": True, "force_export": True})
    cmd = runner.build_command(job)

    def pair(flag):
        i = cmd.index(flag)
        return cmd[i + 1]

    assert pair("--event") == job["event"]
    assert pair("--template") == "modules"
    assert "--graph" in cmd
    assert pair("--export") == "docx"
    assert pair("--org") == "产业研究院"
    assert pair("--report-no") == "R-001"
    assert pair("--approved-by") == "张三"
    assert cmd.count("--news") == 2
    assert pair("--core-source") == "国家能源局|https://www.nea.gov.cn/a.htm|原文摘录"
    for flag in ("--search", "--cover", "--no-factcheck",
                 "--allow-unverified-event", "--no-review", "--force-export"):
        assert flag in cmd
    assert cmd[1] == "-u"


def test_build_command_ignores_graph_for_evidence_template():
    job = _job(options={"template": "evidence", "engine": "graph"})
    cmd = runner.build_command(job)
    assert "--graph" not in cmd
    assert cmd[cmd.index("--template") + 1] == "evidence"


def test_build_command_drops_incomplete_core_sources():
    job = _job(sources=[{"name": "只有名字", "url": "", "quote": ""}])
    job["core_sources"] = runner.normalize_core_sources(job["core_sources"])
    assert "--core-source" not in runner.build_command(job)


# -- 状态推导 ---------------------------------------------------------------

def test_finalize_ok_from_artifacts():
    job = _job()
    runner.job_dir(job["id"]).mkdir(parents=True, exist_ok=True)
    _write_fake_run(job["id"])
    job.update(status=runner.RUNNING, exit_code=0)
    out = runner.finalize(job)
    assert out["status"] == runner.OK
    assert out["gate"]["passed"] is True
    assert out["publication_status"] == "内部稿·待人工审核"
    assert out["review"]["verdict"] == "pass"


def test_finalize_gate_blocked():
    job = _job()
    runner.job_dir(job["id"]).mkdir(parents=True, exist_ok=True)
    _write_fake_run(job["id"], blocked=True)
    job.update(status=runner.RUNNING, exit_code=0)
    out = runner.finalize(job)
    assert out["status"] == runner.GATE_BLOCKED
    assert out["gate"]["blockers"] == ["核心事件未核实"]


def test_finalize_error_without_artifacts():
    job = _job()
    runner.job_dir(job["id"]).mkdir(parents=True, exist_ok=True)
    (runner.job_dir(job["id"]) / "run.log").write_text("Traceback: boom\n", encoding="utf-8")
    job.update(status=runner.RUNNING, exit_code=1)
    out = runner.finalize(job)
    assert out["status"] == runner.ERROR
    assert out["error"]


def test_refresh_dead_running_job_finalizes():
    """v2 契约：读路径只读不判死；死进程回收是启动 recover_jobs 的职责。"""
    job = _job()
    runner.job_dir(job["id"]).mkdir(parents=True, exist_ok=True)
    _write_fake_run(job["id"])
    job.update(status=runner.RUNNING, pid=99999999, exit_code=0)
    runner._write_job(job)
    # 读路径绝不改状态（ RUNNING + 死 pid 也保持 running——worker 才是写者）
    out = runner.get_job(job["id"])
    assert out["status"] == runner.RUNNING
    # 启动回收：worker 已死 → 从产物派生终态
    runner.recover_jobs()
    out = runner.get_job(job["id"])
    assert out["status"] == runner.OK


def test_cancel_queued_job():
    job = _job()
    runner.job_dir(job["id"]).mkdir(parents=True, exist_ok=True)
    job.update(status=runner.QUEUED)
    runner._write_job(job)
    out = runner.cancel_job(job["id"])
    assert out["status"] == runner.CANCELLED


def test_artifact_path_traversal_blocked():
    job = _job()
    _write_fake_run(job["id"])
    assert runner.read_artifact(job["id"], "report.md").is_file()
    with pytest.raises(FileNotFoundError):
        runner.read_artifact(job["id"], "../job.json")
    with pytest.raises(FileNotFoundError):
        runner.read_artifact(job["id"], "../../etc/passwd")


# -- 时间线 -----------------------------------------------------------------

def test_timeline_phases():
    log = "\n".join([
        "$ python report_event_impact.py --event x",
        "2026-10-29 12:00:00,456 [INFO] 核心事件核验：status=confirmed 权威源=2",
        "2026-10-29 12:00:01,000 [INFO] HTTP Request: POST https://x/chat/completions",
        "2026-10-29 12:01:00 [INFO] Fact-check batch 1-6",
        "2026-10-29 12:02:00 [WARNING] 第 1 轮核查回炉：重写模块 ['risk']",
        "2026-10-29 12:03:00 [INFO] Review verdict=pass issues=0: 通过",
    ])
    events = timeline.build_timeline(log)
    phases = [e["phase"] for e in events]
    assert phases[0] == "启动"
    assert "核心事件核验" in phases
    assert "事实核查" in phases
    assert "自修回炉" in phases
    assert "门禁审核" in phases
    assert events[3]["level"] == "WARNING"


# -- API --------------------------------------------------------------------

def test_api_submit_poll_download(monkeypatch):
    monkeypatch.setattr(runner, "_execute_job", _fake_execute_factory())
    with TestClient(_app()) as client:
        resp = client.post("/api/jobs", json={
            "event": "某地发布新能源补贴新政",
            "news": ["舆情一"],
            "core_sources": [{"name": "政府网", "url": "https://www.gov.cn/a", "quote": "原文"}],
            "options": {"template": "evidence", "engine": "seq", "export": "all"},
        })
        assert resp.status_code == 201
        job_id = resp.json()["id"]

        detail = _wait(client, job_id)
        assert detail["status"] == runner.OK
        assert detail["gate"]["passed"] is True
        assert detail["timeline"]
        assert any(e["phase"] == "自修回炉" for e in detail["timeline"])
        assert "command" not in detail

        log = client.get(f"/api/jobs/{job_id}/log").text
        assert "Fact-check" in log
        md = client.get(f"/api/jobs/{job_id}/markdown").text
        assert "执行摘要" in md

        pdf = client.get(f"/api/jobs/{job_id}/artifacts/report.pdf")
        assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
        docx = client.get(f"/api/jobs/{job_id}/artifacts/report.docx")
        assert docx.status_code == 200
        missing = client.get(f"/api/jobs/{job_id}/artifacts/nope.txt")
        assert missing.status_code == 404

        listing = client.get("/api/jobs").json()
        assert listing and listing[0]["id"] == job_id
        assert listing[0]["gate_passed"] is True


def test_api_gate_blocked_shows_blockers(monkeypatch):
    monkeypatch.setattr(runner, "_execute_job", _fake_execute_factory(blocked=True))
    with TestClient(_app()) as client:
        resp = client.post("/api/jobs", json={"event": "无法核实的事件", "options": {}})
        job_id = resp.json()["id"]
        detail = _wait(client, job_id)
        assert detail["status"] == runner.GATE_BLOCKED
        assert detail["gate"]["blockers"] == ["核心事件未核实"]
        assert client.get(f"/api/jobs/{job_id}/markdown").text  # 阻断稿可预览
        assert client.get(f"/api/jobs/{job_id}/artifacts/report.pdf").status_code == 404


def test_api_rerun_inherits_inputs(monkeypatch):
    monkeypatch.setattr(runner, "_execute_job", _fake_execute_factory())
    with TestClient(_app()) as client:
        first = client.post("/api/jobs", json={
            "event": "原事件", "news": ["原舆情"],
            "options": {"template": "evidence", "export": "md"},
        }).json()
        _wait(client, first["id"])
        resp = client.post(f"/api/jobs/{first['id']}/rerun", json={
            "extra_news": ["补充舆情"],
            "extra_core_sources": [{"name": "部委", "url": "https://www.nea.gov.cn/b", "quote": "补充原文"}],
        })
        assert resp.status_code == 201
        new_id = resp.json()["id"]
        assert new_id != first["id"]
        new_job = runner._read_job_raw(new_id)
        assert new_job["event"] == "原事件"
        assert "原舆情" in new_job["news"] and "补充舆情" in new_job["news"]
        assert new_job["core_sources"][0]["name"] == "部委"
        _wait(client, new_id)


def test_api_settings_roundtrip(monkeypatch):
    import report_llm_client
    monkeypatch.setattr(report_llm_client, "generate_text", lambda *a, **k: "连接正常")
    with TestClient(_app()) as client:
        assert client.get("/api/settings").json()["api_key_set"] is False
        cfg = client.put("/api/settings", json={
            "api_key": "sk-test-12345678", "model": "qwen-plus", "org": "测试院",
        }).json()
        assert cfg["api_key_set"] is True and "test-1234" not in cfg["api_key_masked"]
        assert client.post("/api/settings/test").json()["ok"] is True
        client.put("/api/settings", json={"clear_api_key": True})
        assert client.get("/api/settings").json()["api_key_set"] is False


def test_api_news_search_and_fetch_quote_guard(monkeypatch):
    monkeypatch.setattr(news, "search_news", lambda q, limit=8: [
        {"title": "标题", "source": "新华社", "date": "2026-10-28",
         "url": "https://www.news.cn/a", "summary": "摘要"},
    ])
    with TestClient(_app()) as client:
        items = client.post("/api/news/search", json={"query": "新能源"}).json()["items"]
        assert items[0]["source"] == "新华社"
        # SSRF 拦截：本机/内网地址直接 400，不会发起请求
        assert client.post("/api/fetch-quote", json={"url": "http://127.0.0.1:9999/x"}).status_code == 400
        assert client.post("/api/fetch-quote", json={"url": "http://localhost/x"}).status_code == 400
        assert client.post("/api/fetch-quote", json={"url": "ftp://example.com/x"}).status_code == 400


def test_news_cleaning_drops_bad_items(monkeypatch):
    import report_llm_client
    import report_websearch

    monkeypatch.setattr(report_websearch, "search_sources",
                        lambda *a, **k: {"ok": False, "results": [], "error": "离线测试"})
    monkeypatch.setattr(report_llm_client, "generate_json", lambda *a, **k: {"items": [
        {"title": "正常", "url": "https://www.gov.cn/a", "source": "政府网", "summary": "s"},
        {"title": "无链接", "url": "", "source": "x"},
        {"title": "非法协议", "url": "javascript:alert(1)", "source": "x"},
        {"title": "正常", "url": "https://www.gov.cn/a/", "source": "重复"},
    ]})
    config.save_config({"api_key": "sk-test-12345678"})
    items = news.search_news("q")
    assert len(items) == 1 and items[0]["title"] == "正常"


def test_news_prefers_native_sources(monkeypatch):
    import report_llm_client
    import report_websearch

    calls = {"llm": 0}

    def fake_llm(*a, **k):
        calls["llm"] += 1
        return {"items": []}

    monkeypatch.setattr(report_llm_client, "generate_json", fake_llm)
    monkeypatch.setattr(report_websearch, "search_sources", lambda *a, **k: {
        "ok": True, "error": "", "results": [
            {"title": "国家能源局发布新政", "url": "https://www.nea.gov.cn/a.htm",
             "site": "国家能源局", "tier": "official", "snippet": ""},
        ],
    })
    config.save_config({"api_key": "sk-test-12345678"})
    items = news.search_news("新能源")
    assert items[0]["source"] == "国家能源局"
    assert items[0]["url"] == "https://www.nea.gov.cn/a.htm"
    assert items[0]["summary"] == ""
    assert calls["llm"] == 0


# -- 事件簇端点 ---------------------------------------------------------------

def test_cluster_endpoints(tmp_path):
    import event_cluster as ec

    db = tmp_path / "clusters.sqlite"
    store = ec.ClusterStore(str(db))
    ec.ingest([
        {"title": "国家能源局发布《新型储能规模化建设行动方案》，提出2030年装机3亿千瓦",
         "url": "https://www.nea.gov.cn/p.htm", "site": "国家能源局", "date": "2026年9月10日"},
        {"title": "国家能源局印发《新型储能规模化建设行动方案》，明确2030年新型储能装机3亿千瓦目标",
         "url": "https://www.news.cn/2.htm", "site": "新华社", "date": "2026年9月10日"},
    ], store, embedder=ec.Embedder(force_hash=True))
    store.close()

    with TestClient(_app()) as client:
        res = client.get("/api/clusters")
        assert res.status_code == 200
        rows = res.json()["clusters"]
        assert len(rows) == 1 and rows[0]["size"] == 2
        cid = rows[0]["cluster_id"]
        detail = client.get(f"/api/clusters/{cid}").json()
        assert detail["cluster_id"] == cid
        assert len(detail["members"]) == 2
        assert len(detail["official_members"]) == 1
        assert detail["official_members"][0]["site"] == "国家能源局"
        assert "decisions" in detail and detail["decisions"]
        assert client.get("/api/clusters/9999").status_code == 404


def test_cluster_management_endpoints(tmp_path):
    import event_cluster as ec

    db = tmp_path / "clusters.sqlite"
    store = ec.ClusterStore(str(db))
    ec.ingest([{"title": "国家能源局发布《新型储能规模化建设行动方案》，提出2030年装机3亿千瓦",
                "url": "https://www.nea.gov.cn/p.htm", "site": "国家能源局",
                "date": "2026年9月10日"}], store, embedder=ec.Embedder(force_hash=True))
    cid = store.load_clusters()[0].id
    store.close()

    with TestClient(_app()) as client:
        # 状态切换：合法 / 非法 / 不存在
        r = client.post(f"/api/clusters/{cid}/status", json={"status": "review"})
        assert r.status_code == 200 and r.json()["status"] == "review"
        # review 状态不出现在默认列表（导入用），?all=1 可见
        assert client.get("/api/clusters").json()["clusters"] == []
        all_rows = client.get("/api/clusters?all=1").json()["clusters"]
        assert len(all_rows) == 1 and all_rows[0]["status"] == "review"
        assert client.post(f"/api/clusters/{cid}/status",
                           json={"status": "bogus"}).status_code == 400
        assert client.post("/api/clusters/9999/status",
                           json={"status": "active"}).status_code == 404

        # 反馈：合法 / 非法类型 / 不存在的簇
        r = client.post(f"/api/clusters/{cid}/feedback",
                        json={"kind": "should_split", "note": "两个事件被误并"})
        assert r.status_code == 200
        assert client.post(f"/api/clusters/{cid}/feedback",
                           json={"kind": "bogus"}).status_code == 400
        assert client.post("/api/clusters/9999/feedback",
                           json={"kind": "useful"}).status_code == 404

        # 删除：成员/边清除，再次 404
        assert client.delete(f"/api/clusters/{cid}").json()["ok"] is True
        assert client.get(f"/api/clusters/{cid}").status_code == 404
        assert client.delete(f"/api/clusters/{cid}").status_code == 404

    store = ec.ClusterStore(str(db))
    fb = store.list_feedback()
    assert len(fb) == 1 and fb[0]["kind"] == "should_split" and "误并" in fb[0]["note"]
    store.close()



# -- 测试辅助 ---------------------------------------------------------------

def _app():
    from zstp_app.server import app
    return app


# -- 健康检查与质量看板 ----------------------------------------------------------

def test_healthz():
    with TestClient(_app()) as client:
        r = client.get("/healthz")
        assert r.status_code == 200 and r.json()["ok"] is True


def test_stats_endpoint(tmp_path):
    # 造三个任务：ok（门禁过）/ gate_blocked（核心事件阻断）/ ok
    for i, (blocked, gate) in enumerate([
            (False, {"passed": True, "blockers": [], "checks": []}),
            (True, {"passed": False,
                    "blockers": ["核心事件未获权威信源确认，已停止生成"], "checks": []}),
            (False, {"passed": True, "blockers": [], "checks": []})]):
        job = _job(event=f"看板测试事件{i}")
        _write_fake_run(job["id"], blocked=blocked)
        # v2 契约：review/gate 从产物派生——用产物文件控制审核结论分布
        if not blocked:
            (runner.job_dir(job["id"]) / "report.meta.json").write_text(json.dumps({
                "review": {"verdict": "revise", "summary": "s", "issues": []},
            }, ensure_ascii=False), encoding="utf-8")
        job.update({
            "status": "gate_blocked" if blocked else "ok",
            "created_at": "2026-11-09T12:00:00",
            "updated_at": "2026-11-09T12:10:00",
            "duration_s": 300.0,
            "gate": gate,
        })
        runner._write_job(job)

    with TestClient(_app()) as client:
        s = client.get("/api/stats").json()
        assert s["total"] == 3
        assert s["by_status"]["ok"] == 2 and s["by_status"]["gate_blocked"] == 1
        assert s["success_rate"] == pytest.approx(2 / 3, abs=0.01)
        assert s["gate_pass_rate"] == pytest.approx(2 / 3, abs=0.01)
        assert s["review_verdicts"] == {"revise": 2}
        assert s["avg_duration_s"] == 300.0
        assert dict(s["top_blockers"])["核心事件未确认"] == 1
        today = s["daily"][-1]
        assert today["date"] and len(s["daily"]) == 7


# -- runner v2 状态机（单一写者契约） -------------------------------------------

def test_state_machine_single_writer_contract():
    jid = runner.new_job_id("状态机契约")
    runner.job_dir(jid).mkdir(parents=True)
    job = _job(event="状态机契约")
    job["id"] = jid
    runner._write_job(job)
    runner._state_upsert(jid, runner.QUEUED)
    assert runner._state_get(jid)["status"] == runner.QUEUED

    # 认领是 CAS：首次成功，二次（重复消费/竞争线程）必须失败
    assert runner._state_transition(jid, (runner.QUEUED,), runner.RUNNING, pid=111)
    assert not runner._state_transition(jid, (runner.QUEUED,), runner.RUNNING)

    # worker 写终态；终态后任何 running→x 迁移都被守卫拒绝（不可覆盖）
    _write_fake_run(jid)
    runner._finalize_state(jid, 0, 5.0)
    st = runner._state_get(jid)
    assert st["status"] == runner.OK and st["duration_s"] == 5.0
    assert not runner._state_transition(jid, (runner.RUNNING,), runner.ERROR, error="x")
    assert not runner._state_request_cancel(jid)  # 终态任务不可再取消

    # 读路径纯只读：get_job 不改变状态库
    before = runner._state_get(jid)
    runner.get_job(jid)
    assert runner._state_get(jid) == before


def test_cancel_running_marks_cancelled_when_worker_dies():
    jid = runner.new_job_id("取消运行中")
    job = _job(event="取消运行中")
    job["id"] = jid
    runner.job_dir(jid).mkdir(parents=True)
    runner._write_job(job)
    runner._state_upsert(jid, runner.RUNNING, pid=99999999)  # 已死进程
    out = runner.cancel_job(jid)
    assert out["status"] == runner.CANCELLED
    assert runner._state_get(jid)["status"] == runner.CANCELLED


def test_worker_entry_writes_terminal_state():
    """worker 进程入口自己写终态（服务重启不丢状态的核心机制）。"""
    jid = runner.new_job_id("worker终态")
    job = _job(event="worker终态")
    job["id"] = jid
    runner.job_dir(jid).mkdir(parents=True)
    runner._write_job(job)
    runner._state_upsert(jid, runner.RUNNING, pid=os.getpid())

    orig = runner.run_worker_job
    def _mock_run(jid_):
        _write_fake_run(jid_)
        return 0
    runner.run_worker_job = _mock_run
    try:
        runner.worker_entry(jid)
    finally:
        runner.run_worker_job = orig
    st = runner._state_get(jid)
    assert st["status"] == runner.OK  # worker 自己写了终态


# -- 下载文件名带事件摘要（2026-11-17 用户要求） --------------------------------

def test_artifact_download_filename_has_event_slug():
    job = _job(event="2026年11月北京市知识产权局发布知识产权保险产品征集通知")
    runner.job_dir(job["id"]).mkdir(parents=True)
    runner._write_job(job)
    runner._state_upsert(job["id"], "ok")
    (runner.job_dir(job["id"]) / "report.pdf").write_bytes(b"%PDF-1.4 fake")
    with TestClient(_app()) as client:
        r = client.get(f"/api/jobs/{job['id']}/artifacts/report.pdf")
        assert r.status_code == 200
        from urllib.parse import unquote
        cd = unquote(r.headers.get("content-disposition", ""))
        assert "知识产权" in cd and "分析报告" in cd and cd.rstrip('"').rstrip("'").endswith(".pdf")
