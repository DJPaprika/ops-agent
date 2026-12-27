FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    OPS_AGENT_HOST=0.0.0.0 \
    OPS_AGENT_PORT=8090

# 映射到容器外时必须单独注入 OPS_AGENT_ADMIN_TOKEN。
RUN groupadd --gid 10001 opsagent && useradd --no-create-home --uid 10001 --gid 10001 --shell /usr/sbin/nologin opsagent

WORKDIR /app

COPY agent/*.py agent/
COPY agent/tools/*.py agent/tools/
COPY web/*.py web/
COPY web/static/index.html web/static/style.css web/static/app.js web/static/
COPY sample_data/endpoint_alerts.jsonl sample_data/av_daily.csv sample_data/
COPY app.py config.toml ./

RUN install -d -o opsagent -g opsagent -m 0700 /app/logs /app/logs/ingested

USER opsagent

EXPOSE 8090

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD python -c "import os, urllib.request as u; u.build_opener(u.ProxyHandler({})).open('http://127.0.0.1:%d/api/live' % int(os.environ['OPS_AGENT_PORT']), timeout=3).read()" || exit 1

CMD ["python", "app.py"]
