FROM python:3.14-slim-bookworm AS builder
RUN pip install poetry==2.4.2

FROM builder AS test
RUN pip install -U pipenv

FROM scratch AS empty

FROM python:3.14-slim-trixie
COPY --from=builder /app /app
