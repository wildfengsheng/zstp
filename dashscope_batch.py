#!/usr/bin/env python3
"""
DashScope OpenAI 兼容批量推理客户端（标准价 5 折）。

工作流：
  写入 JSONL 请求文件 → POST /files 上传 → POST /batches 创建任务
  → GET /batches/{id} 轮询 → GET /files/{output_file_id}/content 下载结果。

请求文件每行格式（url 与 endpoint 均用 /v1/chat/completions）：
  {"custom_id":"...","method":"POST","url":"/v1/chat/completions","body":{...}}

结果文件每行格式：
  {"id":"...","custom_id":"...","response":{"status_code":200,"body":{"choices":[{"message":{"content":"..."}}]}},"error":null}

断点续跑：workdir 下按 ds_name 保存 requests.jsonl / results.jsonl / state.json，
若已存在完成的 batch 结果则直接复用，不重复计费。
"""

import os
import json
import hashlib
import time
from pathlib import Path

import requests

DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_MODEL = "qwen-plus"
MAX_REQUESTS_PER_FILE = 50000


def _unwrap(data: dict) -> dict:
    """兼容两种响应嵌套：顶层即字段 {…} 或 {"data": {…}}。"""
    if isinstance(data.get("data"), dict):
        return data["data"]
    return data


def make_request(custom_id: str, prompt: str, model: str = DEFAULT_MODEL,
                 max_tokens: int = 400, temperature: float = 0.0) -> dict:
    """构造一条批量推理请求（单 user 消息）。"""
    return {
        "custom_id": custom_id,
        "method": "POST",
        "url": "/v1/chat/completions",
        "body": {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens,
            "temperature": temperature,
        },
    }


class DashScopeBatchClient:
    def __init__(self, api_key: str | None = None, base_url: str | None = None):
        self.api_key = api_key or os.environ.get("QWEN_API_KEY")
        if not self.api_key:
            raise RuntimeError("请设置环境变量 QWEN_API_KEY")
        self.base_url = (base_url or os.environ.get("QWEN_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")

    def _headers(self, json_body: bool = True):
        headers = {"Authorization": f"Bearer {self.api_key}"}
        if json_body:
            headers["Content-Type"] = "application/json"
        return headers

    # -- 文件接口 -----------------------------------------------------------
    def upload_file(self, jsonl_path: str) -> str:
        """上传 JSONL 请求文件，返回 file_id。"""
        with open(jsonl_path, "rb") as f:
            resp = requests.post(
                f"{self.base_url}/files",
                headers=self._headers(json_body=False),
                data={"purpose": "batch"},
                files={"file": (Path(jsonl_path).name, f, "application/jsonl")},
                timeout=300,
            )
        resp.raise_for_status()
        return _unwrap(resp.json())["id"]

    def download_file(self, file_id: str, retries: int = 5) -> str:
        """下载结果文件。429/5xx 瞬时错误自动重试退避。"""
        for attempt in range(retries + 1):
            resp = requests.get(
                f"{self.base_url}/files/{file_id}/content",
                headers=self._headers(json_body=False),
                timeout=600,
            )
            if resp.status_code == 200:
                return resp.text
            if resp.status_code in (429,) or resp.status_code >= 500:
                if attempt >= retries:
                    break
                time.sleep(20 * (attempt + 1))
                continue
            resp.raise_for_status()
        resp.raise_for_status()

    # -- 批次接口 -----------------------------------------------------------
    def create_batch(self, input_file_id: str, endpoint: str = "/v1/chat/completions",
                     completion_window: str = "24h", ds_name: str | None = None) -> str:
        body = {
            "input_file_id": input_file_id,
            "endpoint": endpoint,
            "completion_window": completion_window,
        }
        if ds_name:
            body["metadata"] = {"ds_name": ds_name}
        resp = requests.post(f"{self.base_url}/batches", headers=self._headers(), json=body, timeout=120)
        resp.raise_for_status()
        return _unwrap(resp.json())["id"]

    def get_batch(self, batch_id: str) -> dict:
        resp = requests.get(f"{self.base_url}/batches/{batch_id}", headers=self._headers(), timeout=120)
        resp.raise_for_status()
        return _unwrap(resp.json())

    # -- 一站式运行 ---------------------------------------------------------
    def run_requests(self, requests_list: list[dict], *, ds_name: str = "batch",
                     endpoint: str = "/v1/chat/completions", completion_window: str = "24h",
                     poll_interval: int = 30, max_wait_minutes: int = 600,
                     workdir: str = "batch_work") -> dict:
        """提交一批请求并轮询到完成。

        返回 {"results": {custom_id: content}, "errors": {custom_id: ...}}。
        同一 ds_name 的已完成结果会被复用（断点续跑，不重复计费）。
        """
        workdir = Path(workdir)
        workdir.mkdir(parents=True, exist_ok=True)
        req_path = workdir / f"{ds_name}_requests.jsonl"
        res_path = workdir / f"{ds_name}_results.jsonl"
        state_path = workdir / f"{ds_name}_state.json"

        # 请求指纹：模型 + 请求体内容。复用旧结果前必须比对，
        # 防止改了模型/提示词/输入后静默拿旧结果（model 取自各请求体）。
        req_models = sorted({r.get("body", {}).get("model", "") for r in requests_list
                             if isinstance(r.get("body"), dict)}) or [""]
        fingerprint = hashlib.sha1(
            ("\n".join(req_models) + "\n" +
             json.dumps(requests_list, ensure_ascii=False, sort_keys=True)).encode("utf-8")
        ).hexdigest()

        # 已完成且指纹一致则直接复用
        if state_path.exists() and res_path.exists():
            state = json.loads(state_path.read_text(encoding="utf-8"))
            if state.get("status") == "completed":
                if state.get("fingerprint") and state["fingerprint"] != fingerprint:
                    raise RuntimeError(
                        f"workdir '{ds_name}' 已有完成结果，但请求指纹不一致（模型/提示词/输入已变化）。"
                        f"请更换 ds_name 或删除 {workdir} 后重跑，避免误用旧结果。")
                return self._load_results(res_path)

        # 写入请求文件（已存在且非空则复用）
        if not req_path.exists() or req_path.stat().st_size == 0:
            if len(requests_list) > MAX_REQUESTS_PER_FILE:
                raise ValueError(f"单个文件最多 {MAX_REQUESTS_PER_FILE} 条请求，当前 {len(requests_list)} 条，请分片")
            with open(req_path, "w", encoding="utf-8") as f:
                for r in requests_list:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")

        # 复用已提交的 batch_id，否则新建
        state = {}
        if state_path.exists():
            state = json.loads(state_path.read_text(encoding="utf-8"))
        batch_id = state.get("batch_id")
        if not batch_id:
            file_id = self.upload_file(str(req_path))
            batch_id = self.create_batch(file_id, endpoint=endpoint,
                                         completion_window=completion_window, ds_name=ds_name)
            state = {"batch_id": batch_id, "status": "created", "fingerprint": fingerprint}
            state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

        # 轮询
        deadline = time.time() + max_wait_minutes * 60
        last_status = state.get("status", "")
        while time.time() < deadline:
            info = self.get_batch(batch_id)
            status = info.get("status", "")
            state = {"batch_id": batch_id, "status": status}
            for key in ("output_file_id", "error_file_id", "request_counts"):
                if info.get(key):
                    state[key] = info[key]
            state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

            if status != last_status:
                print(f"[{ds_name}] status: {status} ({info.get('request_counts', {})})")
                last_status = status

            if status == "completed":
                out_id = info.get("output_file_id") or state.get("output_file_id")
                if out_id:
                    text = self.download_file(out_id)
                    res_path.write_text(text, encoding="utf-8")
                    state["status"] = "completed"
                    state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
                    return self._load_results(res_path)
                raise RuntimeError(f"Batch {ds_name} completed but no output_file_id: {info}")
            if status in ("failed", "expired", "cancelled"):
                raise RuntimeError(f"Batch {ds_name} failed: {json.dumps(info, ensure_ascii=False)}")

            time.sleep(poll_interval)

        raise TimeoutError(f"Batch {ds_name} not finished within {max_wait_minutes} min")

    @staticmethod
    def _load_results(res_path: Path) -> dict:
        results, errors = {}, {}
        with open(res_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                cid = rec.get("custom_id")
                response = rec.get("response") or {}
                if response.get("status_code") == 200:
                    choices = (response.get("body") or {}).get("choices") or []
                    if choices:
                        results[cid] = (choices[0].get("message") or {}).get("content") or ""
                else:
                    errors[cid] = response.get("body") or response
        return {"results": results, "errors": errors}


if __name__ == "__main__":
    # 冒烟测试：一次 5 折批量推理
    client = DashScopeBatchClient()
    reqs = [make_request(f"t{i}", f"1+1=几？只回答数字。", max_tokens=20) for i in range(3)]
    out = client.run_requests(reqs, ds_name="smoke", workdir="/tmp/ds_batch_smoke")
    for cid, content in sorted(out["results"].items()):
        print(cid, "=>", content)
