# countdown-provider-bikes: the bike-share provider, a static Go binary. The build context is the repository root, as
# go.mod replaces countdown-api with the api/ submodule (../../api).
FROM golang:1.27.5-trixie AS build

WORKDIR /src/providers/bikes
COPY api/go.mod api/go.sum /src/api/
COPY providers/bikes/go.mod providers/bikes/go.sum ./
RUN go mod download

COPY api/go /src/api/go
COPY providers/bikes/ ./
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/countdown-provider-bikes .

# The CA certificates its HTTPS fetches need, and nothing else.
FROM gcr.io/distroless/static-debian13:nonroot

LABEL org.opencontainers.image.source="https://github.com/nvor-labs/countdown"
LABEL org.opencontainers.image.description="countdown's bike-share provider: GBFS feeds and TfL's BikePoint API into the shared Redis store"

COPY --from=build /out/countdown-provider-bikes /usr/local/bin/countdown-provider-bikes
USER nonroot
ENTRYPOINT ["/usr/local/bin/countdown-provider-bikes"]
