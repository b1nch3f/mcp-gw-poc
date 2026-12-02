# buildctl ... --local context=. --local dockerfile=. --output type=image,name=docker.io/local/device-driver:dev
FROM docker.io/library/rust:1.100-bookworm AS build
WORKDIR /src
COPY Cargo.toml Cargo.lock ./
COPY src ./src
RUN cargo build --release --locked

FROM gcr.io/distroless/cc-debian12:nonroot
COPY --from=build /src/target/release/device-driver /device-driver
USER nonroot:nonroot
ENTRYPOINT ["/device-driver"]
