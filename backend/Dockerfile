FROM node:22-bookworm-slim AS frontend
WORKDIR /build
COPY frontend-assets/package*.json ./
RUN npm ci --ignore-scripts
COPY frontend-assets/build.mjs ./
RUN npm run build -- /vendor

FROM python:3.12-slim-bookworm

WORKDIR /app

COPY backend/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
COPY --from=frontend /vendor ./frontend_client/vendor
RUN groupadd --gid 10001 examide && useradd --uid 10001 --gid 10001 --no-create-home examide \
    && chown examide:examide /app/grader

ENV PYTHONPATH=/app

USER examide
CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--worker-class", "gthread", "--workers", "1", "--threads", "32", "run:app"]
