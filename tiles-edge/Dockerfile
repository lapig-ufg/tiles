FROM golang:1.27-bookworm AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY . .
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /tiles-edge .

FROM gcr.io/distroless/static-debian12:nonroot
COPY --from=build /tiles-edge /tiles-edge
USER nonroot
EXPOSE 8080 9090
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s CMD ["/tiles-edge", "healthcheck"]
ENTRYPOINT ["/tiles-edge"]
