FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir pytest
COPY server.py /server.py
EXPOSE 9000 443
CMD ["python", "-u", "/server.py"]
