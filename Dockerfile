FROM python:3.11-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends \
    qemu-system-arm \
    qemu-user-static \
    gdb-multiarch \
    cpio \
    e2fsprogs \
    gzip \
    xz-utils \
    make \
    bc \
    bison \
    flex \
    gcc \
    libc6-dev \
    gcc-arm-linux-gnueabi \
    libc6-dev-armel-cross \
    libssl-dev \
    git \
    netcat-openbsd \
    telnet \
    procps \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir PyYAML pytest 'setuptools>=64' wheel

WORKDIR /workspace

COPY pyproject.toml ./
COPY tbusos/ ./tbusos/
COPY boards/demo-armv7/ ./boards/demo-armv7/
COPY boards/vexpress-a9/ ./boards/vexpress-a9/
COPY kconfig/ ./kconfig/

RUN pip install --no-cache-dir --no-build-isolation --no-deps .

EXPOSE 2345 2323 2222 5900 1234
CMD ["python3", "-m", "tbusos", "--help"]
