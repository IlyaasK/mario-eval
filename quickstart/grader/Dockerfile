# Isolated grader sidecar image for mario-eval v4.3+.
# Holds /opt/mario-eval/{grader,tools,corpus,reference} (including baseline.z64
# and the prebuilt accepted visual variant ROMs) completely outside the agent's
# task container. Mounts the shared task workspace at /task:ro on the internal
# sandbox network and serves `mev` grading/stress/run/profile requests over HTTP.
ARG BASE_IMAGE=mario-eval-task-base:latest
ARG GRADER_IMAGE=mario-eval:latest
FROM ${BASE_IMAGE} AS base_ref
FROM ${GRADER_IMAGE}

USER root
RUN (id -u ubuntu >/dev/null 2>&1 && usermod -l agent -d /home/agent -m ubuntu && groupmod -n agent ubuntu \
        || id -u agent >/dev/null 2>&1 || useradd -m -u 1000 -s /bin/bash agent) \
    && git config --system safe.directory '*' \
    && mkdir -p /task /opt/mario-eval/corpus /opt/mario-eval/reference
COPY --from=base_ref --chown=root:root /opt/mario-eval/reference /opt/mario-eval/reference
COPY --chown=root:root rootfs/ /
RUN chmod -R a-w,a+rX /opt/mario-eval/grader /opt/mario-eval/tools /opt/mario-eval/corpus /opt/mario-eval/reference

USER 1000:1000
ENV HOME=/tmp
WORKDIR /opt/mario-eval
EXPOSE 8790
CMD ["python3", "-u", "/opt/mario-eval/tools/mev_grader_server.py"]
