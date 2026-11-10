"""把 run.log 转成「自检—自修」时间线（草稿 → 自核验 → 自修改 → 门禁 → 导出）。"""

from __future__ import annotations

import re

_LOG_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(?:,\d{3})?\s+\[(INFO|WARNING|ERROR)\]\s+(.*)$")

# (阶段, 匹配规则) —— 按序判定，先命中者为准
_PHASE_RULES: list[tuple[str, re.Pattern]] = [
    ("核心事件核验", re.compile(r"核心事件核验|外部核心信源|核心闸门|核验未通过")),
    ("事件画像", re.compile(r"Event profile|事件画像|assemble|拼装|模板确定")),
    ("事实核查", re.compile(r"Fact-check|事实核查|核查冲突|核查结果缺失|前提声明|核查阻断")),
    ("自修回炉", re.compile(r"回炉|重写模块|重写证据模块|重试|补足重试|扩额重试|压缩重试")),
    ("门禁审核", re.compile(r"发布门禁|rule-gate|rule_gate|Review verdict|审核")),
    ("导出", re.compile(r"done:|导出|已导出|BLOCKED|REJECTED")),
    ("内容清洗", re.compile(
        r"已删除|已修复|自动补全|自动补引|已补写|剔|去重|补引|兜底|提升为高可信|确定性")),
    ("生成中", re.compile(r"章节|模块|骨架|并行|生成")),
]


def classify(message: str) -> str:
    for phase, pattern in _PHASE_RULES:
        if pattern.search(message):
            return phase
    return "其他"


def build_timeline(log_text: str, limit: int = 300) -> list[dict]:
    events: list[dict] = []
    for line in (log_text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("$ "):
            events.append({"phase": "启动", "level": "INFO", "time": "",
                           "message": "启动生成进程"})
            continue
        m = _LOG_RE.match(line)
        if m:
            ts, level, message = m.group(1), m.group(2), m.group(3).strip()
            if message.startswith("HTTP Request:"):  # httpx 请求日志不进入时间线
                continue
            events.append({"phase": classify(message), "level": level,
                           "time": ts[-8:], "message": message[:240]})
        elif line.startswith("Traceback") or re.match(r"^[A-Za-z_.]+Error:", line):
            events.append({"phase": "异常", "level": "ERROR", "time": "",
                           "message": line[:240]})
    return events[-limit:]
