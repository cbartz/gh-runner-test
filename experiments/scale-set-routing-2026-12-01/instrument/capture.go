package main

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"strings"

	"github.com/actions/scaleset"
)

type capture struct {
	base    http.RoundTripper
	setName string
	command string
	patch   *bool
}

func newCapture(command, name string) *http.Client {
	return &http.Client{Transport: &capture{base: scaleset.DefaultTransport(), setName: name, command: command}}
}

func (c *capture) RoundTrip(req *http.Request) (*http.Response, error) {
	poll := req.Method == http.MethodGet && req.Header.Get(scaleset.HeaderScaleSetMaxCapacity) != ""
	if poll {
		emit("poll_request", map[string]any{"scaleSet": c.setName, "header": scaleset.HeaderScaleSetMaxCapacity, "capacity": req.Header.Get(scaleset.HeaderScaleSetMaxCapacity), "lastMessageId": req.URL.Query().Get("lastMessageId")})
	}
	setRequest := strings.Contains(req.URL.Path, "/_apis/runtime/runnerscalesets/")
	patch := c.patch != nil && req.Method == http.MethodPatch && setRequest
	if patch {
		data, _ := json.Marshal(map[string]bool{"enabled": *c.patch})
		req = req.Clone(req.Context())
		req.Body = io.NopCloser(bytes.NewReader(data))
		req.ContentLength = int64(len(data))
	}
	resp, err := c.base.RoundTrip(req)
	if err != nil {
		return nil, err
	}
	get := setRequest && req.Method == http.MethodGet && (c.command == "status" || c.command == "status-loop" || c.command == "disable")
	if !poll && !patch && !get {
		return resp, nil
	}
	data, err := io.ReadAll(resp.Body)
	resp.Body.Close()
	if err != nil {
		return nil, err
	}
	resp.Body = io.NopCloser(bytes.NewReader(data))
	entry := map[string]any{"scaleSet": c.setName, "status": resp.StatusCode, "serverDate": resp.Header.Get("Date")}
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.UseNumber()
	var payload map[string]any
	if decoder.Decode(&payload) == nil {
		if body, ok := payload["body"].(string); ok && poll {
			var items []any
			decoder := json.NewDecoder(strings.NewReader(body))
			decoder.UseNumber()
			if decoder.Decode(&items) == nil {
				payload["body"] = items
			} else {
				delete(payload, "body")
			}
		}
		entry["payload"] = scrub(payload)
	}
	switch {
	case poll:
		entry["capacity"] = req.Header.Get(scaleset.HeaderScaleSetMaxCapacity)
		entry["lastMessageId"] = req.URL.Query().Get("lastMessageId")
		emit("poll", entry)
	case patch:
		entry["requestedEnabled"] = *c.patch
		emit("patch", entry)
	case get:
		emit("set_snapshot", entry)
	}
	return resp, nil
}

func scrub(data any) any {
	switch item := data.(type) {
	case map[string]any:
		for key, value := range item {
			lower := strings.ToLower(key)
			if strings.Contains(lower, "token") || strings.Contains(lower, "secret") || strings.Contains(lower, "jitconfig") || strings.HasSuffix(lower, "url") || lower == "stacktrace" {
				delete(item, key)
			} else {
				item[key] = scrub(value)
			}
		}
	case []any:
		for i, value := range item {
			item[i] = scrub(value)
		}
	}
	return data
}
