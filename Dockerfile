FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY dabot ./dabot
COPY config.example.toml ./
CMD ["sh", "-c", "[ -f config.toml ] || cp config.example.toml config.toml; exec python -m dabot.main config.toml"]
