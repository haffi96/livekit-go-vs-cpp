FROM ubuntu:noble AS build
# Stock release, no patches.
ARG LIVEKIT_SDK_VERSION=1.13.1
RUN apt-get update && apt-get install -y --no-install-recommends \
    g++ cmake make curl ca-certificates libssl-dev && rm -rf /var/lib/apt/lists/*
RUN case "$(uname -m)" in aarch64) arch=arm64 ;; *) arch=x64 ;; esac \
    && mkdir /sdk && curl -fsSL "https://github.com/livekit/client-sdk-cpp/releases/download/v${LIVEKIT_SDK_VERSION}/livekit-sdk-ubuntu-24.04-${arch}-${LIVEKIT_SDK_VERSION}.tar.gz" \
    | tar xz -C /sdk --strip-components=1
WORKDIR /src
COPY CMakeLists.txt main.cc framer.h ./
RUN cmake -B build -DCMAKE_BUILD_TYPE=Release -DCMAKE_PREFIX_PATH=/sdk -DCMAKE_INSTALL_PREFIX=/out \
    && cmake --build build -j && cmake --install build

FROM ubuntu:noble
RUN apt-get update && apt-get install -y --no-install-recommends iproute2 ca-certificates libcurl4t64 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /sdk/lib/*.so* /usr/local/lib/
COPY --from=build /out/bin/cpp_publisher /usr/local/bin/
RUN ldconfig
