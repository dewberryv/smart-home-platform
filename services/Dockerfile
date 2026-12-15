# Один Dockerfile для всех сервисов. Что собирать, задаётся аргументами (см. docker-compose.yml):
#   SERVICE_DIR  папка сервиса в репозитории, например services/home-service
#   SERVICE_NAME имя папки внутри образа, например home-service
FROM python:3.12-slim

ARG SERVICE_DIR
ARG SERVICE_NAME
ENV PYTHONUNBUFFERED=1

WORKDIR /app
# Сначала зависимости: этот слой берётся из кэша, пока requirements.txt не менялся
COPY services/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY services/common /app/common
COPY ${SERVICE_DIR} /app/${SERVICE_NAME}
WORKDIR /app/${SERVICE_NAME}

CMD ["python", "app.py"]
