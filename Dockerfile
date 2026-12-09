FROM python:3.11-slim

WORKDIR /app

RUN pip install --no-cache-dir flask werkzeug requests gunicorn pillow

COPY app.py .
COPY templates ./templates

RUN mkdir -p /app/data/covers /app/data/thumbs

EXPOSE 5000

CMD ["gunicorn", "--workers", "2", "--bind", "0.0.0.0:5000", "--timeout", "60", "app:app"]
