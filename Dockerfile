# zstp 报告工作台 · 一体化镜像
# 构建：docker build -t zstp-app .
# 运行：docker run -d --name zstp -p 8765:8765 -v zstp-data:/data zstp-app
# 然后浏览器打开 http://127.0.0.1:8765/ ，在「设置」页填入 DashScope Token。
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    ZSTP_HOME=/data/.zstp \
    ZSTP_RUNS_DIR=/data/runs \
    ZSTP_CLUSTER_DB=/data/.zstp/event_clusters.sqlite \
    ZSTP_PORT=8765

WORKDIR /app

COPY requirements.txt requirements-ui.txt ./
RUN pip install -q --upgrade pip \
 && pip install -q -r requirements.txt -r requirements-ui.txt

# 仅拷贝运行所需：报告管线 + 聚类 + 本地 UI + PDF 字体资产
COPY report_event_impact.py report_langchain_framework.py report_gates.py \
     report_renderer.py report_export.py report_charts.py report_graph.py \
     report_deep.py report_websearch.py report_llm_client.py \
     event_cluster.py ./
COPY zstp_app ./zstp_app
COPY assets ./assets

RUN mkdir -p /data/.zstp /data/runs
VOLUME ["/data"]
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8765/healthz',timeout=4).status==200 else 1)"

# 容器内需要监听 0.0.0.0 才能映射到宿主机；宿主机侧仍只绑定 127.0.0.1 亦可
CMD ["python", "-m", "zstp_app", "--host", "0.0.0.0", "--port", "8765"]
