FROM python:3.12-slim
RUN pip install --no-cache-dir "flask>=3,<4" gunicorn "requests>=2.31,<3"
WORKDIR /app
COPY control.py .
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
CMD ["gunicorn","-w","1","--threads","4","-b","0.0.0.0:8000","--timeout","60","control:app"]
