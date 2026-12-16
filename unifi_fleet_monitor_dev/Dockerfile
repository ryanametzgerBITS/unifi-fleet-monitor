ARG BUILD_FROM=python:3.12-alpine
# Home Assistant passes its own base image as BUILD_FROM; this add-on only needs plain Python,
# so it always builds on the official multi-arch Python image.
FROM python:3.12-alpine

RUN apk add --no-cache tzdata ca-certificates \
    && pip install --no-cache-dir "PyYAML==6.0.2" "websocket-client==1.8.0"

COPY app /app
COPY rules.default.yaml /app/rules.default.yaml

ENV UFM_DEV=1
WORKDIR /app
CMD ["python3", "-u", "/app/main.py"]
