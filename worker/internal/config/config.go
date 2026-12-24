// Package config provides worker configuration from environment variables.
//
//	GALAXY_NATS_URL       — message bus address, login included; not needed after pairing
//	GALAXY_WORKER_ID      — worker identifier (default: made once and remembered)
//	GALAXY_WORKER_TYPE    — device type (default: linux)
//	GALAXY_WORKER_PORT    — health check HTTP port (default: 8300)
//	GALAXY_WORKER_STATE   — where pairing is remembered (default: ~/.galaxy/worker.json)
//	GALAXY_HEARTBEAT_SEC  — heartbeat interval in seconds (default: 10)
//	GALAXY_MAX_CONCURRENT — how many jobs run at once (default: 4)
package config

import (
	"net/url"
	"os"
	"strconv"

	"github.com/ufo-galaxy/agentic-os/worker/internal/pairing"
)

// Version is reported when the worker registers.
const Version = "2.0.0"

// Config holds all worker configuration.
type Config struct {
	NATSURL       string
	WorkerID      string
	DeviceType    string
	Hostname      string
	HealthPort    int
	HeartbeatSec  int
	MaxConcurrent int
}

// Load reads configuration from environment variables, then from what pairing left behind.
func Load() *Config {
	hostname, _ := os.Hostname()
	path := pairing.Path()
	state := pairing.Load(path)
	id := os.Getenv("GALAXY_WORKER_ID")
	if id == "" {
		if state.WorkerID == "" {
			state.WorkerID = pairing.NewWorkerID()
			_ = pairing.Save(path, state) // without it the next start is a new name, nothing worse
		}
		id = state.WorkerID
	}
	bus := os.Getenv("GALAXY_NATS_URL")
	if bus == "" {
		bus = state.NATSURL
	}
	if bus == "" {
		bus = "nats://localhost:4222"
	}
	return &Config{
		NATSURL: bus, WorkerID: id, DeviceType: envOr("GALAXY_WORKER_TYPE", "linux"), Hostname: hostname,
		HealthPort: envInt("GALAXY_WORKER_PORT", 8300), HeartbeatSec: envInt("GALAXY_HEARTBEAT_SEC", 10),
		MaxConcurrent: envInt("GALAXY_MAX_CONCURRENT", 4),
	}
}

// SafeURL is the bus address without the login, for logs.
func (c *Config) SafeURL() string {
	u, err := url.Parse(c.NATSURL)
	if err != nil || u.Host == "" {
		return "(invalid address)"
	}
	return u.Scheme + "://" + u.Host
}

func envOr(key, fallback string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return fallback
}

func envInt(key string, fallback int) int {
	if n, err := strconv.Atoi(os.Getenv(key)); err == nil && n > 0 {
		return n
	}
	return fallback
}
