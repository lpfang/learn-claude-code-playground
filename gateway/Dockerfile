FROM python:3.12-slim
ARG PIP_INDEX_URL=""
ARG PIP_TRUSTED_HOST=""
WORKDIR /app
COPY requirements.txt .
RUN PIP_INDEX_URL="$PIP_INDEX_URL" PIP_TRUSTED_HOST="$PIP_TRUSTED_HOST" pip install --no-cache-dir -r requirements.txt
COPY app.py .
ENV DATA_DIR=/data
EXPOSE 8080
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8080"]
