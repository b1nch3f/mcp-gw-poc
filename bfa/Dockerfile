# Build from the poc folder (BFA needs ../proto):
#   buildctl ... --local context=. --local dockerfile=bfa --output type=image,name=docker.io/local/bfa:dev
FROM docker.io/library/golang:1.27.4 AS build
WORKDIR /src
COPY proto/gen/go ./proto/gen/go
COPY bfa/go.mod bfa/go.sum ./bfa/
RUN cd bfa && go mod download
COPY bfa ./bfa
RUN cd bfa && CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/bfa ./cmd/bfa

FROM gcr.io/distroless/static-debian12:nonroot
COPY --from=build /out/bfa /bfa
USER nonroot:nonroot
ENTRYPOINT ["/bfa"]
