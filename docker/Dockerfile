FROM python:3.11.18-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Dedicated unprivileged user with a fixed UID/GID so host volume ownership
# (for example on NFS) can be set to match.
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --no-create-home \
        --shell /usr/sbin/nologin app

WORKDIR /app

# Runtime tools used by /ping, /dns and /whois. No compilers or build tools.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        dnsutils \
        iputils-ping \
        whois \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt constraints.txt ./
RUN pip install --no-cache-dir -r requirements.txt -c constraints.txt

# Application code stays root-owned and read-only for the bot user.
COPY . .

# Only the log directory is writable by the bot.
RUN mkdir -p /app/logs && chown app:app /app/logs

USER app

CMD ["python","run.py"]
