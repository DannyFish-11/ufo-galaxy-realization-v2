// Package executor runs code for the Galaxy edge worker inside a throw-away Docker container.
//
// The flags are the same ones the agent carrier uses (device_client/executors/carrier.py): no network,
// capped memory / CPU / processes, read-only root, unprivileged user, removed when it ends.
package executor

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"log"
	"os/exec"
	"strconv"
	"strings"
	"time"

	"github.com/google/uuid"
)

const (
	maxOutput     = 1 << 20
	defaultLimit  = 60 * time.Second
	maxLimit      = 600 * time.Second
	defaultMemory = 512
	// Starting the container is not part of the program's own time limit.
	startupSlack = 60 * time.Second
	killedExit   = 137
)

type language struct {
	image string
	run   []string
}

// languages maps a language to the image it runs in and the command that takes the source as last argument.
var languages = map[string]language{
	"python":     {"python:3.11-slim", []string{"python", "-c"}},
	"sh":         {"python:3.11-slim", []string{"sh", "-c"}},
	"javascript": {"node:20-slim", []string{"node", "-e"}},
}

var aliases = map[string]string{"py": "python", "bash": "sh", "shell": "sh", "js": "javascript", "": "python"}

// DefaultImage is fetched when the worker starts, so the first job does not wait for a download.
const DefaultImage = "python:3.11-slim"

// CodePayload is one piece of code to run.
type CodePayload struct {
	Language string            `json:"language"`
	Source   string            `json:"source"`
	EnvVars  map[string]string `json:"env_vars"`
}

// Limits caps one run.
type Limits struct {
	Timeout       time.Duration
	MemoryLimitMB int64
}

// ExecResult holds the execution outcome.
type ExecResult struct {
	Stdout     string `json:"stdout"`
	Stderr     string `json:"stderr"`
	ExitCode   int    `json:"exit_code"`
	DurationMS int64  `json:"duration_ms"`
	TimedOut   bool   `json:"timed_out"`
}

// Sandbox runs code through the docker command line.
type Sandbox struct{ docker string }

// NewSandbox checks that Docker is there and answering.
func NewSandbox() (*Sandbox, error) {
	path, err := exec.LookPath("docker")
	if err != nil {
		return nil, errors.New("docker is not installed")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	if out, err := exec.CommandContext(ctx, path, "info", "--format", "{{.ServerVersion}}").CombinedOutput(); err != nil {
		return nil, fmt.Errorf("docker is not running: %s", strings.TrimSpace(string(out)))
	}
	return &Sandbox{docker: path}, nil
}

// Prepare fetches the default image.
func (s *Sandbox) Prepare(ctx context.Context) {
	if exec.CommandContext(ctx, s.docker, "image", "inspect", DefaultImage).Run() == nil {
		return
	}
	if out, err := exec.CommandContext(ctx, s.docker, "pull", "-q", DefaultImage).CombinedOutput(); err != nil {
		log.Printf("[Sandbox] could not fetch %s yet: %s", DefaultImage, strings.TrimSpace(string(out)))
	}
}

// Execute runs the code and returns what it printed and how it ended.
func (s *Sandbox) Execute(ctx context.Context, code CodePayload, limits Limits) (*ExecResult, error) {
	name := strings.ToLower(strings.TrimSpace(code.Language))
	if a, ok := aliases[name]; ok {
		name = a
	}
	lang, ok := languages[name]
	if !ok {
		return nil, fmt.Errorf("unsupported language %q (python / sh / javascript)", code.Language)
	}
	if strings.TrimSpace(code.Source) == "" {
		return nil, errors.New("no code to run")
	}
	timeout := limits.Timeout
	if timeout <= 0 {
		timeout = defaultLimit
	}
	if timeout > maxLimit {
		timeout = maxLimit
	}
	memory := limits.MemoryLimitMB
	if memory <= 0 {
		memory = defaultMemory
	}
	container := "galaxy-worker-" + uuid.NewString()[:12]
	seconds := strconv.Itoa(int((timeout + time.Second - 1) / time.Second))
	args := []string{
		"run", "--rm", "--name", container,
		"--network", "none", "--memory", fmt.Sprintf("%dm", memory), "--cpus", "1", "--pids-limit", "128",
		"--read-only", "--tmpfs", "/tmp:rw,size=64m", "--user", "65534:65534", "--cap-drop", "ALL",
		"--security-opt", "no-new-privileges",
	}
	for k, v := range code.EnvVars {
		args = append(args, "--env", k+"="+v)
	}
	args = append(args, lang.image, "timeout", "-s", "KILL", seconds)
	args = append(append(args, lang.run...), code.Source)

	runCtx, cancel := context.WithTimeout(ctx, timeout+startupSlack)
	defer cancel()
	cmd := exec.CommandContext(runCtx, s.docker, args...)
	var stdout, stderr bytes.Buffer
	cmd.Stdout, cmd.Stderr = &stdout, &stderr
	start := time.Now()
	err := cmd.Run()
	result := &ExecResult{
		Stdout: tail(stdout.String()), Stderr: tail(stderr.String()), DurationMS: time.Since(start).Milliseconds(),
	}
	if runCtx.Err() != nil {
		// The program's own limit is enforced inside the container; getting here means Docker itself is stuck.
		clean, stop := context.WithTimeout(context.Background(), 30*time.Second)
		defer stop()
		_ = exec.CommandContext(clean, s.docker, "rm", "-f", container).Run()
		result.TimedOut, result.ExitCode = true, killedExit
		return result, nil
	}
	var exit *exec.ExitError
	if errors.As(err, &exit) {
		result.ExitCode = exit.ExitCode()
	} else if err != nil {
		return nil, fmt.Errorf("docker run: %w", err)
	}
	if result.ExitCode == 125 { // docker itself refused to start the container
		return nil, fmt.Errorf("docker run: %s", strings.TrimSpace(result.Stderr))
	}
	result.TimedOut = result.ExitCode == killedExit && time.Since(start) >= timeout
	return result, nil
}

func tail(s string) string {
	if len(s) > maxOutput {
		return s[len(s)-maxOutput:]
	}
	return s
}
