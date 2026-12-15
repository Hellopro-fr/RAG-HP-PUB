FROM golang:1.26.10-alpine@sha256:87c65a688975c0b1d4585d204874c45ca78354670e3a5f11368c5a492303d696 AS builder
WORKDIR /build
COPY apps-microservices/mcp-leexi-service/ /build/
RUN go mod tidy
RUN CGO_ENABLED=0 GOOS=linux go build -o /bin/mcp-leexi ./cmd/server/

FROM alpine:3.21
# refresh OS packages of the final stage (fixable CVEs in base layers)
RUN apk upgrade --no-cache
RUN apk add --no-cache ca-certificates
COPY --from=builder /bin/mcp-leexi /bin/mcp-leexi
EXPOSE 8589
ENTRYPOINT ["/bin/mcp-leexi"]
