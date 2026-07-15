FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY server/ ./server/

ENV AGENTHUB_DB_PATH=/data/agenthub.db
VOLUME ["/data"]
EXPOSE 8771

CMD ["uvicorn", "server.app:app", "--host", "0.0.0.0", "--port", "8771"]
