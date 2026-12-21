# Wanger Rap News: one image for every role (spec §3). `serve` runs app + worker + scheduler in
# one process (the shared server, ../deploy/); docker-compose.yml here runs one role per service.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
RUN useradd --create-home --uid 10001 app

COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install .

COPY alembic.ini ./
COPY migrations ./migrations
COPY config ./config
COPY templates ./templates
COPY prompts ./prompts

USER app
EXPOSE 8080
ENTRYPOINT ["python", "-m", "wanger_rapnews"]
CMD ["serve"]
