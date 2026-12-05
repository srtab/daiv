# Bump with the checksums in the release's sha256sums.txt, in both app Dockerfiles.
ARG TAILWIND_VERSION="v4.2.2"
ARG TAILWIND_SHA256_X64="4ab84f2b496c402d3ec4fd25e0e5559fe1184d886dadae8fb4438344ec044c22"
ARG TAILWIND_SHA256_ARM64="ad627e77b496cccada4a6e26eafff698ef0829081e575a4baf3af8524bb00747"

FROM ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af AS uv

#########################################################################################################
# Python compile image
#########################################################################################################
FROM python:3.14.7-slim-bookworm@sha256:82bc3c539b8813ada9d68c63b40158fa002f7f33de9bf3312a3dfdc0620dff56 AS app-compiler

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
FROM python:3.14.7-slim-bookworm@sha256:82bc3c539b8813ada9d68c63b40158fa002f7f33de9bf3312a3dfdc0620dff56 AS python-builder

ARG TAILWIND_VERSION
ARG TAILWIND_SHA256_X64
ARG TAILWIND_SHA256_ARM64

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

RUN chmod +x entrypoint start-app start-worker start-crontask \
  && python -m compileall app \
  && django-admin compilemessages --ignore=.venv/**/locale \
  && mkdir -p data/media data/static \
  # Build Tailwind CSS
  && case "$(dpkg --print-architecture)" in \
       amd64) ARCH=x64 TAILWIND_SHA256="$TAILWIND_SHA256_X64" ;; \
       arm64) ARCH=arm64 TAILWIND_SHA256="$TAILWIND_SHA256_ARM64" ;; \
       *) echo "No Tailwind binary for $(dpkg --print-architecture)" >&2; exit 1 ;; \
     esac \
  && curl -sfLo tailwindcss "https://github.com/tailwindlabs/tailwindcss/releases/download/${TAILWIND_VERSION}/tailwindcss-linux-${ARCH}" \
  && echo "${TAILWIND_SHA256}  tailwindcss" | sha256sum -c - \
  && chmod +x tailwindcss \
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
