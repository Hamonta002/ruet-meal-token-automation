FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Dhaka \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

COPY requirements-server.txt .
RUN pip install --no-cache-dir -r requirements-server.txt \
    && playwright install --with-deps chromium

# Run as non-root user for safety.
RUN useradd --create-home --shell /bin/bash botuser \
    && mkdir -p /app/config /app/data /app/logs/screenshots /ms-playwright \
    && chown -R botuser:botuser /app /ms-playwright

COPY --chown=botuser:botuser __init__.py server_main.py ./
COPY --chown=botuser:botuser config ./config
COPY --chown=botuser:botuser database ./database
COPY --chown=botuser:botuser automation ./automation
COPY --chown=botuser:botuser notifications ./notifications
COPY --chown=botuser:botuser scheduler ./scheduler

USER botuser

CMD ["python", "server_main.py"]
