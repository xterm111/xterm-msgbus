FROM docker.io/library/python:3.14-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app MSGBUS_CONFIG=/etc/xterm-msgbus/config.toml
WORKDIR /app
COPY app/ /app/
USER 65532:65532
EXPOSE 8080
CMD ["python", "-m", "xterm_msgbus"]
