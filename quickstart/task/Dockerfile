# Split leaf task image for mario-eval v4.3+ (<1 MB context, ~1s rebuild).
# Strips /opt/mario-eval/{grader,tools,reference} and grader.json from the agent
# container so UID 1000 cannot read grader internals, integrity regexes,
# baseline.z64, or accepted visual variant ROM binaries. All `mev` grading,
# stress, diff, run, and profile calls go through the thin client to the
# isolated `mev-grader` sidecar on the internal sandbox network.
ARG BASE_IMAGE=mario-eval-task-base:latest
FROM ${BASE_IMAGE}

USER root
RUN rm -rf /opt/mario-eval/grader /opt/mario-eval/tools /opt/mario-eval/reference /opt/mario-eval/corpus /opt/mario-eval/harness
COPY --chown=root:root rootfs/ /
RUN install -d -o 1000 -g 1000 /home/agent/.gemini/config /home/agent/.config/opencode /home/agent/.kimi-code

USER agent
ENV HOME=/home/agent
ENV N64_INST=/opt/libdragon
ENV PATH="/opt/libdragon/bin:${PATH}"
WORKDIR /task/game
