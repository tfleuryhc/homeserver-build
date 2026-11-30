FROM python:3.12-slim
RUN pip install --no-cache-dir google-auth "requests>=2.31,<3" tzdata
WORKDIR /app
COPY evsync.py .
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
CMD ["python", "evsync.py"]
