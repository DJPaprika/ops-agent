FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    OPS_AGENT_HOST=0.0.0.0 \
    OPS_AGENT_PORT=8090

# 创建非 root 运行用户，降低容器内风险
RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin opsagent

WORKDIR /app

COPY --chown=opsagent:opsagent . /app

RUN mkdir -p /app/logs/ingested && chown -R opsagent:opsagent /app/logs

USER opsagent

EXPOSE 8090

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/api/health', timeout=3).read()" || exit 1

CMD ["python", "app.py"]
