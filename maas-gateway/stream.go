package main

import (
	"bufio"
	"bytes"
	"encoding/json"
	"io"
	"net/http"
)

type streamOutcome struct {
	usage        *tokenUsage
	started      bool
	aborted      bool
	clientClosed bool
}

func isEmptyChoices(raw json.RawMessage) bool {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || bytes.Equal(trimmed, []byte("null")) {
		return true
	}
	var choices []json.RawMessage
	return json.Unmarshal(trimmed, &choices) == nil && len(choices) == 0
}

func hasContentDelta(raw json.RawMessage) bool {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || bytes.Equal(trimmed, []byte("null")) {
		return false
	}
	var choices []struct {
		Delta struct {
			Content          string            `json:"content"`
			ReasoningContent string            `json:"reasoning_content"`
			ToolCalls        []json.RawMessage `json:"tool_calls"`
		} `json:"delta"`
	}
	if err := json.Unmarshal(trimmed, &choices); err != nil {
		return false
	}
	for _, ch := range choices {
		if ch.Delta.Content != "" || ch.Delta.ReasoningContent != "" || len(ch.Delta.ToolCalls) > 0 {
			return true
		}
	}
	return false
}

// Dispatch complete SSE events. Transport reads can end in the middle of a tool
// argument or a UTF-8 sequence. Only an upstream [DONE] completes the stream.
// Upstream usage is always captured for TPM settlement, while downstream only
// receives usage chunks when includeUsage is true.
func relayStream(
	w http.ResponseWriter,
	upstream io.Reader,
	alias string,
	includeUsage bool,
	onDone func(*tokenUsage),
) (streamOutcome, *upstreamFailure) {
	return relayStreamWithHooks(w, upstream, alias, includeUsage, nil, onDone)
}

func relayStreamWithHooks(
	w http.ResponseWriter,
	upstream io.Reader,
	alias string,
	includeUsage bool,
	onFirstContent func(),
	onDone func(*tokenUsage),
) (streamOutcome, *upstreamFailure) {
	scan := bufio.NewScanner(upstream)
	scan.Buffer(make([]byte, 4096), maxResponse)
	controller := http.NewResponseController(w)
	var outcome streamOutcome
	invalid := false
	firstContentReported := false
	var data bytes.Buffer
	for scan.Scan() {
		line := scan.Bytes()
		if len(line) > 0 {
			field, value, _ := bytes.Cut(line, []byte(":"))
			if bytes.Equal(field, []byte("data")) {
				value = bytes.TrimPrefix(value, []byte(" "))
				if data.Len()+len(value)+1 > maxResponse {
					invalid = true
					break
				}
				data.Write(value)
				data.WriteByte('\n')
			}
			continue
		}
		if data.Len() == 0 {
			continue
		}
		payload := bytes.TrimSuffix(data.Bytes(), []byte("\n"))
		done := bytes.Equal(payload, []byte("[DONE]"))
		contentChunk := false
		if done {
			if onDone != nil {
				onDone(outcome.usage)
			}
		} else {
			var msg object
			if err := json.Unmarshal(payload, &msg); err != nil || msg == nil {
				invalid = true
				break
			}
			rawUsage, hasUsage := msg["usage"]
			nonNullUsage := hasUsage && len(bytes.TrimSpace(rawUsage)) > 0 && !bytes.Equal(bytes.TrimSpace(rawUsage), []byte("null"))
			if nonNullUsage {
				if parsed, ok := parseUsage(rawUsage); ok {
					outcome.usage = parsed
				}
			}
			if !firstContentReported && hasContentDelta(msg["choices"]) {
				contentChunk = true
			}
			if !includeUsage && nonNullUsage {
				if isEmptyChoices(msg["choices"]) {
					data.Reset()
					continue
				}
				delete(msg, "usage")
			}
			msg["model"], _ = json.Marshal(alias)
			var err error
			payload, err = json.Marshal(msg)
			if err != nil {
				invalid = true
				break
			}
		}
		if !outcome.started {
			w.Header().Set("Content-Type", "text/event-stream")
			w.Header().Set("X-Accel-Buffering", "no")
			outcome.started = true
		}
		if _, err := w.Write(append(append([]byte("data: "), payload...), '\n', '\n')); err != nil {
			outcome.clientClosed = true
			return outcome, nil
		}
		if err := controller.Flush(); err != nil {
			outcome.clientClosed = true
			return outcome, nil
		}
		if contentChunk && !firstContentReported {
			firstContentReported = true
			if onFirstContent != nil {
				onFirstContent()
			}
		}
		if done {
			return outcome, nil
		}
		data.Reset()
	}
	if outcome.started {
		outcome.aborted = true
		return outcome, nil
	}
	return outcome, &upstreamFailure{
		status:      502,
		code:        "incomplete_upstream_stream",
		retry:       !invalid && (scan.Err() == nil || retryableConnection(scan.Err())),
		unhealthy:   true,
		retryReason: "incomplete_upstream_stream",
	}
}
