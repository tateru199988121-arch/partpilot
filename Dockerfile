FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY partpilot ./partpilot
COPY scripts ./scripts
COPY data/sample ./data/sample
RUN groupadd --system --gid 10001 partpilot \
    && useradd --system --uid 10001 --gid 10001 --no-create-home partpilot \
    && mkdir -p /app/data/state /app/data/clean \
    && chown -R 10001:10001 /app/data
ENV PARTPILOT_HOST=0.0.0.0 PARTPILOT_RAW_DIR=data/sample LLM_MODE=demo
EXPOSE 18765
USER 10001:10001
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:18765/health', timeout=3).close()"]
# 啟動時：建帳號 → 清理 → 啟動網頁；real 模式仍經相同初始化。
CMD ["bash", "scripts/demo.sh", "--configured-mode"]
