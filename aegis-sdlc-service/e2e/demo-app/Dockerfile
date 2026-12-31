FROM python:3.12-slim
WORKDIR /app
COPY app.py .
ARG GIT_SHA=unknown
ENV GIT_SHA=$GIT_SHA PORT=8000
EXPOSE 8000
USER 10001
CMD ["python", "app.py"]
