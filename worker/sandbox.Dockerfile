FROM python:3.12-alpine
RUN addgroup -S sandbox && adduser -S -G sandbox sandbox
USER 10001:10001
WORKDIR /tmp
