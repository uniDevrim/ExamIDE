FROM node:22-bookworm-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb AS frontend
WORKDIR /build
COPY frontend-assets/package*.json ./
RUN npm ci --ignore-scripts
COPY frontend-assets/build.mjs ./
RUN npm run build -- /vendor

FROM nginx:stable-alpine@sha256:8eb04fe3b385090e9aa02961f77398ad09b6bf33ab07f6669a5bb7acce22c0d3 AS nginx
COPY nginx/nginx.conf /etc/nginx/nginx.conf
COPY nginx/routes.conf nginx/rate-limit.conf nginx/listen.conf /etc/nginx/
COPY --from=frontend /vendor /srv/examide/vendor
COPY frontend_client/app.js frontend_client/login.js frontend_client/style.css /srv/examide/
COPY frontend_admin/admin.css /srv/examide/static_admin/
COPY frontend_admin/js /srv/examide/static_admin/js

FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS backend

WORKDIR /app

COPY backend/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
COPY --chmod=755 bin/examide /usr/local/bin/examide
COPY --from=frontend /vendor ./frontend_client/vendor
RUN groupadd --gid 10001 examide && useradd --uid 10001 --gid 10001 --no-create-home examide \
    && chown examide:examide /app/grader

ENV PYTHONPATH=/app PYTHONDONTWRITEBYTECODE=1

USER examide
CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--worker-class", "gthread", "--workers", "1", "--threads", "64", "run:app"]
