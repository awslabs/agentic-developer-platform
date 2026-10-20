FROM 879318057152.dkr.ecr.us-east-1.amazonaws.com/adp-dev-agent-context-deepwiki@sha256:c7cf12e4f48eb63a1eb2f86fccc27bec8d7c92f89f0df258ea54f4806ec6b3eb
USER root
RUN /usr/local/bin/python3.11 -m pip install --no-cache-dir --upgrade setuptools==84.0.0 && /usr/local/bin/python3.11 -m pip check
USER 10001:10001
