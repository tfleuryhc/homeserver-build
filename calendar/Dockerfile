FROM python:3.12-slim
RUN pip install --no-cache-dir "requests>=2.31,<3" tzdata
WORKDIR /app
COPY calreminder.py .
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
CMD ["python", "calreminder.py"]
