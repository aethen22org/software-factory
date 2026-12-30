FROM nousresearch/hermes-agent@sha256:9f8dd7b15c93167a77a9fc0b72eca822d1ff35c322f5cdd0381c3bb18ca3d312
COPY review.py /opt/hermes/review.py
USER 65534:65534
ENV HOME=/tmp HERMES_HOME=/tmp/profile PYTHONDONTWRITEBYTECODE=1
ENTRYPOINT ["python", "-u", "/opt/hermes/review.py"]
