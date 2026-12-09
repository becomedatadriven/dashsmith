# syntax=docker/dockerfile:1
# The dashsmith runtime. A project builds its own image on top:
#   FROM ghcr.io/becomedatadriven/dashsmith:<version>
#   COPY dashsmith.yml /srv/project/
#   COPY dashboards /srv/project/dashboards
#
# The build stage installs the versions pinned in uv.lock, each checked against its hash, and downloads them
# through Aikido Safe Chain, which blocks known malware and versions published less than 48 hours ago. The
# runtime stage copies only the installed packages, so Safe Chain, uv and curl stay out of the published image.
FROM python:3.12-slim AS build
ARG SAFE_CHAIN_RELEASE=1.5.30
ARG SAFE_CHAIN_INSTALL_SHA256=c2e65ef2ae0d51cd120866297089dde88a148a0e8a4816a111c43bd60ab8293d
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl \
 && rm -rf /var/lib/apt/lists/* \
 && curl -fsSL "https://github.com/AikidoSec/safe-chain/releases/download/${SAFE_CHAIN_RELEASE}/install-safe-chain.sh" \
      -o /tmp/install-safe-chain.sh \
 && echo "${SAFE_CHAIN_INSTALL_SHA256}  /tmp/install-safe-chain.sh" | sha256sum -c - \
 && sh /tmp/install-safe-chain.sh --ci \
 && rm /tmp/install-safe-chain.sh
ENV PATH="/root/.safe-chain/shims:/root/.safe-chain/bin:${PATH}" \
    SAFE_CHAIN_LOGGING=verbose
COPY --from=ghcr.io/astral-sh/uv:0.9.7 /uv /bin/uv
RUN test "$(command -v uv)" = /root/.safe-chain/shims/uv \
 && test "$(command -v pip)" = /root/.safe-chain/shims/pip \
 && uv safe-chain-verify
WORKDIR /src
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv export --frozen --no-dev --all-extras --no-emit-project --format requirements-txt -o /requirements.txt \
 && pip install --no-cache-dir --require-hashes --prefix=/install -r /requirements.txt
COPY src ./src
RUN uv build --wheel --out-dir /dist \
 && pip install --no-cache-dir --no-deps --prefix=/install /dist/*.whl

FROM python:3.12-slim
COPY --from=build /install /usr/local
RUN useradd --system --uid 10001 --home-dir /srv dashsmith \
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
