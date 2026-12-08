FROM python:3.11-slim

WORKDIR /app

# git is needed to pip-install falcon-core from GitHub
RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

# Upgrade pip for better download handling
RUN pip install --upgrade pip

# Install falcon-core and psycopg2 for PostgreSQL support.
# From the default branch (main), as falcon-trader does. This was pinned to
# @development, which had fallen 47 commits behind main and lacked the Finviz
# column-id fix, so screens came back with no volume or relative volume.
RUN pip install --no-cache-dir --timeout 120 \
    "falcon-core @ git+https://github.com/TradingAsBuddies/falcon-core.git" \
    psycopg2-binary

# Copy and install screener
COPY . .
RUN pip install --no-cache-dir --timeout 120 .

ENTRYPOINT ["falcon-screener"]
