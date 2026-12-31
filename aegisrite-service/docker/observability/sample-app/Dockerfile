FROM python:3.12-slim
WORKDIR /app
COPY app.py .
RUN useradd --system --uid 10001 sample && mkdir /logs && chown sample /logs
USER sample
HEALTHCHECK --interval=10s --timeout=5s --start-period=5s --retries=5 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('METRICS_PORT', '9100') + '/metrics', timeout=3)"
CMD ["python", "-u", "app.py"]
