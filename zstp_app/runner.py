"""报告任务运行器。

每次生成在 runs/<job_id>/ 下留档：
    job.json      任务完整输入（提交时写一次，可直接重跑）
    run.log       子进程全部输出（含阶段日志，供 UI 展示自检—自修过程）
    report.md/.docx/.pdf  正式产物（门禁通过时）
    report.BLOCKED.md / report.REJECTED.md  被门禁拦截时的留档
    report.gates.json  十项门禁明细
    report.meta.json   画像/模板/审核结论等元数据

状态管理（v2，单一写者模式）：
    运行态存 runs/jobs.db（SQLite WAL）——提交=INSERT queued；worker 子进程在跑完时
    自己写终态（UPDATE ... WHERE status='running'，跨进程原子）；服务端执行线程仅在
    worker 异常退出时兜底写 error；读路径（refresh/list/get）纯 SELECT + 从产物文件
    派生 gate/review，绝不推断进程死活、绝不写状态。孤儿回收只在服务启动时做一次。
    旧 runs（只有 job.json 无 db 行）读时回退 job.json。
"""

from __future__ import annotations

import json
import os
import queue
import re
import shlex
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from .config import effective_config
from .resources import default_runs_dir, is_frozen, resource_root

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "report_event_impact.py"

QUEUED, RUNNING = "queued", "running"
OK, GATE_BLOCKED, REJECTED, ERROR, CANCELLED = "ok", "gate_blocked", "rejected", "error", "cancelled"
TERMINAL = {OK, GATE_BLOCKED, REJECTED, ERROR, CANCELLED}

CORE_SOURCE_FIELDS = ("name", "url", "quote")
OPTION_KEYS = ("template", "engine", "export", "search", "org", "report_no",
               "approved_by", "cover", "no_factcheck", "allow_unverified",
               "no_review", "force_export")


# -- 路径与基础工具 ---------------------------------------------------------

def runs_root() -> Path:
    return default_runs_dir()


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def slugify(text: str, limit: int = 24) -> str:
    s = re.sub(r"[^\w\u4e00-\u9fff]+", "_", (text or "").strip(), flags=re.UNICODE)
    s = re.sub(r"_+", "_", s).strip("_")
    return (s[:limit].strip("_")) or "run"


def job_dir(job_id: str) -> Path:
    return runs_root() / job_id


def job_path(job_id: str) -> Path:
    return job_dir(job_id) / "job.json"


def new_job_id(event: str) -> str:
    base = f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{slugify(event)}"
    root = runs_root()
    jid, n = base, 2
    while (root / jid).exists():
        jid = f"{base}-{n}"
        n += 1
    return jid


def _write_job(job: dict) -> None:
    p = job_path(job["id"])
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(job, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def _read_job_raw(job_id: str) -> dict:
    p = job_path(job_id)
    if not p.is_file():
        raise FileNotFoundError(f"任务不存在: {job_id}")
    return json.loads(p.read_text(encoding="utf-8"))


# -- 状态库（SQLite WAL，单一写者：worker 进程写终态，API 只写 queued/cancel） -----

_DB_LOCK = threading.RLock()   # 可重入：状态写函数内调 _db() 会再次拿锁
_DB: sqlite3.Connection | None = None


def _db() -> sqlite3.Connection:
    """jobs.db 连接（懒建 + WAL）。写并发极低，进程内单连接 + 锁足够。"""
    global _DB
    with _DB_LOCK:
        if _DB is None:
            runs_root().mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(runs_root() / "jobs.db"),
                                   check_same_thread=False, timeout=10)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=10000")
            conn.execute("""
            CREATE TABLE IF NOT EXISTS jobs(
              id TEXT PRIMARY KEY,
              status TEXT NOT NULL,
              pid INTEGER,
              exit_code INTEGER,
              duration_s REAL,
              error TEXT,
              cancel_requested INTEGER NOT NULL DEFAULT 0,
              updated_at TEXT
            )""")
            conn.commit()
            _DB = conn
        return _DB


def _state_upsert(job_id: str, status: str, **fields) -> None:
    cols = {"status": status, "updated_at": _now(), **fields}
    sets = ", ".join(f"{k}=?" for k in cols)
    with _DB_LOCK:
        _db().execute(f"INSERT INTO jobs(id,{','.join(cols.keys())}) "
                      f"VALUES({','.join('?' * (len(cols) + 1))}) "
                      f"ON CONFLICT(id) DO UPDATE SET {sets}",
                      (job_id, *cols.values(), *cols.values()))
        _db().commit()


def _state_transition(job_id: str, from_statuses: tuple[str, ...],
                      status: str, **fields) -> bool:
    """带前置条件的原子状态迁移（CAS）。返回是否生效。"""
    sets = ", ".join(f"{k}=?" for k in fields) if fields else ""
    sql = f"UPDATE jobs SET status=?, updated_at=?{', ' + sets if sets else ''} " \
          f"WHERE id=? AND status IN ({','.join('?' * len(from_statuses))})"
    args = [status, _now(), *fields.values(), job_id, *from_statuses]
    with _DB_LOCK:
        cur = _db().execute(sql, args)
        _db().commit()
        return cur.rowcount > 0


def _state_get(job_id: str) -> dict | None:
    with _DB_LOCK:
        row = _db().execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    return dict(row) if row else None


def _state_request_cancel(job_id: str) -> bool:
    with _DB_LOCK:
        cur = _db().execute(
            "UPDATE jobs SET cancel_requested=1, updated_at=? WHERE id=? "
            "AND status IN ('queued','running')", (_now(), job_id))
        _db().commit()
        return cur.rowcount > 0


def _seed_legacy_state(job_id: str) -> dict:
    """旧 runs（仅 job.json、无状态库行）在写操作前补一行迁移数据。

    只在写路径（取消/启动回收）调用；读路径不播种，保持纯只读。
    """
    st = _state_get(job_id)
    if st is None:
        job = _read_job_raw(job_id)
        _state_upsert(job_id, job.get("status") or QUEUED,
                      pid=job.get("pid"), exit_code=job.get("exit_code"),
                      duration_s=job.get("duration_s"), error=job.get("error"))
        st = _state_get(job_id) or {}
    return st


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    if os.name == "nt":
        # Windows 的 os.kill(pid, 0) 会直接 TerminateProcess，必须走原生查询
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _tail_text(path: Path, max_chars: int) -> str:
    if not path.is_file():
        return ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text[-max_chars:]


# -- 命令行与环境 -----------------------------------------------------------

def normalize_options(options: dict | None) -> dict:
    o = dict(options or {})
    out = {
        "template": o.get("template") or "evidence",
        "engine": o.get("engine") or "seq",
        "export": o.get("export") or "all",
        "search": bool(o.get("search")),
        "org": (o.get("org") or "").strip(),
        "report_no": (o.get("report_no") or "").strip(),
        "approved_by": (o.get("approved_by") or "").strip(),
        "cover": bool(o.get("cover")),
        "no_factcheck": bool(o.get("no_factcheck")),
        "allow_unverified": bool(o.get("allow_unverified")),
        "no_review": bool(o.get("no_review")),
        "force_export": bool(o.get("force_export")),
    }
    if out["template"] not in ("evidence", "modules", "auto"):
        out["template"] = "evidence"
    if out["engine"] not in ("seq", "graph"):
        out["engine"] = "seq"
    if out["export"] not in ("md", "docx", "pdf", "all"):
        out["export"] = "all"
    return out


def normalize_core_sources(items: list | None) -> list[dict]:
    out = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        row = {k: str(it.get(k) or "").strip() for k in CORE_SOURCE_FIELDS}
        if row["name"] and row["url"] and row["quote"]:
            out.append(row)
    return out


def build_command(job: dict) -> list[str]:
    """把任务选项映射为 report_event_impact.py 命令行。"""
    opts = job["options"]
    run_md = job_dir(job["id"]) / "report.md"
    template, engine = opts["template"], opts["engine"]
    if engine == "graph" and template in ("auto", "modules"):
        template = "modules"          # CLI --template auto + --graph 即 modules
    elif engine == "graph":
        template = "evidence"         # --graph 只支持模块模板，证据模板走顺序路径

    cmd = [sys.executable, "-u", str(SCRIPT),
           "--event", job["event"],
           "--output", str(run_md),
           "--export", opts["export"],
           "--template", "modules" if template == "modules" else "evidence"]
    for news in job.get("news") or []:
        news = (news or "").strip()
        if news:
            cmd += ["--news", news]
    for src in job.get("core_sources") or []:
        cmd += ["--core-source", f"{src['name']}|{src['url']}|{src['quote']}"]
    if engine == "graph" and template == "modules":
        cmd.append("--graph")
    if opts["search"]:
        cmd.append("--search")
    for flag, key in (("--org", "org"), ("--report-no", "report_no"),
                      ("--approved-by", "approved_by")):
        if opts[key]:
            cmd += [flag, opts[key]]
    for flag, key in (("--cover", "cover"), ("--no-factcheck", "no_factcheck"),
                      ("--allow-unverified-event", "allow_unverified"),
                      ("--no-review", "no_review"), ("--force-export", "force_export")):
        if opts[key]:
            cmd.append(flag)
    return cmd


def build_env() -> dict:
    """子进程环境：把配置文件里的 token / 模型注入 QWEN_* 与 REPORT_MODEL。"""
    cfg = effective_config()
    env = dict(os.environ)
    if cfg["api_key"]:
        env["QWEN_API_KEY"] = cfg["api_key"]
    if cfg["base_url"]:
        env["QWEN_BASE_URL"] = cfg["base_url"]
    if cfg["model"]:
        env["REPORT_MODEL"] = cfg["model"]
    env["PYTHONUNBUFFERED"] = "1"
    return env


# -- 队列与执行 -------------------------------------------------------------

_LOCK = threading.Lock()
_QUEUE: "queue.Queue[str]" = queue.Queue()
_WORKER: threading.Thread | None = None


def _ensure_worker() -> None:
    global _WORKER
    with _LOCK:
        if _WORKER is None or not _WORKER.is_alive():
            _WORKER = threading.Thread(target=_worker_loop, name="zstp-runner", daemon=True)
            _WORKER.start()


def _worker_loop() -> None:
    while True:
        jid = _QUEUE.get()
        try:
            _execute_job(jid)
        except Exception as exc:  # 后台线程绝不因单任务异常死掉
            _mark_error(jid, f"任务执行异常：{exc}")
        finally:
            _QUEUE.task_done()


def submit_job(event: str, news: list[str] | None, core_sources: list[dict] | None,
               options: dict | None) -> dict:
    event = (event or "").strip()
    if not event:
        raise ValueError("事件描述不能为空")
    options = normalize_options(options)
    job = {
        "id": new_job_id(event),
        "status": QUEUED,
        "created_at": _now(),
        "updated_at": _now(),
        "event": event,
        "news": [n.strip() for n in (news or []) if (n or "").strip()],
        "core_sources": normalize_core_sources(core_sources),
        "options": options,
        "pid": None,
        "exit_code": None,
        "duration_s": None,
        "error": None,
        "gate": None,
        "review": None,
        "publication_status": "",
    }
    job_dir(job["id"]).mkdir(parents=True, exist_ok=False)
    _write_job(job)          # 输入快照，提交时写一次
    _state_upsert(job["id"], QUEUED)   # 运行态入库（唯一写点之一）
    _ensure_worker()
    _QUEUE.put(job["id"])
    return refresh(job)


def _execute_job(job_id: str) -> None:
    """执行线程：认领（queued→running 原子 CAS）→ 起 worker 子进程 → 等待退出。

    终态优先由 worker 子进程自己写（worker_entry）；此处只在 worker 没写
    （异常退出/被杀）时兜底。所有写都带 WHERE status='running' 守卫，
    cancelled 等状态不会被覆盖。
    """
    # 原子认领：cancelled 的排队任务在这里被天然跳过
    if not _state_transition(job_id, (QUEUED,), RUNNING):
        return
    job = _read_job_raw(job_id)
    logical_cmd = shlex.join(build_command(job))  # 留档始终记逻辑命令
    log_path = job_dir(job_id) / "run.log"
    t0 = time.time()
    # 冻结态（PyInstaller）用同一二进制 --worker；源码态经 zstp_app.worker 入口
    # （两条路径最终都调 worker_entry：跑管线 + 自己写终态）
    cmd = ([sys.executable, "--worker", job_id] if is_frozen()
           else [sys.executable, "-u", "-m", "zstp_app.worker", job_id])
    with open(log_path, "wb") as log:
        log.write(("$ " + logical_cmd + "\n\n").encode("utf-8"))
        log.flush()
        proc = subprocess.Popen(cmd, cwd=str(resource_root()), env=build_env(),
                                stdout=log, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, start_new_session=True)
    _state_transition(job_id, (RUNNING,), RUNNING, pid=proc.pid)
    rc = proc.wait()
    # 兜底终态：worker 正常路径已自己写终态（status 已不是 running，CAS 失败静默）。
    # worker 被杀/异常崩溃时由此处收尾；取消标记优先于产物派生。
    st = _state_get(job_id) or {}
    if st.get("status") == RUNNING:
        _finalize_state(job_id, rc, round(time.time() - t0, 1),
                        forced_status=CANCELLED if st.get("cancel_requested") else None)


def _finalize_state(job_id: str, exit_code, duration_s=None,
                    forced_status: str | None = None) -> None:
    """从产物文件派生终态并写入状态库（仅在仍为 running 时生效）。"""
    exit_code = int(exit_code) if isinstance(exit_code, (int, float)) else None
    duration_s = round(float(duration_s), 1) if isinstance(duration_s, (int, float)) else None
    job = _read_job_raw(job_id)
    job.update(exit_code=exit_code, duration_s=duration_s)
    derived = finalize(job)
    status = forced_status or derived["status"]
    err = "" if status == derived["status"] else (
        "已手动取消" if status == CANCELLED else "")
    _state_transition(job_id, (RUNNING,), status,
                      exit_code=exit_code, duration_s=duration_s,
                      error=str(err or derived.get("error") or ""))


def run_worker_job(job_id: str) -> int:
    """worker 子进程核心：读 job.json 同参数跑管线（与命令行完全同构）。"""
    job = _read_job_raw(job_id)
    argv = build_command(job)[3:]  # 去掉 [python, -u, script]
    sys.argv = ["report_event_impact.py", *argv]
    import report_event_impact
    report_event_impact.main()
    return 0


def worker_entry(job_id: str) -> int:
    """worker 子进程入口：跑管线 → 自己写终态（服务重启也不丢状态）。

    终态写入带 status='running' 守卫；被取消（cancel_requested=1）时写 cancelled。
    """
    t0 = time.time()
    rc = 0
    try:
        rc = run_worker_job(job_id)
    finally:
        try:
            st = _state_get(job_id) or {}
            if st.get("status") == RUNNING:
                forced = CANCELLED if st.get("cancel_requested") else None
                _finalize_state(job_id, rc, round(time.time() - t0, 1),
                                forced_status=forced)
        except Exception:  # noqa: BLE001 - 状态写失败不影响产物
            pass
    return rc


def _mark_error(job_id: str, message: str) -> None:
    _state_transition(job_id, (QUEUED, RUNNING), ERROR, error=message)


# -- 状态推导 ---------------------------------------------------------------

def finalize(job: dict) -> dict:
    """根据退出码与产物判定终态：ok / gate_blocked / rejected / error。"""
    jdir = job_dir(job["id"])
    has = lambda name: (jdir / name).is_file()

    gates = None
    if has("report.gates.json"):
        try:
            gates = json.loads((jdir / "report.gates.json").read_text(encoding="utf-8"))
        except ValueError:
            gates = None
    meta = {}
    if has("report.meta.json"):
        try:
            meta = json.loads((jdir / "report.meta.json").read_text(encoding="utf-8"))
        except ValueError:
            meta = {}

    if job.get("status") not in TERMINAL:
        rc = job.get("exit_code")
        if rc not in (None, 0):
            status = ERROR
        elif has("report.BLOCKED.md"):
            status = GATE_BLOCKED
        elif has("report.REJECTED.md"):
            status = REJECTED
        elif has("report.md"):
            status = OK
        else:
            status = ERROR
        job["status"] = status

    if job["status"] == ERROR and not job.get("error"):
        job["error"] = _error_hint(job["id"], job.get("exit_code"))
    job["gate"] = gates
    job["review"] = meta.get("review") or job.get("review")
    job["publication_status"] = (gates or {}).get("publication_status") or ""
    job["updated_at"] = _now()
    return job


def _error_hint(job_id: str, exit_code) -> str:
    tail = _tail_text(job_dir(job_id) / "run.log", 4000)
    lines = [ln.strip() for ln in tail.splitlines() if ln.strip()]
    culprit = next((ln for ln in reversed(lines) if re.search(r"Error|error|错误|异常|Traceback", ln)), "")
    if culprit:
        return culprit[:300]
    if exit_code is not None:
        return f"生成进程异常退出（exit code {exit_code}），详见运行日志"
    return "生成进程未产出报告，详见运行日志"


_DERIVE_CACHE: dict[str, tuple[tuple, dict]] = {}


def _derived_fields(job_id: str) -> dict:
    """从产物文件派生 gate/review/publication_status（只读，带 mtime 缓存）。"""
    jdir = job_dir(job_id)
    keys = ("report.gates.json", "report.meta.json", "report.BLOCKED.md",
            "report.REJECTED.md", "report.md")
    try:
        mt = tuple((jdir / k).stat().st_mtime_ns if (jdir / k).is_file() else -1
                   for k in keys)
    except OSError:
        mt = ()
    hit = _DERIVE_CACHE.get(job_id)
    if hit and hit[0] == mt:
        return hit[1]
    job = {"id": job_id, "status": RUNNING, "exit_code": None, "duration_s": None,
           "error": None, "gate": None, "review": None, "publication_status": ""}
    derived = {k: finalize(job).get(k) for k in ("gate", "review", "publication_status")}
    _DERIVE_CACHE[job_id] = (mt, derived)
    return derived


def _merge_state(job: dict) -> dict:
    """job.json 输入快照 + 状态库运行态（无库行时回退 job.json，兼容旧 runs）。"""
    st = _state_get(job["id"])
    if st:
        job.update(status=st["status"], pid=st["pid"], exit_code=st["exit_code"],
                   duration_s=st["duration_s"], error=st["error"],
                   updated_at=st["updated_at"] or job.get("updated_at"))
    if job.get("status") in TERMINAL:
        job.update(_derived_fields(job["id"]))
    job["artifacts"] = list_artifacts(job["id"])
    return job


def refresh(job: dict) -> dict:
    """读取任务（只读）：合并状态库 + 输入快照；终态任务派生门禁/审核结论。

    v2 起读路径绝不写状态、绝不推断进程死活——那是 worker/执行线程/启动回收的职责。
    """
    return _merge_state(job)


def get_job(job_id: str) -> dict:
    return refresh(_read_job_raw(job_id))


def list_jobs(limit: int = 100) -> list[dict]:
    root = runs_root()
    if not root.is_dir():
        return []
    dirs = [d for d in root.iterdir() if d.is_dir() and (d / "job.json").is_file()]
    dirs.sort(key=lambda d: (d / "job.json").stat().st_mtime, reverse=True)
    jobs = []
    for d in dirs[:limit]:
        try:
            jobs.append(refresh(json.loads((d / "job.json").read_text(encoding="utf-8"))))
        except (OSError, ValueError):
            continue
    return jobs


def list_artifacts(job_id: str) -> list[dict]:
    jdir = job_dir(job_id)
    if not jdir.is_dir():
        return []
    files = []
    for p in jdir.rglob("*"):
        if not p.is_file() or p.name in ("job.json",) or p.name.endswith(".tmp"):
            continue
        rel = p.relative_to(jdir).as_posix()
        stat = p.stat()
        files.append({"name": p.name, "rel": rel, "size": stat.st_size,
                      "mtime": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds")})
    files.sort(key=lambda f: f["rel"])
    return files


def read_log(job_id: str, max_chars: int = 20000) -> str:
    return _tail_text(job_dir(job_id) / "run.log", max_chars)


def read_artifact(job_id: str, rel: str) -> Path:
    """按产物清单校验路径（防目录穿越），返回绝对路径。"""
    rel = (rel or "").lstrip("/")
    allowed = {f["rel"] for f in list_artifacts(job_id)}
    if rel not in allowed:
        raise FileNotFoundError(rel)
    return job_dir(job_id) / rel


def cancel_job(job_id: str) -> dict:
    """取消任务。排队中：直接 CAS 置 cancelled；运行中：置取消标记 + 杀进程，
    终态由 worker/执行线程按标记收尾（读线程不写终态）。"""
    st = _seed_legacy_state(job_id)
    status = st.get("status") or _read_job_raw(job_id).get("status")
    if status in TERMINAL:
        return refresh(_read_job_raw(job_id))
    if status == QUEUED:
        _state_transition(job_id, (QUEUED,), CANCELLED, error="已取消（排队中）")
        return refresh(_read_job_raw(job_id))
    _state_request_cancel(job_id)
    pid = st.get("pid")
    if pid and _pid_alive(pid):
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        for _ in range(20):
            if not _pid_alive(pid):
                break
            time.sleep(0.25)
        if _pid_alive(pid):
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
    # 终态由 worker_entry/执行线程兜底写（cancel_requested → cancelled）
    final = _state_get(job_id) or {}
    if final.get("status") == RUNNING:
        _finalize_state(job_id, None, None, forced_status=CANCELLED)
    return refresh(_read_job_raw(job_id))


def rerun_job(job_id: str, extra_news: list[str] | None = None,
              extra_core_sources: list[dict] | None = None,
              overrides: dict | None = None) -> dict:
    """以原任务输入（可补舆情/信源/选项）新建一次运行。"""
    old = _read_job_raw(job_id)
    news = list(old.get("news") or []) + [n for n in (extra_news or []) if (n or "").strip()]
    sources = list(old.get("core_sources") or []) + normalize_core_sources(extra_core_sources)
    options = dict(old.get("options") or {})
    options.update(overrides or {})
    return submit_job(old["event"], news, sources, options)


def recover_jobs() -> None:
    """服务启动时调用（唯一的全量回收点）：
    - queued → error（重启丢队列）；running + worker 仍活 → 保留（worker 自己写终态）；
    - running + worker 已死 → 从产物派生终态（无产物则标中断）。"""
    try:
        jobs = [json.loads((d / "job.json").read_text(encoding="utf-8"))
                for d in runs_root().glob("*") if (d / "job.json").is_file()]
    except (OSError, ValueError):
        return
    for job in jobs:
        jid = job.get("id")
        if not jid:
            continue
        st = _seed_legacy_state(jid)
        status = st.get("status") or job.get("status")
        if status == QUEUED:
            _state_transition(jid, (QUEUED,), ERROR,
                              error="服务重启导致排队任务中断，请重新提交")
        elif status == RUNNING:
            pid = st.get("pid") or job.get("pid")
            if pid and _pid_alive(pid):
                continue  # worker 还在跑，终态由 worker_entry 写
            forced = CANCELLED if st.get("cancel_requested") else None
            _finalize_state(jid, job.get("exit_code"), job.get("duration_s"),
                            forced_status=forced)
