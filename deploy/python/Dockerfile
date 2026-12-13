FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv/agent/ai-service
COPY agent/ai-service/requirements*.txt ./
RUN pip install --no-cache-dir -r requirements-platform.txt && useradd --create-home --uid 10001 aiops
COPY src/main/resources/db/migration /srv/src/main/resources/db/migration
COPY agent/ai-service/alembic.ini ./
COPY agent/ai-service/alembic ./alembic
COPY agent/ai-service/app ./app
RUN mkdir -p /srv/knowledge && chown aiops:aiops /srv/knowledge
USER aiops
EXPOSE 8000
CMD ["uvicorn","app.main:app","--host","0.0.0.0","--port","8000"]
