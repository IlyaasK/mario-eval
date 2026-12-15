# Harbor-compatible environment image for Mario Eval v6.0.
# Prerequisite: build the local clean-room base image with `./scripts/build-images.sh`
# using your own legally obtained US Super Mario 64 ROM (`./sm64/setup.sh <rom.z64>`).
# No copyrighted Nintendo ROMs, code, or assets are distributed in this repository.
ARG MARIO_EVAL_TASK_IMAGE=mario-eval-task:latest
FROM ${MARIO_EVAL_TASK_IMAGE}

ENV N64_INST=/opt/libdragon
ENV PATH="/opt/libdragon/bin:${PATH}"
WORKDIR /task/game
