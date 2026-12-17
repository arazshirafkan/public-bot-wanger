# The always-on server (Phase 7, deploy/ at the repository root): `serve` reads Telegram all the
# time and runs the pipeline on a timer. GitHub Actions stays the fallback (option A).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
RUN useradd --create-home --uid 10001 app

COPY pyproject.toml README.md ./
COPY src ./src
ARG EXTRAS=""
RUN pip install ".${EXTRAS}"

COPY alembic.ini ./
COPY migrations ./migrations
COPY config ./config
COPY prompts ./prompts

USER app
ENTRYPOINT ["python", "-m", "wanger_news"]
CMD ["serve"]
