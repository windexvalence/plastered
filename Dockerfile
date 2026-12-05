# uv is pinned (not :latest) so builds are reproducible and dependabot can bump it. MUST be >= 0.13.4:
# that release drops the compromised eMudhra/emSign roots (GHSA-hq85-5cpj-mr62).
FROM ghcr.io/astral-sh/uv:0.13.13 AS uv

########## Stage 1: build the single-file app PEX ##########
FROM python:3.14.8-slim-bookworm AS pex-builder
WORKDIR /build
ENV HTMX_VERSION=2.0.8 HTMX_FILENAME=htmx.min.js
# The wheel's version comes from setuptools-scm: there is no .git in the build context, so it is
# stamped from the release tag via SETUPTOOLS_SCM_PRETEND_VERSION (0.0.0 for non-release builds,
# matching pyproject.toml's fallback_version). get_project_version() reads it back at runtime from
# the installed distribution's metadata.
ARG PLASTERED_RELEASE_TAG=""
COPY ./pyproject.toml ./uv.lock ./
COPY ./plastered ./plastered
# Bake htmx into the static dir as a real file (resolved at runtime via importlib.resources).
ADD "https://raw.githubusercontent.com/bigskysoftware/htmx/refs/tags/v${HTMX_VERSION}/dist/${HTMX_FILENAME}" ./plastered/api/static/js/${HTMX_FILENAME}
# Export the locked runtime deps, build the plastered wheel, and build one PEX containing both.
# --venv: install into a real venv under PEX_ROOT on first boot (fast imports, real on-disk
#         static/template files for FastAPI). --sh-boot: cheap re-boot via a shell shim.
RUN --mount=from=uv,source=/uv,target=/bin/uv \
    uv lock --check \
    && uv export --locked --no-group test --no-group build --no-emit-project --no-hashes -o requirements.txt \
    && SETUPTOOLS_SCM_PRETEND_VERSION="${PLASTERED_RELEASE_TAG:-0.0.0}" uv build --wheel --out-dir ./dist \
    && uv run --only-group build pex \
        -r requirements.txt \
        ./dist/plastered-*.whl \
        -m plastered.main \
        --venv \
		--sh-boot \
		--rc \
		-o /plastered.pex

########## Stage 2: the app image (the published end-user product) ##########
FROM python:3.14.8-slim-bookworm AS plastered-app
ARG PLASTERED_RELEASE_TAG=""
LABEL org.opencontainers.image.source="https://github.com/windexvalence/plastered"
# Publish builds pass PLASTERED_RELEASE_TAG=vMAJOR.MINOR.PATCH, so the label carries the bare
# release semver; local/dev builds leave it unset and the label stays empty.
LABEL org.opencontainers.image.version="${PLASTERED_RELEASE_TAG#v}"

WORKDIR /app
# PLAYWRIGHT_BROWSERS_PATH: install the browser into a world-readable shared path instead of the
# default ~/.cache/ms-playwright — /root is 0700, so a root-home install would be unreadable to the
# non-root runtime user. Set before the install RUN below and kept for runtime resolution.
ENV PYTHONDONTWRITEBYTECODE=1 PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright
# The single PEX is the entire application: 1st-party sources (incl. static/templates/pyproject.toml,
# all resolved at runtime via importlib.resources) + all locked 3rd-party deps.
COPY --from=pex-builder /plastered.pex /app/plastered.pex
# The starter config skeleton, kept on disk so users can copy it out of the image (see the user guide).
COPY ./plastered/config/init_conf.yaml /app/init_conf.yaml
# Install the browser + its system deps via the playwright CLI shipped inside the PEX.
# The PEX venv this extracts is pointed at a throwaway PEX_ROOT and removed in the same RUN,
# so the unpacked dependency tree never lands in an image layer.
RUN PEX_ROOT=/tmp/pex-root PEX_SCRIPT=patchright /app/plastered.pex install --with-deps chromium-headless-shell \
    # Purge with-deps packages that headless-shell scraping doesn't use (verified: page load + screenshot
    # still work): the software-GL stack (libgl1-mesa-dri drags in the ~110MB libllvm15 + libz3-4;
    # headless-shell bundles SwiftShader), xvfb (headless mode never talks to an X server), and the
    # CJK/emoji/latin font packs (DOM-text scraping doesn't rasterize text).
    && apt-get purge -y --auto-remove \
        libgl1-mesa-dri \
        xvfb \
        fonts-freefont-ttf \
        fonts-ipafont-gothic \
        fonts-liberation \
        fonts-noto-color-emoji \
        fonts-tlwg-loma-otf \
        fonts-unifont \
        fonts-wqy-zenhei \
    && rm -rf /tmp/pex-root \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/* \
    && rm -rf ${PLAYWRIGHT_BROWSERS_PATH}/ffmpeg-* \
    && rm -rf /usr/share/doc /usr/share/man
# The non-root runtime user. PUID/PGID are its default ids and double as the remap request read by
# docker-entrypoint.sh: launching with `--user root -e PUID=<uid> -e PGID=<gid>` remaps the
# `plastered` user linuxserver.io-style and re-drops privileges before booting the app. PEX_ROOT
# (where the PEX extracts its venv on first boot) is /tmp-style world-writable so arbitrary
# `docker run --user <uid>:<gid>` launches work too.
ENV PUID=1000 PGID=1000
RUN groupadd --gid "${PGID}" plastered \
    && useradd --uid "${PUID}" --gid plastered --create-home --shell /usr/sbin/nologin plastered \
    && mkdir --parents --mode=1777 /app/.pex
COPY --chmod=755 ./docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
ENV APP_DIR=/app FORCE_COLOR=1 PLASTERED_RELEASE_TAG=${PLASTERED_RELEASE_TAG} PEX_ROOT=/app/.pex
USER plastered
# The entrypoint execs `/app/plastered.pex run`; `run` resolves the config path from the
# PLASTERED_CONFIG env var and launches uvicorn with the host / port / log level / workers from
# the app config.
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]

########## Stage 3: the test image (CI + local dev only; size does not matter here) ##########
FROM python:3.14.8-slim-bookworm AS plastered-test
COPY --from=uv /uv /uvx /bin/
WORKDIR /app
# Ensure uv installs in container do not create a virtualenv (since it is not needed in a container).
ENV UV_PROJECT_ENVIRONMENT=/usr/local/ HTMX_VERSION=2.0.8 HTMX_FILENAME=htmx.min.js PYTHONDONTWRITEBYTECODE=1
COPY ./pyproject.toml uv.lock .
ARG PLASTERED_RELEASE_TAG=""
# --no-install-project: the sources aren't copied yet (dependency layer caching), and the test image
# deliberately runs plastered from sources on PYTHONPATH rather than as an installed distribution
# (get_project_version() falls back to $PLASTERED_RELEASE_TAG here).
RUN uv lock --check && uv sync --locked --all-groups --no-install-project --no-cache
RUN patchright install --with-deps chromium-headless-shell \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*
COPY ./plastered /app/plastered
ADD "https://raw.githubusercontent.com/bigskysoftware/htmx/refs/tags/v${HTMX_VERSION}/dist/${HTMX_FILENAME}" /app/plastered/api/static/js/${HTMX_FILENAME}
ENV APP_DIR=/app FORCE_COLOR=1 PLASTERED_RELEASE_TAG=${PLASTERED_RELEASE_TAG} SLOW_TESTS=0
COPY ./build_scripts /app/build_scripts
COPY ./hooks /app/hooks
COPY ./docs /app/docs
COPY ./examples /app/examples
COPY ./tests /app/tests

ENTRYPOINT ["/app/tests/tests_entrypoint.sh"]
CMD ["tests"]
