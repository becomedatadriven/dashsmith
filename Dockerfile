# The dashsmith runtime. A project builds its own image on top:
#   FROM ghcr.io/becomedatadriven/dashsmith:<version>
#   COPY dashsmith.yml /srv/project/
#   COPY dashboards /srv/project/dashboards
FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.9.7 /uv /bin/uv
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN uv build --wheel --out-dir /dist

FROM python:3.12-slim
RUN --mount=type=bind,from=build,source=/dist,target=/dist \
    pip install --no-cache-dir "$(ls /dist/*.whl)[all]" \
 && useradd --system --uid 10001 --home-dir /srv dashsmith \
 && mkdir -p /srv/project /data \
 && chown dashsmith /data
USER dashsmith
WORKDIR /srv/project
ENV DASHSMITH_CONFIG=/srv/project/dashsmith.yml \
    DASHSMITH_HOST=0.0.0.0 \
    DASHSMITH_PORT=8000 \
    DASHSMITH_CACHE_DIR=/data \
    PYTHONUNBUFFERED=1
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request,os; urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"DASHSMITH_PORT\"]}/health')"
ENTRYPOINT ["dashsmith"]
CMD ["serve"]
