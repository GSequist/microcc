# AN EXAMPLE, not what your project builds: write your own Dockerfile at your project's root (README.md, "Build your own").
# This one builds the example job from this folder alone: docker build -t mycron cron/
FROM python:3.13-slim

RUN apt-get update && apt-get install -y --no-install-recommends curl procps && rm -rf /var/lib/apt/lists/*
# micro-cc is a dependency of this image, nothing to install on your machine. Pin it: micro-cc[postgres]==X.Y.Z
RUN pip install --no-cache-dir "micro-cc[postgres]"
RUN useradd --create-home --uid 10001 app

# This folder is the package `cron`. It stays root-owned: the agent can't change it or a job's hooks.
WORKDIR /app
COPY . /app/cron
ENV PYTHONPATH=/app
# Everywhere `app` can write. run_one empties these of its files after every item.
ENV CRON_WIPE=/home/app:/work:/tmp:/var/tmp:/dev/shm:/dev/mqueue:/run/lock
RUN chmod 755 cron/startup.sh

# Starts as root on purpose; startup.sh drops to app.
ENTRYPOINT ["/app/cron/startup.sh"]
