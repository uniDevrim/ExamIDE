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
ENV PYTHONPATH=/app

CMD ["python", "run.py"]
