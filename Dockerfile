# Sub-second leaf image for mario-eval: copies only ~300 KB of Python grader/tools
# and canonical harness on top of cached `mario-eval-base:latest` (zero RUN layers).
ARG BASE_IMAGE=mario-eval-base:latest
FROM ${BASE_IMAGE}
COPY --chown=root:root rootfs/ /
ENV PYTHONPATH=/opt/mario-eval
WORKDIR /work
