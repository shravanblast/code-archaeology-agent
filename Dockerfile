# The image is the whole service: code, the web UI, full clones of the three
# repositories (blame needs complete history) and a seed evidence store, so a
# fresh deployment answers questions as soon as it starts. Background ingestion
# then pulls new commits on a schedule.
FROM python:3.11-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY archaeology/ ./archaeology/
COPY tests/ ./tests/
COPY seed/ ./seed/
COPY config.json requirements.txt ./

# Full clones of every configured repository, taken at build time.
RUN python -c "import json,subprocess; [subprocess.run(['git','clone','--quiet',s['url'],'/opt/repos/'+r.split('/')[1]],check=True) for r,s in json.load(open('config.json'))['repos'].items()]"

# A failing test fails the build, so a broken image is never deployed.
RUN python -m unittest discover -s tests -q

RUN useradd --create-home runner \
 && mkdir -p /data && chown -R runner /data /app \
 && git config --system --add safe.directory '*'
USER runner

ENV DATA_DIR=/data SEED_DIR=/app/seed SEED_REPOS=/opt/repos PORT=8000 PYTHONUNBUFFERED=1
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s \
  CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('PORT','8000'), timeout=4)"

ENTRYPOINT ["python", "-m", "archaeology.cli"]
CMD ["serve"]
