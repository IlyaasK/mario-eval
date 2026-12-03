# Sub-second leaf image for `mario-eval-builder` (~200 KB copy, zero RUN layers).
# Contains ONLY canonical harness, sanitized build-config.json, and builder Python.
# Zero grader thresholds, reference caches, visual variants, or replays.
ARG BUILDER_BASE=mario-eval-builder-base:latest
FROM ${BUILDER_BASE}
COPY --chown=root:root rootfs/ /
USER 1000:1000
ENV HOME=/tmp
ENV PYTHONPATH=/opt/mario-eval
WORKDIR /opt/mario-eval
EXPOSE 8791
CMD ["python3", "-u", "/opt/mario-eval/tools/mev_builder_server.py"]
