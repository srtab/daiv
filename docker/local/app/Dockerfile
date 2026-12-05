# Bump with the checksums in the release's sha256sums.txt, in both app Dockerfiles.
ARG TAILWIND_VERSION="v4.2.2"
ARG TAILWIND_SHA256_X64="4ab84f2b496c402d3ec4fd25e0e5559fe1184d886dadae8fb4438344ec044c22"
ARG TAILWIND_SHA256_ARM64="ad627e77b496cccada4a6e26eafff698ef0829081e575a4baf3af8524bb00747"

FROM ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af AS uv

FROM debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e

ARG TAILWIND_VERSION
ARG TAILWIND_SHA256_X64
ARG TAILWIND_SHA256_ARM64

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
RUN case "$(dpkg --print-architecture)" in \
        amd64) ARCH=x64 TAILWIND_SHA256="$TAILWIND_SHA256_X64" ;; \
        arm64) ARCH=arm64 TAILWIND_SHA256="$TAILWIND_SHA256_ARM64" ;; \
        *) echo "No Tailwind binary for $(dpkg --print-architecture)" >&2; exit 1 ;; \
    esac \
    && mkdir -p /home/app/.local/bin \
    && curl -sfLo /home/app/.local/bin/tailwindcss "https://github.com/tailwindlabs/tailwindcss/releases/download/${TAILWIND_VERSION}/tailwindcss-linux-${ARCH}" \
    && echo "${TAILWIND_SHA256}  /home/app/.local/bin/tailwindcss" | sha256sum -c - \
    && chmod +x /home/app/.local/bin/tailwindcss

COPY --chown=app:app docker/local/app/start-* /home/app/docker/
