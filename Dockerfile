# git is not optional here: blame is the retrieval layer, so the image must be
# able to run it against a full clone.
FROM python:3.11-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY archaeology/ ./archaeology/
COPY tests/ ./tests/
COPY config.json requirements.txt ./

# Clones, the store and caches are mounted at run time, never baked in.
VOLUME ["/app/repos", "/app/store", "/app/cache", "/app/reports"]

RUN python -m unittest discover -s tests -q

RUN useradd --create-home runner && chown -R runner /app
USER runner

ENTRYPOINT ["python", "-m", "archaeology.cli"]
CMD ["--help"]
