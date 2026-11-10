"""本地应用配置：~/.zstp/config.json（权限 600，原子写）。

优先级：配置文件 > 环境变量（QWEN_API_KEY / QWEN_BASE_URL / REPORT_MODEL）> 内置默认。
配置文件只存用户显式填写过的值；API 输出一律用 public_config() 掩码，绝不回传明文 token。
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_MODEL = "qwen-plus"
DEFAULT_ORG = "产业研究院"

# 只保留这四个可配置项，其余均走环境变量 / 默认值
FIELDS = ("api_key", "base_url", "model", "org")


def app_home() -> Path:
    """应用数据目录（测试可用 ZSTP_HOME 覆盖）。"""
    return Path(os.environ.get("ZSTP_HOME") or (Path.home() / ".zstp"))


def config_path() -> Path:
    return app_home() / "config.json"


def load_config() -> dict:
    """读取配置文件（缺失/损坏时按空配置处理，不抛错）。"""
    data = {k: "" for k in FIELDS}
    p = config_path()
    if p.is_file():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        if isinstance(raw, dict):
            for k in FIELDS:
                v = raw.get(k)
                if isinstance(v, str):
                    data[k] = v.strip()
    return data


def effective_config() -> dict:
    """合并环境变量后的最终连接配置（含明文 api_key，仅供进程内部使用）。"""
    data = load_config()
    if not data["api_key"]:
        data["api_key"] = (os.environ.get("QWEN_API_KEY")
                           or os.environ.get("OPENAI_API_KEY") or "").strip()
    if not data["base_url"]:
        data["base_url"] = (os.environ.get("QWEN_BASE_URL")
                            or os.environ.get("OPENAI_BASE_URL")
                            or DEFAULT_BASE_URL).strip()
    if not data["model"]:
        data["model"] = (os.environ.get("REPORT_MODEL") or DEFAULT_MODEL).strip()
    if not data["org"]:
        data["org"] = DEFAULT_ORG
    return data


def mask_secret(secret: str) -> str:
    """掩码显示 token：只露首尾各 4 位。"""
    secret = (secret or "").strip()
    if not secret:
        return ""
    if len(secret) <= 8:
        return "****"
    return f"{secret[:4]}****{secret[-4:]}"


def public_config() -> dict:
    """供 API 返回的安全视图（不含明文 token）。"""
    data = effective_config()
    return {
        "api_key_set": bool(data["api_key"]),
        "api_key_masked": mask_secret(data["api_key"]),
        "base_url": data["base_url"],
        "model": data["model"],
        "org": data["org"],
        "first_run": not config_path().exists(),  # 首次启动向导用
    }


def save_config(updates: dict) -> dict:
    """合并写入配置文件；返回写入后的原始配置（含明文，调用方勿外传）。"""
    data = load_config()
    for k in FIELDS:
        v = updates.get(k)
        if isinstance(v, str):
            data[k] = v.strip()
    _write_private(config_path(), json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return data


def clear_api_key() -> None:
    data = load_config()
    data["api_key"] = ""
    _write_private(config_path(), json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _write_private(path: Path, text: str) -> None:
    """原子写 + 600 权限；目录不存在时创建为 700。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".config-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
