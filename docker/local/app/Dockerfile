FROM ghcr.io/astral-sh/uv:0.13.14@sha256:c27ad011934a5ce853963fef628d402706dac38f6621bf9ccdae416e8fb225e8 AS uv

FROM debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e

LABEL maintainer="srtabs@gmail.com"

RUN apt-get update \
    && apt-get install -y \
        ca-certificates \
        # dependencies for building Python packages
        build-essential \
        # psycopg2 dependencies
        libpq-dev \
        # pillow
        libjpeg62 \
        libjpeg62-turbo-dev \
        zlib1g-dev \
        # Add more media types
        media-types \
        # other tools
        curl \
        vim \
        make \
        git \
        gettext \
        unzip \
        gnupg \
        ca-certificates \
        ripgrep \
        openssl \
        git-lfs \
    # Install GitHub CLI
    && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
        | dd of=/etc/apt/keyrings/githubcli-archive-keyring.gpg \
    && chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
        > /etc/apt/sources.list.d/github-cli.list \
    && apt-get update \
    && apt-get install -y \
        gh \
        # Cleaning up unused files
    && apt-get purge -y --auto-remove \
        -o APT::AutoRemove::RecommendsImportant=0 \
        -o APT::Autoremove::SuggestsImportant=0 \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/* \
    # Create aplication specific user
    && addgroup --gid 1000 --system app \
    && adduser --home /home/app --uid 1000 --system --ingroup app app

COPY --from=uv /uv /uvx /bin/

USER app
WORKDIR /home/app/src

ENV PYTHONPATH="/home/app/src/daiv"
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1
ENV PATH="/home/app/.venv/bin:/home/app/.local/bin/:$PATH"
ENV UV_PROJECT_ENVIRONMENT="/home/app/.venv"

COPY --chown=app:app pyproject.toml uv.lock .python-version ./

RUN uv sync \
    && mkdir -p /home/app/data

# Install Tailwind CSS standalone CLI (v4)
RUN --mount=type=bind,source=docker/install-tailwind,target=/tmp/install-tailwind \
    sh /tmp/install-tailwind /home/app/.local/bin/tailwindcss

COPY --chown=app:app docker/local/app/start-* /home/app/docker/
