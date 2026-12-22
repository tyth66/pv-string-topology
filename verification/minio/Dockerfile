# Build a real MinIO server image entirely inside Docker.
# The builder uses the local alpine:3.19 base (or a reachable mirrored copy);
# Go and MinIO source are downloaded from reachable HTTPS origins and checked.

FROM alpine:3.19 AS build
ARG GO_VERSION=1.27.5
ARG GO_SHA256=174b28eaedab04ef98bf14ee72d24122d14f66fcde618c76028b61d9f88fff91
ARG MINIO_TAG=RELEASE.2025-10-15T17-29-55Z
ARG MINIO_SRC_SHA256=be6d0bd3696c3a13a35f02d3a0280b64319c67918b4501c5c3d87f96d000085c
ENV GOPATH=/go GOMODCACHE=/go/pkg/mod GOCACHE=/tmp/go-cache CGO_ENABLED=0 GOPROXY=https://proxy.golang.org,direct
RUN set -eux; \
    wget -q -O /tmp/go.tgz "https://dl.google.com/go/go${GO_VERSION}.linux-amd64.tar.gz"; \
    echo "${GO_SHA256}  /tmp/go.tgz" | sha256sum -c -; \
    tar -C /usr/local -xzf /tmp/go.tgz; \
    wget -q -O /tmp/minio-src.tgz "https://codeload.github.com/minio/minio/tar.gz/refs/tags/${MINIO_TAG}"; \
    echo "${MINIO_SRC_SHA256}  /tmp/minio-src.tgz" | sha256sum -c -; \
    mkdir -p /src /out; \
    tar -C /src -xzf /tmp/minio-src.tgz; \
    cd "/src/minio-${MINIO_TAG}"; \
    /usr/local/go/bin/go build -buildvcs=false -trimpath -ldflags '-s -w' -o /out/minio .

FROM alpine:3.19 AS runtime
COPY --from=build /out/minio /usr/local/bin/minio
RUN chmod 755 /usr/local/bin/minio && mkdir -p /data
ENV MINIO_UPDATE=off
EXPOSE 9000 9001
VOLUME ["/data"]
ENTRYPOINT ["/usr/local/bin/minio"]
CMD ["server", "/data"]
