FROM python:3.12-slim
RUN pip install --no-cache-dir cryptography jsonschema
COPY server.py /server.py
EXPOSE 9000
CMD ["python", "-u", "/server.py"]
