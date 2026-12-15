# Separate clean-room Harbor verifier image for Mario Eval v6.0.
#
# Contains:
#   - Patched `ares` (`n64run`), `_fast_video.so`, MIPS64 GCC toolchain, `make`, `setpriv`
#   - Canonical protected harness (`/opt/mario-eval/harness`) + `build-config.json`
#   - Grader code (`/opt/mario-eval/grader`)
#   - Precomputed reference cache (`/opt/mario-eval/reference`, root-0700)
#   - Evaluation replay corpus (`/opt/mario-eval/corpus`, root-0700)
#   - Bundled `/tests/test.sh` (root-0700) implementing two-phase privilege-dropped verification:
#       Phase A (PRODUCE): `nobody` (65534:65534) runs `grader.grade build` with zero read
#                          access to `/opt/mario-eval/reference`, `/opt/mario-eval/corpus`,
#                          `/tests`, or any mounted held-out suite.
#       Phase B (GRADE):   `root` runs `grader.grade grade --built <dir>` with zero untrusted
#                          `Makefile`/agent native code executed.
#
# NEVER visible to the agent container (`mario-eval-task:latest`).
# Build from the mario-eval repo root (after `./scripts/build-images.sh`):
#   docker build -f quickstart/harbor-verifier/Dockerfile -t mario-eval-harbor-verifier:latest .

ARG GRADER_IMAGE=mario-eval-grader:latest
ARG CORE_IMAGE=mario-eval:latest
ARG BUILDER_IMAGE=mario-eval-builder:latest
ARG TASK_BASE=mario-eval-task-base:latest

FROM ${CORE_IMAGE} AS core_src
FROM ${BUILDER_IMAGE} AS builder_src
FROM ${TASK_BASE} AS runtime_src
FROM ${GRADER_IMAGE}

USER root
RUN apt-get update && apt-get install -y --no-install-recommends strace \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /opt/mario-eval/harness /task/game /tests /var/log/mev \
    && chmod 0770 /var/log/mev
COPY --from=core_src --chown=root:root /opt/mario-eval/harness /opt/mario-eval/harness
COPY --from=builder_src --chown=root:root /opt/mario-eval/build-config.json /opt/mario-eval/build-config.json
COPY --from=runtime_src --chown=root:root /opt/mario-eval/runtime /opt/mario-eval/runtime
COPY --chown=root:root harbor/mario-eval/tests/ /tests/

# Lock down verifier secrets so Phase A (`nobody`, 65534:65534) has ZERO read access,
# while keeping grader/harness/runtime/build-config readable for Phase A clean-room compilation.
RUN chmod 755 /opt/mario-eval \
    && chmod -R a+rX /opt/mario-eval/grader /opt/mario-eval/harness /opt/mario-eval/tools \
    && chmod -R a-w,a+rX /opt/mario-eval/runtime \
    && find /opt/mario-eval/runtime -type d -exec chmod 0555 {} + \
    && chmod 644 /opt/mario-eval/build-config.json \
    && chown -R root:root /opt/mario-eval/reference /opt/mario-eval/corpus /tests \
    && chmod 700 /opt/mario-eval/reference /opt/mario-eval/corpus /tests \
    && chmod 700 /tests/test.sh

ENV HOME=/root
ENV PYTHONPATH=/opt/mario-eval
ENV MEV_REQUIRE_RUNTIME_TOOLS=1
WORKDIR /task/game
CMD ["sleep", "infinity"]
