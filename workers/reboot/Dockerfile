# buildctl ... --local context=. --local dockerfile=. --output type=image,name=docker.io/local/reboot-worker:dev
FROM docker.io/library/golang:1.27.4 AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY cmd ./cmd
COPY internal ./internal
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/reboot-worker ./cmd/reboot-worker

FROM gcr.io/distroless/static-debian12:nonroot
COPY --from=build /out/reboot-worker /reboot-worker
USER nonroot:nonroot
ENTRYPOINT ["/reboot-worker"]
