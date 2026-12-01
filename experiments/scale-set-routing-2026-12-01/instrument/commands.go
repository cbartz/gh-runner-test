package main

import (
	"bufio"
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/actions/scaleset"
)

func command(ctx context.Context, client *scaleset.Client, groupID int, cmd, name string, args []string, transport *capture) error {
	fields := map[string]any{"scaleSet": name}
	if cmd == "create-scaleset" {
		set := &scaleset.RunnerScaleSet{Name: name, RunnerGroupID: groupID, RunnerSetting: scaleset.RunnerSetting{DisableUpdate: true}}
		for _, label := range args {
			set.Labels = append(set.Labels, scaleset.Label{Name: label})
		}
		created, err := client.CreateRunnerScaleSet(ctx, set)
		if err != nil {
			return err
		}
		fields["set"] = created
		emit("created", fields)
		return nil
	}
	set, err := client.GetRunnerScaleSet(ctx, groupID, name)
	if err != nil {
		return err
	}
	fields["scaleSetID"] = set.ID
	switch cmd {
	case "delete":
		if err := client.DeleteRunnerScaleSet(ctx, set.ID); err != nil {
			return err
		}
		emit("deleted", fields)
	case "status":
		_, err = client.GetRunnerScaleSetByID(ctx, set.ID)
		return err
	case "status-loop":
		for ctx.Err() == nil {
			if _, err := client.GetRunnerScaleSetByID(ctx, set.ID); err != nil && ctx.Err() == nil {
				emit("status_error", map[string]any{"scaleSet": name, "error": err.Error()})
			}
			select {
			case <-ctx.Done():
			case <-time.After(7 * time.Second):
			}
		}
	case "disable":
		value := false
		transport.patch = &value
		_, patchErr := client.UpdateRunnerScaleSet(ctx, set.ID, &scaleset.RunnerScaleSet{})
		transport.patch = nil
		_, err := client.GetRunnerScaleSetByID(ctx, set.ID)
		if patchErr != nil {
			fields["patchError"] = patchErr.Error()
		}
		if patchErr != nil && len(args) > 0 {
			pid, err := strconv.Atoi(args[0])
			if err != nil || pid <= 1 {
				return fmt.Errorf("invalid session PID")
			}
			if err := syscall.Kill(pid, syscall.SIGTERM); err != nil {
				return err
			}
			fields["mechanism"] = "session_close_requested"
			emit("disable", fields)
			return nil
		}
		fields["mechanism"] = "patch_attempt"
		emit("disable", fields)
		return errors.Join(patchErr, err)
	case "session", "acquire":
		return session(ctx, client, set, cmd, args)
	case "spawn-runner":
		if len(args) != 2 || !strings.HasPrefix(args[0], os.Getenv("GRT_PREFIX")) {
			return fmt.Errorf("expected <experiment runner name> <prepared runner directory>")
		}
		return spawn(ctx, client, set, args[0], args[1])
	case "remove-runner":
		if len(args) != 1 || !experimentName(args[0]) {
			return fmt.Errorf("expected experiment runner name")
		}
		runner, err := client.GetRunnerByName(ctx, args[0])
		if err != nil {
			return err
		}
		if runner.RunnerScaleSetID != set.ID {
			return fmt.Errorf("runner belongs to scale set %d", runner.RunnerScaleSetID)
		}
		if err := client.RemoveRunner(ctx, int64(runner.ID)); err != nil {
			return err
		}
		fields["runnerName"] = args[0]
		fields["runnerID"] = runner.ID
		emit("runner_removed", fields)
	default:
		return fmt.Errorf("unknown command %s", cmd)
	}
	return nil
}

func session(ctx context.Context, client *scaleset.Client, set *scaleset.RunnerScaleSet, cmd string, args []string) (err error) {
	capacity := 8
	capacityFile := ""
	if cmd == "session" {
		flags := flag.NewFlagSet("session", flag.ContinueOnError)
		flags.SetOutput(io.Discard)
		flags.IntVar(&capacity, "capacity", 8, "initial advertised capacity (0 to MaxInt32)")
		flags.StringVar(&capacityFile, "capacity-file", "", "reread the advertised capacity before each poll")
		if err := flags.Parse(args); err != nil {
			return err
		}
		if capacity < 0 || capacity > math.MaxInt32 {
			return fmt.Errorf("capacity must be between 0 and MaxInt32")
		}
		args = flags.Args()
	}
	fields := map[string]any{"scaleSet": set.Name, "scaleSetID": set.ID, "pid": os.Getpid()}
	listener, err := client.MessageSessionClient(ctx, set.ID, set.Name)
	if err != nil {
		return err
	}
	fields["sessionID"] = listener.Session().SessionID.String()
	fields["statistics"] = listener.Session().Statistics
	emit("session_created", fields)
	defer func() {
		closeCtx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
		defer cancel()
		if closeErr := listener.Close(closeCtx); closeErr != nil {
			err = errors.Join(err, closeErr)
			return
		}
		emit("session_deleted", fields)
	}()
	acquire := func(ids []int64) error {
		got, err := listener.AcquireJobs(ctx, ids)
		entry := map[string]any{"scaleSet": set.Name, "requested": ids, "acquired": got}
		if err != nil {
			entry["error"] = err.Error()
		}
		emit("acquire", entry)
		return err
	}
	if cmd == "acquire" {
		var ids []int64
		for _, value := range args {
			for _, raw := range strings.Split(value, ",") {
				id, parseErr := strconv.ParseInt(raw, 10, 64)
				if parseErr != nil {
					return parseErr
				}
				ids = append(ids, id)
			}
		}
		return acquire(ids)
	}
	lastID := 0
	for ctx.Err() == nil {
		if capacityFile != "" {
			data, err := os.ReadFile(capacityFile)
			if err != nil {
				return err
			}
			next, err := strconv.ParseInt(strings.TrimSpace(string(data)), 10, 32)
			if err != nil || next < 0 {
				return fmt.Errorf("capacity file must contain an integer between 0 and MaxInt32")
			}
			if int(next) != capacity {
				emit("capacity_changed", map[string]any{"scaleSet": set.Name, "sessionID": listener.Session().SessionID.String(), "from": capacity, "to": next, "pid": os.Getpid()})
				capacity = int(next)
			}
		}
		msg, err := listener.GetMessage(ctx, lastID, capacity)
		if ctx.Err() != nil {
			return nil
		}
		if err != nil {
			return err
		}
		if msg == nil {
			continue
		}
		if len(args) > 0 && args[0] == "acquire-available" && len(msg.JobAvailableMessages) > 0 {
			var ids []int64
			for _, job := range msg.JobAvailableMessages {
				ids = append(ids, job.RunnerRequestID)
			}
			if err := acquire(ids); err != nil {
				return err
			}
		}
		lastID = msg.MessageID
		if err := listener.DeleteMessage(ctx, lastID); err != nil {
			return err
		}
		emit("ack", map[string]any{"scaleSet": set.Name, "messageId": lastID})
	}
	return nil
}

func spawn(ctx context.Context, client *scaleset.Client, set *scaleset.RunnerScaleSet, name, dir string) error {
	jit, err := client.GenerateJitRunnerConfig(ctx, &scaleset.RunnerScaleSetJitRunnerSetting{Name: name, WorkFolder: "_work"}, set.ID)
	if err != nil {
		return err
	}
	fields := map[string]any{"scaleSet": set.Name, "runnerName": name, "runner": jit.Runner}
	emit("jit_registered", fields)
	path, err := filepath.Abs(filepath.Join(dir, "bin", "Runner.Listener"))
	if err != nil {
		return err
	}
	runner := exec.CommandContext(ctx, path, "run", "--jitconfig", jit.EncodedJITConfig)
	runner.Dir = dir
	for _, key := range []string{"HOME", "PATH", "LANG", "USER", "LOGNAME", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy"} {
		if value, ok := os.LookupEnv(key); ok {
			runner.Env = append(runner.Env, key+"="+value)
		}
	}
	runner.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	runner.Cancel = func() error { return syscall.Kill(-runner.Process.Pid, syscall.SIGTERM) }
	runner.WaitDelay = 10 * time.Second
	pipe, err := runner.StdoutPipe()
	if err != nil {
		return err
	}
	runner.Stderr = runner.Stdout
	if err := runner.Start(); err != nil {
		return err
	}
	fields["pid"] = runner.Process.Pid
	emit("runner_started", fields)
	scanner := bufio.NewScanner(pipe)
	for scanner.Scan() {
		text := strings.ReplaceAll(scanner.Text(), jit.EncodedJITConfig, "[redacted JIT config]")
		emit("runner_output", map[string]any{"scaleSet": set.Name, "runnerName": name, "line": text})
	}
	err = runner.Wait()
	if err != nil {
		fields["exit"] = err.Error()
	}
	emit("runner_exit", fields)
	if ctx.Err() != nil {
		return nil
	}
	return err
}
