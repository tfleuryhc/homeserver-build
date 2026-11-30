FROM python:3.12-slim
RUN pip install --no-cache-dir "caldav>=1.4,<3" "icalendar>=6,<7" "recurring-ical-events>=3,<4" "requests>=2.31,<3" tzdata
WORKDIR /app
COPY *.py ./
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
