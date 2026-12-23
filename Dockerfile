FROM python:3.12-slim

# git + git-lfs always. Set INSTALL_VCS=1 to also add Mercurial and Subversion.
# Perforce (p4) and Plastic (cm) are not in Debian: mount or add them yourself.
ARG INSTALL_VCS=0
RUN apt-get update \
 && apt-get install -y --no-install-recommends git git-lfs ca-certificates \
 && if [ "$INSTALL_VCS" = "1" ]; then apt-get install -y --no-install-recommends mercurial subversion; fi \
 && git config --system safe.directory '*' \
 && rm -rf /var/lib/apt/lists/*

RUN useradd -m -u 1000 gp && mkdir -p /repos /data && chown gp:gp /data
WORKDIR /app
COPY game_profiler ./game_profiler
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    GP_HOST=0.0.0.0 GP_PORT=8080 GP_SOURCES_ROOT=/repos GP_OUTPUT_ROOT=/data
USER gp
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request as u;u.urlopen('http://127.0.0.1:8080/api/info')"
CMD ["python", "-m", "game_profiler.ui"]
