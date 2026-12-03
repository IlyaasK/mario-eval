# syntax=docker/dockerfile:1.7
# mario-eval runner: ares (pinned) + footprint/v5 patches + headless n64run frontend.
# Uses BuildKit ccache mount so editing n64run.cpp or a single ares patch recompiles
# only the touched translation unit in ~1.5-2.5s instead of rebuilding all of ares.
FROM ubuntu:24.04 AS build
ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
      build-essential cmake ninja-build ccache git ca-certificates pkg-config \
      libgtk-3-dev libsdl2-dev libgl-dev libx11-dev libxrandr-dev libxi-dev \
      libasound2-dev libpulse-dev libao-dev libopenal-dev libudev-dev \
      libvulkan-dev \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY ARES_COMMIT /src/ARES_COMMIT
RUN git init ares && cd ares \
    && git remote add origin https://github.com/ares-emulator/ares.git \
    && git fetch --depth 1 origin "$(cat /src/ARES_COMMIT)" \
    && git checkout --quiet FETCH_HEAD
COPY patches /src/patches
RUN cd ares && for p in /src/patches/*.patch; do git apply "$p"; done
COPY CMakeLists.txt n64run.cpp /src/ares/n64run/
RUN --mount=type=cache,target=/ccache \
    cd ares && sed -i 's|^add_subdirectory(desktop-ui)$|add_subdirectory(n64run)|' CMakeLists.txt \
    && CCACHE_DIR=/ccache CCACHE_MAXSIZE=4G CCACHE_SLOPPINESS=time_macros,pch_defines \
       cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=Release -DARES_CORES=n64 \
         -DARES_SKIP_DEPS=ON -DENABLE_CCACHE=OFF -DARES_ENABLE_LIBRASHADER=OFF \
         -DCMAKE_C_COMPILER_LAUNCHER=ccache -DCMAKE_CXX_COMPILER_LAUNCHER=ccache \
    && CCACHE_DIR=/ccache CCACHE_MAXSIZE=4G CCACHE_SLOPPINESS=time_macros,pch_defines \
       cmake --build build --target n64run \
    && find build -name n64run -type f -perm -u+x -exec cp {} /usr/local/bin/n64run \;

FROM ubuntu:24.04
ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
      mesa-vulkan-drivers libvulkan1 libgtk-3-0t64 libsdl2-2.0-0 libgl1 \
      libasound2t64 libpulse0 libao4 libopenal1 libudev1 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /usr/local/bin/n64run /usr/local/bin/n64run
ENTRYPOINT ["/usr/local/bin/n64run"]
ENV VK_ICD_FILENAMES=/usr/share/vulkan/icd.d/lvp_icd.json
