FROM python:3.12-slim
RUN pip install --no-cache-dir google-auth requests
WORKDIR /app
COPY importer.py .
CMD ["python", "importer.py"]
