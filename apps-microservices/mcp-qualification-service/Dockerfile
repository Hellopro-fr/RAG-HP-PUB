FROM golang:1.25-alpine AS builder
WORKDIR /build
COPY apps-microservices/mcp-qualification-service/go.mod ./
RUN go mod download
COPY apps-microservices/mcp-qualification-service/ ./
RUN CGO_ENABLED=0 GOOS=linux go build -ldflags="-s -w" -o /bin/mcp-qualification ./cmd/server

FROM alpine:3.20
RUN apk add --no-cache ca-certificates \
 && adduser -D -u 10001 nonroot
COPY --from=builder /bin/mcp-qualification /bin/mcp-qualification
USER nonroot
EXPOSE 8598
ENTRYPOINT ["/bin/mcp-qualification"]
