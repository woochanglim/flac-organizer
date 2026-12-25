FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        python3 \
        python3-pip \
        python3-setuptools \
        python3-mutagen \
        flac \
        rsgain \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md flac_organize.py ./
COPY flac_organizer ./flac_organizer

RUN pip install --no-cache-dir --no-deps --no-build-isolation --break-system-packages .

ENTRYPOINT ["flac-organize"]
CMD ["--help"]
