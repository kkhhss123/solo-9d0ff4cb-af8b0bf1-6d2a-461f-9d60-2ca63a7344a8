FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app ./app

EXPOSE 8000

# 容器内默认路径与 compose 挂载卷对应，可被环境变量覆盖
ENV GATEWAY_DB_PATH=/data/db/gateway.db \
    GATEWAY_ARCHIVE_ROOT=/data/archive \
    GATEWAY_NAMES=gateway-a,gateway-b \
    GATEWAY_GRACE_SECONDS=60

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
