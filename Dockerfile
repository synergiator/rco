# RCO application image only; NOT the isolated candidate verification backend.
FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir .

# Reports, state and worktrees are written here; mount it from the host.
RUN mkdir -p /out
ENTRYPOINT ["rco"]
CMD ["--help"]
