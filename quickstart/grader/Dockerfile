# Sub-second leaf image for `mario-eval-grader` (~350 KB copy, zero RUN layers).
# Inherits cached 500 MB `/opt/mario-eval/reference` from `mario-eval-grader-base`
# so editing grader/*.py or tools/*.py rebuilds in ~0.3s instead of ~6s.
ARG GRADER_SIDECAR_BASE=mario-eval-grader-base:latest
FROM ${GRADER_SIDECAR_BASE}
COPY --chown=root:root rootfs/ /
USER 1000:1000
ENV HOME=/tmp
ENV PYTHONPATH=/opt/mario-eval
WORKDIR /opt/mario-eval
EXPOSE 8790
CMD ["python3", "-u", "/opt/mario-eval/tools/mev_grader_server.py"]
