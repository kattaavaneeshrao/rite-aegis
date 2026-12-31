FROM python:3.12-slim
COPY runner.py /runner.py
ENV DEPLOY_DIR=/deploy PORT=8000
EXPOSE 8000
CMD ["python", "-u", "/runner.py"]
