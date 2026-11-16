ARG PYTHON_BASE
FROM ${PYTHON_BASE} AS ci-helper
COPY ci /ci
RUN python3 /ci/build.py /adp-ci

FROM ${PYTHON_BASE}

# The helper and job use the same UID on fresh Docker-managed volumes.
RUN install -d -m 0700 -o 10001 -g 10001 /builds /cache
ENV HOME=/tmp
WORKDIR /builds
USER 10001:10001
COPY --from=ci-helper /adp-ci /opt/adp-ci/adp-ci
COPY --from=ci-helper /etc/ssl/certs/ca-certificates.crt /opt/adp-ci/ca-certificates.crt
