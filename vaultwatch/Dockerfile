FROM python:3.12-slim
RUN pip install --no-cache-dir "watchdog>=4,<7" tzdata
WORKDIR /app
COPY vaultwatch.py .
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
CMD ["python", "vaultwatch.py"]
