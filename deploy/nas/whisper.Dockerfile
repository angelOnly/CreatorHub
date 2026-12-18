FROM python:3.12-slim AS build
WORKDIR /src
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl cmake g++ make \
    && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL https://codeload.github.com/ggml-org/whisper.cpp/tar.gz/refs/tags/v1.9.2 -o /tmp/whisper.tar.gz \
    && echo "a6abd064fcca8b85e794d205abf328c522e9451db43a3eadc178b883b7d0e9cd  /tmp/whisper.tar.gz" | sha256sum --check \
    && tar -xzf /tmp/whisper.tar.gz --strip-components=1
RUN cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF \
    -DGGML_NATIVE=OFF -DGGML_SSE42=OFF -DGGML_AVX=OFF -DGGML_AVX2=OFF -DGGML_BMI2=OFF \
    -DGGML_FMA=OFF -DGGML_F16C=OFF \
    -DWHISPER_BUILD_TESTS=OFF -DWHISPER_BUILD_EXAMPLES=ON -DWHISPER_BUILD_SERVER=ON \
    && cmake --build build --target whisper-server --parallel 2

FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends curl ffmpeg libgomp1 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /src/build/bin/whisper-server /usr/local/bin/whisper-server
COPY models/whisper/ggml-tiny-q5_1.bin /models/ggml-tiny-q5_1.bin
ENTRYPOINT ["/usr/local/bin/whisper-server"]
