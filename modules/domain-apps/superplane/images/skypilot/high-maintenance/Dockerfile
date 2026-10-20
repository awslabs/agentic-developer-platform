ARG KUBECTL_SECURITY_IMAGE=879318057152.dkr.ecr.us-east-1.amazonaws.com/adp-arc-runner@sha256:5a51c41fe984154d7618ccce424e4bd5a5aff50b7e98c5a95f55da1475ed4c0b
FROM ${KUBECTL_SECURITY_IMAGE} AS kubectl-security
FROM 879318057152.dkr.ecr.us-east-1.amazonaws.com/adp-superplane-skypilot@sha256:ca5fe2fbf4836112563ae1eee8bac8ba829109f741dd838474c3d7718c37c56e AS go-security
FROM public.ecr.aws/docker/library/python:3.10.22-slim@sha256:6ff506466f8b1e981719b468cc0023b8ef000b983cdec0eafe119d01f379e31d AS python-security
RUN rm -rf /usr/local/lib/python3.10/site-packages
FROM scratch
COPY --from=kubectl-security /bin/kubectl /go-tools/kubectl
COPY --from=kubectl-security /licenses/kubectl/ /licenses/kubectl/
COPY --from=python-security /usr/local/bin/python3.10 /python-runtime/bin/python3.10
COPY --from=python-security /usr/local/lib/libpython3.10.so.1.0 /usr/local/lib/libpython3.so /python-runtime/lib/
COPY --from=python-security /usr/local/lib/python3.10 /python-runtime/lib/python3.10/
COPY --from=python-security /usr/local/include/python3.10 /python-runtime/include/python3.10/
COPY --from=go-security /bin/ /go-tools/
COPY --from=go-security /usr/share/licenses/skypilot-go-tools/ /licenses/
ADD --checksum=sha256:1bea5af7463f59c4719db48fe739579a2a4f569c96f26c086edda85c96da9f59 https://files.pythonhosted.org/packages/9a/ce/e74453531b0c49a58d0e8a4f9bab4495705859fee4a4f7de27d58f4a791a/virtualenv-21.7.13-py3-none-any.whl /wheels/virtualenv-21.7.13-py3-none-any.whl
ADD --checksum=sha256:7002251225e10e29d2e1f49e6532613fe5d5d9f0b6f1f02997a52b38fe56899e https://files.pythonhosted.org/packages/d6/0b/29d7965215f8ef830a7ca1f42997fe13e5693d85e9edb18f938d063ef5f2/gitpython-3.1.62-py3-none-any.whl /wheels/gitpython-3.1.62-py3-none-any.whl
ADD --checksum=sha256:0cf3cae568d36aa9576b28dfb35f11328f1cb974ca7647d9475ebb86c75ac6e3 https://files.pythonhosted.org/packages/92/9d/c4e665119135114480843e7ab388fa94d8480650450e6f8e26b70d323a4c/urllib3-2.8.0-py3-none-any.whl /wheels/urllib3-2.8.0-py3-none-any.whl
ADD --checksum=sha256:d4e244cf17b8b29819ed78003d55fbacf86eda23425b075454fff9271b79377a https://files.pythonhosted.org/packages/43/5e/21abf578182fb15006a57faf3711a1e659e29d600d19b6e557eae908c81d/python_discovery-1.6.0-py3-none-any.whl /wheels/python_discovery-1.6.0-py3-none-any.whl
COPY wheel-lock.json uv-lock.json go-lock.json install.py install_python.py verify_runtime.py /maintenance/
USER 65532:65532
