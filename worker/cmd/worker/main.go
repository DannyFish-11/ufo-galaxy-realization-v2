// Galaxy edge worker: a machine that takes code jobs off the message bus and runs them in a sandbox.
//
//	galaxy-worker --pair 123456 --gateway http://100.64.0.1:9000   (once: the code comes from the agent)
//	galaxy-worker                                                  (from then on)
//
// A job is an AIP v3 task_assign on galaxy.tasks.dispatch.<id> or galaxy.task.dispatch.<id>; the only action it
// knows is run_code. Anything else is answered with "failed", never with an empty success.
package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"log"
	"net/http"
	"os"
	"os/signal"
	"runtime"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/ufo-galaxy/agentic-os/worker/internal/config"
	"github.com/ufo-galaxy/agentic-os/worker/internal/executor"
	"github.com/ufo-galaxy/agentic-os/worker/internal/heartbeat"
	"github.com/ufo-galaxy/agentic-os/worker/internal/lsp"
	natsclient "github.com/ufo-galaxy/agentic-os/worker/internal/nats"
	"github.com/ufo-galaxy/agentic-os/worker/internal/pairing"
)

// Registration mirrors contracts WorkerRegistrationModel.
type Registration struct {
	WorkerID           string              `json:"worker_id"`
	Hostname           string              `json:"hostname"`
	DeviceType         string              `json:"device_type"`
	Platform           string              `json:"platform"`
	OSVersion          string              `json:"os_version"`
	WorkerVersion      string              `json:"worker_version"`
	Capabilities       []Capability        `json:"capabilities"`
	SupportedLanguages []string            `json:"supported_languages"`
	HasDocker          bool                `json:"has_docker"`
	CPUCores           int                 `json:"cpu_cores"`
	RegisteredAt       *executor.Timestamp `json:"registered_at,omitempty"`
}

// Capability mirrors contracts WorkerCapabilityModel.
type Capability struct {
	Name    string `json:"name"`
	Version string `json:"version"`
	Enabled bool   `json:"enabled"`
}

// Shutdown mirrors contracts WorkerShutdownModel.
type Shutdown struct {
	WorkerID   string              `json:"worker_id"`
	Reason     string              `json:"reason"`
	ShutdownAt *executor.Timestamp `json:"shutdown_at,omitempty"`
}

// Job is an AIP v3 task_assign.
type Job struct {
	TaskID    string `json:"task_id"`
	TraceID   string `json:"trace_id"`
	Action    string `json:"action"`
	Timestamp int64  `json:"timestamp"`
	TimeoutMS int64  `json:"timeout_ms"`
	Params    struct {
		Language      string            `json:"language"`
		Code          string            `json:"code"`
		TimeoutS      float64           `json:"timeout_s"`
		MemoryLimitMB int64             `json:"memory_limit_mb"`
		Env           map[string]string `json:"env"`
		LSPCheck      bool              `json:"lsp_check"`
	} `json:"params"`
}

// expired: whoever sent it has stopped waiting. A worker that comes back after a day must not run yesterday's jobs.
func (j *Job) expired(now time.Time) bool {
	return j.Timestamp > 0 && j.TimeoutMS > 0 && now.UnixMilli() > j.Timestamp+j.TimeoutMS
}

type runner interface {
	Execute(context.Context, executor.CodePayload, executor.Limits) (*executor.ExecResult, error)
}

// Worker holds the state for the edge worker.
type Worker struct {
	id        string
	publish   func(subject string, data interface{}) error
	sandbox   runner
	noSandbox string
	slots     chan struct{}
	active    int32
	completed int64
	failed    int64
}

func (w *Worker) result(job *Job, status string) *executor.TaskResult {
	r := executor.NewTaskResult(job.TaskID, w.id, status)
	if job.TraceID != "" {
		r.Metadata["trace_id"] = job.TraceID
	}
	r.Metadata["result_id"] = fmt.Sprintf("%s:%s:%d", job.TaskID, status, time.Now().UnixNano())
	return r
}

func (w *Worker) send(r *executor.TaskResult) {
	subject := "galaxy.tasks.result." + r.TaskID
	var err error
	for i := 0; i < 5; i++ { // the bus restarts together with the owner's computer; the answer waits for it
		if err = w.publish(subject, r); err == nil {
			return
		}
		time.Sleep(time.Duration(i+1) * time.Second)
	}
	log.Printf("[Worker] could not send the %s of job %s: %v", r.Status, r.TaskID, err)
}

// take accepts a job and returns at once; at most cap(slots) jobs run together, the rest wait their turn.
func (w *Worker) take(ctx context.Context, data []byte) {
	var job Job
	if err := json.Unmarshal(data, &job); err != nil || job.TaskID == "" {
		log.Printf("[Worker] not a job, ignored: %v", err)
		return
	}
	if job.expired(time.Now()) {
		log.Printf("[Worker] job %s is past its deadline, not run", job.TaskID)
		return
	}
	go func() {
		w.slots <- struct{}{}
		defer func() { <-w.slots }()
		if job.expired(time.Now()) {
			log.Printf("[Worker] job %s waited past its deadline, not run", job.TaskID)
			return
		}
		atomic.AddInt32(&w.active, 1)
		defer atomic.AddInt32(&w.active, -1)
		log.Printf("[Worker] job %s: %s", job.TaskID, job.Action)
		w.send(w.result(&job, "running"))
		r := w.run(ctx, &job)
		if r.Status == "success" {
			atomic.AddInt64(&w.completed, 1)
		} else {
			atomic.AddInt64(&w.failed, 1)
		}
		w.send(r)
		log.Printf("[Worker] job %s: %s", job.TaskID, r.Status)
	}()
}

func (w *Worker) run(ctx context.Context, job *Job) *executor.TaskResult {
	started := executor.NowTimestamp()
	fail := func(code, why string) *executor.TaskResult {
		r := w.result(job, "failed")
		r.StartedAt, r.CompletedAt = started, executor.NowTimestamp()
		r.Error = &executor.ErrorInfo{Code: code, Message: why, Source: "worker"}
		return r
	}
	if job.Action != "run_code" {
		return fail("UNSUPPORTED_ACTION", fmt.Sprintf("this worker only does run_code, not %q", job.Action))
	}
	if w.sandbox == nil {
		return fail("NO_SANDBOX", "no sandbox on this machine: "+w.noSandbox)
	}
	if job.Params.LSPCheck {
		if check := lsp.NewChecker().Check(ctx, job.Params.Language, job.Params.Code); !check.Passed {
			r := fail("LSP_CHECK_FAILED", fmt.Sprintf("the language server found %d errors, not run", check.ErrorCount))
			r.Status, r.LSPResult = "lsp_failed", check
			return r
		}
	}
	out, err := w.sandbox.Execute(ctx,
		executor.CodePayload{Language: job.Params.Language, Source: job.Params.Code, EnvVars: job.Params.Env},
		executor.Limits{
			Timeout:       time.Duration(job.Params.TimeoutS * float64(time.Second)),
			MemoryLimitMB: job.Params.MemoryLimitMB,
		})
	if err != nil {
		return fail("SANDBOX_ERROR", err.Error())
	}
	status := "success"
	switch {
	case out.TimedOut:
		status = "timeout"
	case out.ExitCode != 0:
		status = "failed"
	}
	r := w.result(job, status)
	r.StartedAt, r.CompletedAt, r.ExecutionOutput = started, executor.NowTimestamp(), out
	if out.TimedOut {
		r.Error = &executor.ErrorInfo{Code: "TIMEOUT", Message: "the program was stopped at its time limit", Source: "worker"}
	}
	return r
}

func (w *Worker) register(cfg *config.Config) {
	reg := Registration{
		WorkerID: cfg.WorkerID, Hostname: cfg.Hostname, DeviceType: cfg.DeviceType,
		Platform: runtime.GOOS, OSVersion: runtime.GOARCH, WorkerVersion: config.Version,
		Capabilities:       []Capability{{Name: "run_code", Version: config.Version, Enabled: w.sandbox != nil}},
		SupportedLanguages: []string{"python", "bash", "javascript"},
		HasDocker:          w.sandbox != nil, CPUCores: runtime.NumCPU(), RegisteredAt: executor.NowTimestamp(),
	}
	for {
		err := w.publish("galaxy.workers.register", reg)
		if err == nil {
			log.Println("[Worker] registered")
			return
		}
		log.Printf("[Worker] could not register yet: %v", err)
		time.Sleep(5 * time.Second)
	}
}

func pair(code, gateway string) error {
	if gateway == "" {
		return fmt.Errorf("--pair needs --gateway, the address the agent gave together with the code")
	}
	path := pairing.Path()
	state := pairing.Load(path)
	if id := os.Getenv("GALAXY_WORKER_ID"); id != "" {
		state.WorkerID = id
	} else if state.WorkerID == "" {
		state.WorkerID = pairing.NewWorkerID()
	}
	log.Println("[Worker] asked to join; click “Approve” on the computer the agent runs on")
	bus, err := pairing.Claim(gateway, code, state.WorkerID)
	if err != nil {
		return err
	}
	state.NATSURL = bus
	if err := pairing.Save(path, state); err != nil {
		return err
	}
	log.Printf("[Worker] joined as %s", state.WorkerID)
	return nil
}

func main() {
	code := flag.String("pair", "", "one-time pairing code from the agent")
	gateway := flag.String("gateway", "", "address of the computer the agent runs on, e.g. http://100.64.0.1:9000")
	noRun := flag.Bool("no-run", false, "pair and exit")
	flag.Parse()
	if *code != "" {
		if err := pair(*code, *gateway); err != nil {
			log.Fatalf("[Worker] pairing failed: %v", err)
		}
	}
	if *noRun {
		return
	}

	cfg := config.Load()
	log.Printf("[Worker] starting (id=%s, bus=%s)", cfg.WorkerID, cfg.SafeURL())
	w := &Worker{id: cfg.WorkerID, slots: make(chan struct{}, cfg.MaxConcurrent)}
	nc, err := natsclient.New(cfg.NATSURL, cfg.WorkerID, func() { w.register(cfg) }, func() {
		log.Fatal("[Worker] this machine was removed from the agent, stopping; to join again: --pair <code> --gateway <address>")
	})
	if err != nil {
		log.Fatalf("[Worker] %v", err)
	}
	w.publish = nc.Publish

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	if sandbox, err := executor.NewSandbox(); err != nil {
		w.noSandbox = err.Error()
		log.Printf("[Worker] no sandbox, cannot run code: %v", err)
	} else {
		w.sandbox = sandbox
		go sandbox.Prepare(ctx)
	}

	w.register(cfg)
	for _, prefix := range []string{"galaxy.tasks.dispatch.", "galaxy.task.dispatch."} {
		durable := "worker-" + cfg.WorkerID
		if prefix == "galaxy.task.dispatch." {
			durable += "-canonical"
		}
		if err := nc.Subscribe(prefix+cfg.WorkerID, durable, func(data []byte) { w.take(ctx, data) }); err != nil {
			log.Fatalf("[Worker] %v", err)
		}
	}
	log.Println("[Worker] waiting for jobs")

	stats := func() (int, int, int) {
		return int(atomic.LoadInt32(&w.active)), int(atomic.LoadInt64(&w.completed)), int(atomic.LoadInt64(&w.failed))
	}
	go heartbeat.NewEmitter(nc, cfg.WorkerID, cfg.HeartbeatSec, cfg.MaxConcurrent, stats).Run(ctx)
	go serveHealth(cfg, nc, w)

	stop := make(chan os.Signal, 1)
	signal.Notify(stop, syscall.SIGINT, syscall.SIGTERM)
	<-stop
	log.Println("[Worker] shutting down")
	if err := w.publish("galaxy.workers.shutdown", Shutdown{
		WorkerID: cfg.WorkerID, Reason: "stopped", ShutdownAt: executor.NowTimestamp(),
	}); err != nil {
		log.Printf("[Worker] could not say goodbye: %v", err)
	}
	cancel()
	_ = nc.Drain()
}

func serveHealth(cfg *config.Config, nc *natsclient.Client, w *Worker) {
	mux := http.NewServeMux()
	mux.HandleFunc("/health", func(rw http.ResponseWriter, _ *http.Request) {
		rw.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(rw).Encode(map[string]interface{}{
			"status": "ok", "worker_id": cfg.WorkerID, "nats_connected": nc.IsConnected(),
			"sandbox": w.sandbox != nil, "active_tasks": atomic.LoadInt32(&w.active),
			"completed_total": atomic.LoadInt64(&w.completed), "failed_total": atomic.LoadInt64(&w.failed),
		})
	})
	if err := http.ListenAndServe(fmt.Sprintf("127.0.0.1:%d", cfg.HealthPort), mux); err != nil {
		log.Printf("[Worker] health endpoint: %v", err)
	}
}
