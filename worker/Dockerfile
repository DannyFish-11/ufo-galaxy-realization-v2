# ============================================================================
# Galaxy Agentic OS — Go Edge Worker
# Multi-stage build: compile → minimal runtime with Docker CLI
# ============================================================================

# ── Build stage ────────────────────────────────────────────────────────────
FROM golang:1.22-alpine AS builder

WORKDIR /build
COPY go.mod ./
COPY go.sum* ./
RUN go mod download

COPY . .
RUN CGO_ENABLED=0 GOOS=linux go build -ldflags="-s -w" -o /galaxy-worker ./cmd/worker/

# ── Runtime stage ──────────────────────────────────────────────────────────
FROM alpine:3.19

RUN apk add --no-cache \
    ca-certificates \
    docker-cli

COPY --from=builder /galaxy-worker /usr/local/bin/galaxy-worker

# Health check (constraint C8)
HEALTHCHECK --interval=10s --timeout=3s --retries=3 \
    CMD wget --spider -q http://127.0.0.1:8300/health || exit 1

# Pairing is remembered here; keep it in a volume
ENV GALAXY_WORKER_STATE=/data/worker.json

ENTRYPOINT ["galaxy-worker"]
