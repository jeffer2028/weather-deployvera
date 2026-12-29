FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=3000

WORKDIR /app
COPY app.py ./

EXPOSE 3000

CMD ["python", "-u", "app.py"]
