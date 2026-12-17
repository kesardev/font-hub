FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV PIP_NO_CACHE_DIR=1
ENV HOME=/data/state

RUN python -c "import hashlib,io,os,tarfile,urllib.request; data=urllib.request.urlopen('https://github.com/ip7z/7zip/releases/download/26.06/7z2606-linux-x64.tar.xz', timeout=120).read(); digest=hashlib.sha256(data).hexdigest(); assert digest=='2b539cf067b2ad48e1baa5093dbaa8818b73542d1222a0ffde9dc5f2922ea62e', '7zz checksum mismatch: '+digest; tf=tarfile.open(fileobj=io.BytesIO(data), mode='r:xz'); member=tf.extractfile('7zz'); open('/usr/local/bin/7zz','wb').write(member.read()); tf.close(); os.chmod('/usr/local/bin/7zz', 0o755)" && 7zz i | grep -q Rar5

ARG APP_VERSION=dev
ARG BUILD_COMMIT=
ARG BUILD_TIME=
ENV APP_VERSION=$APP_VERSION
ENV BUILD_COMMIT=$BUILD_COMMIT
ENV BUILD_TIME=$BUILD_TIME

WORKDIR /app

ARG PIP_INDEX_URL=https://pypi.org/simple
COPY requirements.txt .
RUN pip install --no-cache-dir --index-url "$PIP_INDEX_URL" -r requirements.txt

COPY VERSION ./VERSION
COPY app ./app
RUN chmod -R a+rX /app/app

EXPOSE 8080
USER 1000:0

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/health', timeout=3)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1", "--proxy-headers"]
