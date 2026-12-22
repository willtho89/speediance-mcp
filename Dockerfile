FROM python:3.15.3-slim-bookworm@sha256:d774b04182cb28e408cc2857045ca7de23fcd4e813e901ea7c7038c0f43c8017 AS base

FROM base AS build
WORKDIR /build
COPY pyproject.toml README.md LICENSE ./
COPY src/ src/
RUN python -m venv /opt/speediance \
    && /opt/speediance/bin/python -m pip install --no-cache-dir .

FROM base AS runtime
ENV PATH="/opt/speediance/bin:$PATH" \
    HOME=/data \
    SPEEDIANCE_MCP_HOME=/data \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
RUN groupadd --gid 10001 speediance \
    && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /data --shell /usr/sbin/nologin speediance \
    && install -d -m 0700 -o 10001 -g 10001 /data
COPY --from=build /opt/speediance /opt/speediance
USER 10001:10001
WORKDIR /data
ENTRYPOINT ["speediance-mcp"]
CMD ["serve"]
