FROM python:3.12-slim-bookworm AS dependencies

RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential default-libmysqlclient-dev pkg-config \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /tmp/requirements.txt
RUN python -m pip install --no-cache-dir --prefix=/install -r /tmp/requirements.txt

FROM python:3.12-slim-bookworm AS backend

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends libmariadb3 tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 django \
    && useradd --uid 10001 --gid django --create-home django \
    && mkdir -p /app/storage/inputs /app/storage/runs /app/staticfiles \
    && chown -R django:django /app/storage /app/staticfiles

WORKDIR /app
COPY --from=dependencies /install/ /usr/local/
COPY src/ ./src/

USER django
EXPOSE 8000
CMD ["python", "src/manage.py", "runserver", "0.0.0.0:8000"]

FROM python:3.12-slim-bookworm AS ai-wheel

WORKDIR /tmp/ai
COPY --from=ai_source /pyproject.toml /README.md ./
COPY --from=ai_source /src/ax_podcast ./src/ax_podcast
RUN python -m pip wheel --no-cache-dir --no-deps --wheel-dir /wheels .

FROM backend AS worker

ARG PODCAST_AI_REVISION=local
LABEL org.opencontainers.image.ai.revision=$PODCAST_AI_REVISION

USER root
COPY --from=ai-wheel /wheels/ /tmp/ai-wheels/
RUN set -- /tmp/ai-wheels/ax_podcast-*.whl \
    && python -m pip install --no-cache-dir "$1[providers,tts-remote]" \
    && rm -rf /tmp/ai-wheels \
    && install -d -o django -g django /app/model-cache

USER django
STOPSIGNAL SIGINT
CMD ["python", "src/manage.py", "run_worker"]

FROM backend AS production
CMD ["gunicorn", "--config", "src/config/gunicorn.py", "config.wsgi:application"]

FROM backend AS api
