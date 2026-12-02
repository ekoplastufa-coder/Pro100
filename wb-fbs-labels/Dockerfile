FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1
COPY app.py .
RUN useradd -r app && chown -R app /app
USER app
EXPOSE 8080
CMD ["python", "app.py"]
