FROM node:22-bookworm-slim AS frontend
WORKDIR /build
COPY frontend-assets/package*.json ./
RUN npm ci --ignore-scripts
COPY frontend-assets/build.mjs ./
RUN npm run build -- /vendor

FROM nginx:stable-alpine AS nginx
COPY nginx/nginx.conf /etc/nginx/nginx.conf
COPY nginx/routes.conf nginx/rate-limit.conf nginx/listen.conf /etc/nginx/
COPY --from=frontend /vendor /srv/examide/vendor
COPY frontend_client/app.js frontend_client/style.css /srv/examide/
COPY frontend_admin/admin.css /srv/examide/static_admin/
COPY frontend_admin/js /srv/examide/static_admin/js

FROM python:3.12-slim-bookworm AS backend

WORKDIR /app

COPY backend/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
COPY --from=frontend /vendor ./frontend_client/vendor
RUN groupadd --gid 10001 examide && useradd --uid 10001 --gid 10001 --no-create-home examide \
    && chown examide:examide /app/grader

ENV PYTHONPATH=/app PYTHONDONTWRITEBYTECODE=1

USER examide
CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--worker-class", "gthread", "--workers", "1", "--threads", "64", "run:app"]
