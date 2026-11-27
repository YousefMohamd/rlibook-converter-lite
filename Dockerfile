FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY server_lite.py .

# Cloady sets PORT; default to 8000 for local runs.
EXPOSE 8000
CMD ["sh", "-c", "python server_lite.py"]
