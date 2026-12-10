FROM ghcr.io/astral-sh/uv:0.13.14@sha256:c27ad011934a5ce853963fef628d402706dac38f6621bf9ccdae416e8fb225e8 AS uv

#########################################################################################################
# Python compile image
#########################################################################################################
FROM python:3.14.7-slim-trixie@sha256:51dafde81dbdb6ebde285137a295cf18a47ca95234fe388a343719cb97305b3d AS app-compiler

ENV PYTHONUNBUFFERED=1

RUN apt-get update \
  && apt-get install -y --no-install-recommends \
    # dependencies for building Python packages
    build-essential \
    # psycopg dependencies
    libpq-dev \
    # git for fetching git dependencies
    git

# Install uv
# Ref: https://docs.astral.sh/uv/guides/integration/docker/#installing-uv
COPY --from=uv /uv /bin/uv

ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1

# Create a virtual environment and make it relocatable
RUN uv venv .venv --relocatable

# Install Python dependencies
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --frozen --no-editable --no-default-groups --no-install-project

#########################################################################################################
# Python build image
#########################################################################################################
FROM python:3.14.7-slim-trixie@sha256:51dafde81dbdb6ebde285137a295cf18a47ca95234fe388a343719cb97305b3d AS python-builder

LABEL maintainer="srtabs@gmail.com"

RUN apt-get update \
  && apt-get install -y --no-install-recommends \
    # Psycopg dependencies
    libpq5 \
    # Used on healthcheckers
    curl \
    ca-certificates \
    gnupg \
    # Translations
    gettext \
    # Git
    git \
    git-lfs \
    # Ripgrep for file search
    ripgrep \
  # Install GitHub CLI
  && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
    | dd of=/etc/apt/keyrings/githubcli-archive-keyring.gpg \
  && chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg \
  && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
    > /etc/apt/sources.list.d/github-cli.list \
  && apt-get update \
  && apt-get install -y --no-install-recommends \
  # GitHub CLI
    gh \
  # Cleaning up unused files
  && apt-get purge -y --auto-remove \
    -o APT::AutoRemove::RecommendsImportant=0 \
    -o APT::Autoremove::SuggestsImportant=0 \
  && apt-get clean \
  && rm -rf /var/lib/apt/lists/* /var/cache/* \
  # Create aplication specific user
  && addgroup --system --gid 1001 daiv \
  && adduser --system --ingroup daiv --uid 1001 --home /home/daiv daiv

ENV PATH="/home/daiv/.venv/bin:$PATH"
ENV PYTHONPATH="$PYTHONPATH:/home/daiv/app/"
ENV PYTHONUNBUFFERED=1

# Copy python compiled requirements
COPY --chown=daiv:daiv --from=app-compiler /.venv /home/daiv/.venv

# Copy application code
COPY --chown=daiv:daiv ./daiv /home/daiv/app
COPY --chown=daiv:daiv ./docker/production/app/entrypoint /home/daiv/entrypoint
COPY --chown=daiv:daiv ./docker/production/app/start-app /home/daiv/start-app
COPY --chown=daiv:daiv ./docker/production/app/start-worker /home/daiv/start-worker
COPY --chown=daiv:daiv ./docker/production/app/start-crontask /home/daiv/start-crontask

USER daiv
WORKDIR /home/daiv

RUN --mount=type=bind,source=docker/install-tailwind,target=/tmp/install-tailwind \
  chmod +x entrypoint start-app start-worker start-crontask \
  && python -m compileall app \
  && django-admin compilemessages --ignore=.venv/**/locale \
  && mkdir -p data/media data/static \
  # Build Tailwind CSS
  && sh /tmp/install-tailwind tailwindcss \
  && ./tailwindcss -i app/static_src/css/input.css -o app/static/css/styles.css --minify \
  && rm tailwindcss

# Declared last so the per-commit values only invalidate this final layer.
ARG GIT_SHA
ARG BUILD_DATE
ARG REPO_URL
ENV DAIV_GIT_SHA=${GIT_SHA} \
    DAIV_BUILD_DATE=${BUILD_DATE} \
    DAIV_REPO_URL=${REPO_URL}

HEALTHCHECK --interval=10s --start-period=120s --start-interval=5s \
  CMD curl --fail http://127.0.0.1:8000/-/alive/ || exit 1

EXPOSE 8000

ENTRYPOINT ["/home/daiv/entrypoint"]
CMD ["/home/daiv/start-app"]
