# The Juniper API: the Twilio webhook and the dashboard API. Railway builds this file by itself.
FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1
COPY pyproject.toml README.md config.yaml ./
COPY src ./src
# Editable, because the app finds config.yaml next to src.
RUN pip install --no-cache-dir -e ".[postgres,twilio]"
RUN useradd --system juniper
USER juniper
EXPOSE 8000
CMD ["sh", "-c", "exec juniper serve --host 0.0.0.0 --port ${PORT:-8000}"]
