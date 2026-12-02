FROM python:3.12-slim
RUN pip install --no-cache-dir "pyyaml>=6,<7" tzdata
WORKDIR /app
COPY --from=common tenancy.py vaultcmd.py ./
COPY portal.py .
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
CMD ["python", "portal.py"]
