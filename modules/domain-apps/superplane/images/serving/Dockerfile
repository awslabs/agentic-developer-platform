# Supply a qualified upstream vLLM image by digest. Model choice belongs to the request.
ARG BASE_IMAGE
FROM ${BASE_IMAGE}
USER root
COPY adp_auth.py serve.py probe.py /opt/adp-serving/
RUN chmod 0555 /opt/adp-serving /opt/adp-serving/*.py
ENV HOME=/tmp USER=superplane LOGNAME=superplane XDG_CACHE_HOME=/tmp/cache HF_HOME=/tmp/huggingface
USER 65532:65532
ENTRYPOINT ["python3", "/opt/adp-serving/serve.py"]
