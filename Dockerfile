# Works on amd64 and arm64 (Raspberry Pi 4/5, NAS boxes). Debian's ffmpeg brings VAAPI/V4L2 support.
FROM python:3.12-slim-trixie AS vigil
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg tini && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
# Debian's ffmpeg is used here, so the bundled binary is not needed.
RUN grep -v '^imageio-ffmpeg' requirements.txt > /tmp/req.txt && pip install --no-cache-dir -r /tmp/req.txt
COPY vigil vigil
COPY models models
RUN useradd --uid 1000 --create-home vigil && mkdir /data && chown vigil /data
USER vigil
VOLUME /data
EXPOSE 8088
ENTRYPOINT ["tini", "--"]
CMD ["python", "-m", "vigil", "serve", "--host", "0.0.0.0", "--port", "8088", "--data", "/data", "--models", "/app/models"]

# docker-compose.demo.yml: the same with the test clip.
FROM vigil AS demo
COPY testdata testdata
CMD ["python", "-m", "vigil", "demo", "--host", "0.0.0.0", "--port", "8088", "--data", "/data", "--models", "/app/models"]

# Built when no target is named.
FROM vigil
