FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DATA_DIR=/data PORT=8000
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
VOLUME ["/data"]
EXPOSE 8000
# One worker so exactly one scheduler runs; threads serve concurrent requests.
CMD gunicorn -w 1 --threads 8 --timeout 120 -b 0.0.0.0:${PORT} "signalstack:create_app()"
