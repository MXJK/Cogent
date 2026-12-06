package main

import (
	"context"
	"encoding/json"
	"errors"
	"strconv"
	"time"
	"unicode/utf8"
)

type tenantLimits struct {
	RPM         int
	TPM         int
	Concurrency int
}

type admissionRequest struct {
	Tenant         string
	RequestID      string
	Limits         tenantLimits
	ReservedTokens int
}

type admissionDecision struct {
	Allowed      bool
	Reason       string
	RetryAfterMs int64
	CurrentRPM   int64
	CurrentTPM   int64
	CurrentConc  int64
}

type tokenUsage struct {
	PromptTokens     int
	CompletionTokens int
	TotalTokens      int
}

type admitter interface {
	admit(ctx context.Context, req admissionRequest) (admissionDecision, error)
	renew(ctx context.Context, tenant, requestID string) error
	settle(ctx context.Context, tenant, requestID string, usage *tokenUsage) error
	leaseTTL() time.Duration
}

const (
	defaultAdmissionWindow  = 60 * time.Second
	defaultLeaseTTL         = 15 * time.Second
	defaultMaxOutputReserve = 1024
)

var (
	errAdmissionUnavailable = errors.New("redis admission unavailable")

	admitLua = newLuaScript(`
local req_key = KEYS[1]
local tok_key = KEYS[2]
local sum_key = KEYS[3]
local conc_key = KEYS[4]

local req_id = ARGV[1]
local rpm_limit = tonumber(ARGV[2])
local tpm_limit = tonumber(ARGV[3])
local conc_limit = tonumber(ARGV[4])
local reserved = tonumber(ARGV[5])
local window_ms = tonumber(ARGV[6])
local lease_ms = tonumber(ARGV[7])

local t = redis.call('TIME')
local now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local cutoff = now_ms - window_ms

local expired = redis.call('ZRANGEBYSCORE', req_key, '-inf', cutoff)
if #expired > 0 then
    local sub = 0
    for i = 1, #expired do
        local v = tonumber(redis.call('HGET', tok_key, expired[i])) or 0
        sub = sub + v
        redis.call('HDEL', tok_key, expired[i])
    end
    redis.call('ZREMRANGEBYSCORE', req_key, '-inf', cutoff)
    local cur = (tonumber(redis.call('GET', sum_key)) or 0) - sub
    if cur < 0 then cur = 0 end
    if redis.call('ZCARD', req_key) == 0 then
        redis.call('DEL', sum_key, tok_key)
    else
        redis.call('SET', sum_key, cur, 'PX', window_ms * 2)
    end
end

redis.call('ZREMRANGEBYSCORE', conc_key, '-inf', now_ms)

local cur_rpm = redis.call('ZCARD', req_key)
local cur_tpm = tonumber(redis.call('GET', sum_key)) or 0
if cur_rpm == 0 then
    cur_tpm = 0
end
local cur_conc = redis.call('ZCARD', conc_key)

if conc_limit > 0 and cur_conc + 1 > conc_limit then
    local retry = 1000
    local earliest = redis.call('ZRANGE', conc_key, 0, 0, 'WITHSCORES')
    if #earliest >= 2 then
        local wait = tonumber(earliest[2]) - now_ms
        if wait > retry then retry = wait end
    end
    return {0, 'concurrency_limit_exceeded', retry, cur_rpm, cur_tpm, cur_conc}
end

if rpm_limit > 0 and cur_rpm + 1 > rpm_limit then
    local retry = 1000
    local oldest = redis.call('ZRANGE', req_key, 0, 0, 'WITHSCORES')
    if #oldest >= 2 then
        local wait = tonumber(oldest[2]) + window_ms - now_ms
        if wait > retry then retry = wait end
    end
    return {0, 'rpm_limit_exceeded', retry, cur_rpm, cur_tpm, cur_conc}
end

if tpm_limit > 0 and cur_tpm + reserved > tpm_limit then
    local retry = 1000
    local oldest = redis.call('ZRANGE', req_key, 0, 0, 'WITHSCORES')
    if #oldest >= 2 then
        local wait = tonumber(oldest[2]) + window_ms - now_ms
        if wait > retry then retry = wait end
    end
    return {0, 'tpm_limit_exceeded', retry, cur_rpm, cur_tpm, cur_conc}
end

redis.call('ZADD', req_key, now_ms, req_id)
redis.call('PEXPIRE', req_key, window_ms * 2)
redis.call('HSET', tok_key, req_id, reserved)
redis.call('PEXPIRE', tok_key, window_ms * 2)
local new_tpm = cur_tpm + reserved
redis.call('SET', sum_key, new_tpm, 'PX', window_ms * 2)
redis.call('ZADD', conc_key, now_ms + lease_ms, req_id)
redis.call('PEXPIRE', conc_key, math.max(lease_ms * 2, 60000))

return {1, 'ok', 0, cur_rpm + 1, new_tpm, cur_conc + 1}
`)

	renewLua = newLuaScript(`
local conc_key = KEYS[1]
local req_id = ARGV[1]
local lease_ms = tonumber(ARGV[2])

local t = redis.call('TIME')
local now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)

if redis.call('ZSCORE', conc_key, req_id) then
    redis.call('ZADD', conc_key, now_ms + lease_ms, req_id)
    redis.call('PEXPIRE', conc_key, math.max(lease_ms * 2, 60000))
    return 1
end
return 0
`)

	settleLua = newLuaScript(`
local req_key = KEYS[1]
local tok_key = KEYS[2]
local sum_key = KEYS[3]
local conc_key = KEYS[4]

local req_id = ARGV[1]
local has_actual = tonumber(ARGV[2])
local actual = tonumber(ARGV[3])
local window_ms = tonumber(ARGV[4])

redis.call('ZREM', conc_key, req_id)

if has_actual == 1 then
    local prev = redis.call('HGET', tok_key, req_id)
    if prev then
        local prev_num = tonumber(prev) or 0
        if actual < 0 then actual = 0 end
        redis.call('HSET', tok_key, req_id, actual)
        local cur = (tonumber(redis.call('GET', sum_key)) or 0) - prev_num + actual
        if cur < 0 then cur = 0 end
        redis.call('SET', sum_key, cur, 'PX', window_ms * 2)
    end
end
return 1
`)
)

type redisAdmitter struct {
	client *redisClient
	window time.Duration
	lease  time.Duration
}

func newRedisAdmitter(client *redisClient, window, lease time.Duration) *redisAdmitter {
	if window <= 0 {
		window = defaultAdmissionWindow
	}
	if lease <= 0 {
		lease = defaultLeaseTTL
	}
	return &redisAdmitter{client: client, window: window, lease: lease}
}

func (a *redisAdmitter) leaseTTL() time.Duration {
	return a.lease
}

func tenantKeys(tenant string) []string {
	prefix := "maas:q:{" + tenant + "}:"
	return []string{prefix + "req", prefix + "tok", prefix + "sum", prefix + "conc"}
}

func (a *redisAdmitter) admit(ctx context.Context, req admissionRequest) (admissionDecision, error) {
	if a == nil || a.client == nil {
		return admissionDecision{}, errAdmissionUnavailable
	}
	reply, err := a.client.eval(
		ctx,
		admitLua,
		tenantKeys(req.Tenant),
		req.RequestID,
		strconv.Itoa(req.Limits.RPM),
		strconv.Itoa(req.Limits.TPM),
		strconv.Itoa(req.Limits.Concurrency),
		strconv.Itoa(req.ReservedTokens),
		strconv.FormatInt(a.window.Milliseconds(), 10),
		strconv.FormatInt(a.lease.Milliseconds(), 10),
	)
	if err != nil {
		return admissionDecision{}, err
	}
	items, ok := reply.([]any)
	if !ok || len(items) < 6 {
		return admissionDecision{}, errors.New("unexpected redis admission reply")
	}
	allowed, ok1 := items[0].(int64)
	reason, ok2 := items[1].(string)
	retryMs, ok3 := items[2].(int64)
	curRPM, ok4 := items[3].(int64)
	curTPM, ok5 := items[4].(int64)
	curConc, ok6 := items[5].(int64)
	if !ok1 || !ok2 || !ok3 || !ok4 || !ok5 || !ok6 {
		return admissionDecision{}, errors.New("malformed redis admission tuple")
	}
	return admissionDecision{
		Allowed:      allowed == 1,
		Reason:       reason,
		RetryAfterMs: retryMs,
		CurrentRPM:   curRPM,
		CurrentTPM:   curTPM,
		CurrentConc:  curConc,
	}, nil
}

func (a *redisAdmitter) renew(ctx context.Context, tenant, requestID string) error {
	if a == nil || a.client == nil {
		return errAdmissionUnavailable
	}
	_, err := a.client.eval(
		ctx,
		renewLua,
		[]string{tenantKeys(tenant)[3]},
		requestID,
		strconv.FormatInt(a.lease.Milliseconds(), 10),
	)
	return err
}

func (a *redisAdmitter) settle(ctx context.Context, tenant, requestID string, usage *tokenUsage) error {
	if a == nil || a.client == nil {
		return errAdmissionUnavailable
	}
	hasActual := "0"
	actual := "0"
	if usage != nil {
		hasActual = "1"
		actual = strconv.Itoa(usage.TotalTokens)
	}
	_, err := a.client.eval(
		ctx,
		settleLua,
		tenantKeys(tenant),
		requestID,
		hasActual,
		actual,
		strconv.FormatInt(a.window.Milliseconds(), 10),
	)
	return err
}

func estimateTextTokens(text string) int {
	if text == "" {
		return 0
	}
	ascii := 0
	nonASCII := 0
	for i := 0; i < len(text); {
		r, size := utf8.DecodeRuneInString(text[i:])
		if r < 128 {
			ascii++
		} else {
			nonASCII++
		}
		i += size
	}
	est := (ascii+3)/4 + nonASCII
	if est < 1 {
		return 1
	}
	return est
}

// Estimate input tokens deterministically without contacting an upstream model.
func estimateInputTokens(messages []json.RawMessage, tools json.RawMessage) int {
	total := 2 + 4*len(messages)
	for _, msg := range messages {
		total += estimateTextTokens(string(msg))
	}
	if len(tools) > 0 && string(tools) != "null" {
		total += estimateTextTokens(string(tools))
	}
	if total < 1 {
		return 1
	}
	return total
}

func parseUsage(raw json.RawMessage) (*tokenUsage, bool) {
	if len(raw) == 0 || string(raw) == "null" {
		return nil, false
	}
	var parsed struct {
		PromptTokens     *int `json:"prompt_tokens"`
		CompletionTokens *int `json:"completion_tokens"`
		TotalTokens      *int `json:"total_tokens"`
	}
	if err := json.Unmarshal(raw, &parsed); err != nil {
		return nil, false
	}
	if parsed.TotalTokens == nil && (parsed.PromptTokens == nil || parsed.CompletionTokens == nil) {
		return nil, false
	}
	prompt, completion := 0, 0
	if parsed.PromptTokens != nil {
		if *parsed.PromptTokens < 0 {
			return nil, false
		}
		prompt = *parsed.PromptTokens
	}
	if parsed.CompletionTokens != nil {
		if *parsed.CompletionTokens < 0 {
			return nil, false
		}
		completion = *parsed.CompletionTokens
	}
	total := prompt + completion
	if parsed.TotalTokens != nil {
		if *parsed.TotalTokens < 0 {
			return nil, false
		}
		total = *parsed.TotalTokens
	}
	return &tokenUsage{
		PromptTokens:     prompt,
		CompletionTokens: completion,
		TotalTokens:      total,
	}, true
}
