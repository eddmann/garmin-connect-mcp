# Multi-stage build for minimal final image
FROM --platform=$TARGETPLATFORM ghcr.io/astral-sh/uv:latest AS uv

FROM --platform=$TARGETPLATFORM python:3.12-slim AS builder

# Install uv for faster dependency management
COPY --from=uv /uv /usr/local/bin/uv

# Set working directory
WORKDIR /app

# Copy dependency files and README (needed for package metadata)
COPY pyproject.toml uv.lock* README.md ./

# Copy source code (needed for building the package)
COPY src/ ./src/

# Install dependencies into a virtual environment
RUN uv sync --frozen --no-dev

# Final stage - minimal runtime image
FROM --platform=$TARGETPLATFORM python:3.12-slim

# Set working directory
WORKDIR /app

# Copy virtual environment from builder
COPY --from=builder /app/.venv /app/.venv

# Copy application code
COPY src/ ./src/
COPY pyproject.toml ./

# Set environment variables
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# The server runs via stdio by default (uvx/Claude Desktop/Docker), or over HTTP
# when MCP_TRANSPORT=http is set (e.g. Railway). EXPOSE only documents the HTTP
# case; PORT is provided by the hosting platform at runtime.
EXPOSE 8000

# Health check: verifies the interpreter/deps when running stdio, or hits the
# HTTP /health route when MCP_TRANSPORT is set to an HTTP transport.
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD python -c "\
import os, urllib.request; \
transport = os.environ.get('MCP_TRANSPORT', 'stdio'); \
port = os.environ.get('PORT', os.environ.get('FASTMCP_PORT', '8000')); \
urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=2) if transport != 'stdio' else __import__('garmin_connect_mcp')" \
    || exit 1

# Run the MCP server
ENTRYPOINT ["garmin-connect-mcp"]
