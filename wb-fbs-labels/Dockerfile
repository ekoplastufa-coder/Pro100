FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DATA_DIR=/data
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py exporter.py fulfillment.py pngutil.py transfer.py ui.py wb_client.py ./
# Runs as root on purpose: Railway mounts volumes root-owned, so a non-root user could not write DATA_DIR.
EXPOSE 8080
CMD ["python", "app.py"]
