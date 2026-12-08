package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	"github.com/actions/scaleset"
	"golang.org/x/sys/unix"
)

func main() {
	if err := run(); err != nil {
		emit("error", map[string]any{"error": err.Error()})
		os.Exit(1)
	}
}

func emit(event string, data map[string]any) {
	data["event"] = event
	data["timestamp"] = time.Now().UTC().Format(time.RFC3339Nano)
	var tick unix.Timespec
	if err := unix.ClockGettime(unix.CLOCK_MONOTONIC, &tick); err != nil {
		panic(err)
	}
	data["monotonic_ns"] = tick.Nano()
	line, err := json.Marshal(data)
	if err != nil {
		panic(err)
	}
	if token := os.Getenv("GH_TOKEN"); token != "" {
		line = redact(line, token)
	}
	line = append(line, '\n')
	if _, err := os.Stdout.Write(line); err != nil {
		panic(err)
	}
}

func run() error {
	if len(os.Args) < 2 {
		return fmt.Errorf("missing command")
	}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	httpClient := newCapture(os.Args[1], "")
	transport := httpClient.Transport.(*capture)
	client, err := scaleset.NewClientWithPersonalAccessToken(scaleset.NewClientWithPersonalAccessTokenConfig{
		GitHubConfigURL:     "https://github.com/cbartz/gh-runner-test",
		PersonalAccessToken: os.Getenv("GH_TOKEN"),
	}, scaleset.WithHTTPClient(httpClient), scaleset.WithLogger(slog.New(slog.NewTextHandler(io.Discard, nil))))
	if err != nil {
		return err
	}
	group, err := client.GetRunnerGroupByName(ctx, scaleset.DefaultRunnerGroup)
	if err != nil {
		return err
	}
	if os.Args[1] == "list" {
		sets, err := client.ListRunnerScaleSets(ctx, group.ID)
		if err != nil {
			return err
		}
		var selected []scaleset.RunnerScaleSet
		for _, set := range sets {
			if len(os.Args) == 2 || strings.HasPrefix(set.Name, os.Args[2]) {
				selected = append(selected, set)
			}
		}
		emit("listed", map[string]any{"sets": selected, "total": len(sets)})
		return nil
	}
	if len(os.Args) < 3 || !experimentName(os.Args[2]) {
		return fmt.Errorf("expected an experiment-prefixed scale set name")
	}
	transport.setName = os.Args[2]
	if os.Args[1] != "recon" {
		return command(ctx, client, group.ID, os.Args[1], os.Args[2], os.Args[3:], transport)
	}
	name := os.Args[2]
	set, err := client.CreateRunnerScaleSet(ctx, &scaleset.RunnerScaleSet{Name: name, RunnerGroupID: group.ID})
	if err != nil {
		return err
	}
	emit("created", map[string]any{"set": set})
	sets, listErr := client.ListRunnerScaleSets(ctx, group.ID)
	if listErr == nil {
		found := false
		for _, item := range sets {
			found = found || item.ID == set.ID
		}
		emit("listed", map[string]any{"name": name, "found": found, "groupID": group.ID})
		if !found {
			listErr = fmt.Errorf("created scale set missing from list")
		}
	}
	if err := client.DeleteRunnerScaleSet(ctx, set.ID); err != nil {
		return err
	}
	emit("deleted", map[string]any{"name": name, "id": set.ID})
	if listErr != nil {
		return listErr
	}
	sets, err = client.ListRunnerScaleSets(ctx, group.ID)
	if err != nil {
		return err
	}
	for _, item := range sets {
		if item.ID == set.ID {
			return fmt.Errorf("deleted scale set remains in list")
		}
	}
	emit("verified_absent", map[string]any{"name": name})
	return nil
}

func experimentName(name string) bool {
	return (strings.HasPrefix(name, "grt-") || strings.HasPrefix(name, "grt2-") || strings.HasPrefix(name, "grt3-") || strings.HasPrefix(name, "grt4-")) && strings.HasPrefix(name, os.Getenv("GRT_PREFIX"))
}
