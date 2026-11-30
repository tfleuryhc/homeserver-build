FROM python:3.12-slim
RUN pip install --no-cache-dir tzdata
WORKDIR /app
COPY execlog.py .
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
CMD ["python", "execlog.py"]
