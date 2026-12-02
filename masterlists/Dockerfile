FROM python:3.12-slim
RUN pip install --no-cache-dir "requests>=2.31,<3" "pyyaml>=6,<7" tzdata
WORKDIR /app
COPY --from=common tenancy.py .
COPY masterlists.py .
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
CMD ["python", "masterlists.py"]
