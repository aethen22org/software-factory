FROM nousresearch/hermes-agent@sha256:9f8dd7b15c93167a77a9fc0b72eca822d1ff35c322f5cdd0381c3bb18ca3d312
COPY hermes_review.py /opt/hermes/review.py
USER 65534:65534
ENV HOME=/home/reviewer HERMES_HOME=/home/reviewer/profile PYTHONDONTWRITEBYTECODE=1
HEALTHCHECK --interval=30s --timeout=3s CMD ["python", "-c", "import socket; socket.create_connection(('127.0.0.1',47831),2).close()"]
ENTRYPOINT ["python", "-u", "/opt/hermes/review.py"]
