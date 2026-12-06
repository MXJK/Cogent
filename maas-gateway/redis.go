package main

import (
	"bufio"
	"context"
	"crypto/sha1"
	"crypto/tls"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"net"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"time"
)

type redisError string

func (e redisError) Error() string { return string(e) }

type redisConn struct {
	net.Conn
	r      *bufio.Reader
	w      *bufio.Writer
	usedAt time.Time
}

type redisClient struct {
	addr     string
	username string
	password string
	db       int
	useTLS   bool
	server   string
	dialFn   func(context.Context) (net.Conn, error)

	mu     sync.Mutex
	closed bool
	pool   []*redisConn
}

const (
	redisMaxIdle      = 16
	redisIdleTimeout  = 30 * time.Second
	redisDefaultLimit = 3 * time.Second
)

func newRedisClient(rawURL string) (*redisClient, error) {
	if strings.TrimSpace(rawURL) == "" {
		return nil, errors.New("empty REDIS_URL")
	}
	u, err := url.Parse(rawURL)
	if err != nil {
		return nil, err
	}
	if u.Scheme != "redis" && u.Scheme != "rediss" {
		return nil, fmt.Errorf("unsupported redis scheme %q", u.Scheme)
	}
	host := u.Hostname()
	if host == "" {
		return nil, errors.New("missing redis host")
	}
	port := u.Port()
	if port == "" {
		port = "6379"
	}
	db := 0
	if trimmed := strings.TrimPrefix(u.Path, "/"); trimmed != "" {
		db, err = strconv.Atoi(trimmed)
		if err != nil || db < 0 {
			return nil, errors.New("invalid redis db")
		}
	}
	var user, pass string
	if u.User != nil {
		user = u.User.Username()
		pass, _ = u.User.Password()
	}
	return &redisClient{
		addr:     net.JoinHostPort(host, port),
		username: user,
		password: pass,
		db:       db,
		useTLS:   u.Scheme == "rediss",
		server:   host,
	}, nil
}

func (c *redisClient) close() {
	c.mu.Lock()
	c.closed = true
	conns := c.pool
	c.pool = nil
	c.mu.Unlock()
	for _, conn := range conns {
		conn.Close()
	}
}

func (c *redisClient) get(ctx context.Context) (*redisConn, error) {
	now := time.Now()
	c.mu.Lock()
	if c.closed {
		c.mu.Unlock()
		return nil, errors.New("redis client closed")
	}
	for len(c.pool) > 0 {
		last := len(c.pool) - 1
		conn := c.pool[last]
		c.pool = c.pool[:last]
		if now.Sub(conn.usedAt) <= redisIdleTimeout {
			c.mu.Unlock()
			return conn, nil
		}
		conn.Close()
	}
	c.mu.Unlock()
	return c.dial(ctx)
}

func (c *redisClient) put(conn *redisConn) {
	conn.usedAt = time.Now()
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.closed || len(c.pool) >= redisMaxIdle {
		conn.Close()
		return
	}
	c.pool = append(c.pool, conn)
}

func (c *redisClient) dial(ctx context.Context) (*redisConn, error) {
	var raw net.Conn
	var err error
	if c.dialFn != nil {
		raw, err = c.dialFn(ctx)
	} else {
		dialer := &net.Dialer{Timeout: redisDefaultLimit}
		if c.useTLS {
			raw, err = (&tls.Dialer{NetDialer: dialer, Config: &tls.Config{ServerName: c.server}}).DialContext(ctx, "tcp", c.addr)
		} else {
			raw, err = dialer.DialContext(ctx, "tcp", c.addr)
		}
	}
	if err != nil {
		return nil, err
	}
	conn := &redisConn{
		Conn:   raw,
		r:      bufio.NewReaderSize(raw, 4096),
		w:      bufio.NewWriterSize(raw, 4096),
		usedAt: time.Now(),
	}
	if c.password != "" {
		var authArgs []string
		if c.username != "" {
			authArgs = []string{"AUTH", c.username, c.password}
		} else {
			authArgs = []string{"AUTH", c.password}
		}
		if _, err := c.execOn(ctx, conn, authArgs...); err != nil {
			conn.Close()
			return nil, err
		}
	}
	if c.db > 0 {
		if _, err := c.execOn(ctx, conn, "SELECT", strconv.Itoa(c.db)); err != nil {
			conn.Close()
			return nil, err
		}
	}
	return conn, nil
}

func (c *redisClient) do(ctx context.Context, args ...string) (any, error) {
	conn, err := c.get(ctx)
	if err != nil {
		return nil, err
	}
	reply, err := c.execOn(ctx, conn, args...)
	if err != nil {
		var re redisError
		if errors.As(err, &re) {
			// Protocol-level Redis errors leave the TCP stream synchronized.
			c.put(conn)
		} else {
			conn.Close()
		}
		return nil, err
	}
	c.put(conn)
	return reply, nil
}

func (c *redisClient) execOn(ctx context.Context, conn *redisConn, args ...string) (any, error) {
	deadline, ok := ctx.Deadline()
	if !ok {
		deadline = time.Now().Add(redisDefaultLimit)
	}
	if err := conn.SetDeadline(deadline); err != nil {
		return nil, err
	}
	defer conn.SetDeadline(time.Time{})

	if err := writeRESPCommand(conn.w, args); err != nil {
		return nil, err
	}
	if err := conn.w.Flush(); err != nil {
		return nil, err
	}
	return readRESPValue(conn.r)
}

type luaScript struct {
	src string
	sha string
}

func newLuaScript(src string) luaScript {
	sum := sha1.Sum([]byte(src))
	return luaScript{src: src, sha: hex.EncodeToString(sum[:])}
}

func (c *redisClient) eval(ctx context.Context, script luaScript, keys []string, args ...string) (any, error) {
	shaCmd := make([]string, 0, 3+len(keys)+len(args))
	shaCmd = append(shaCmd, "EVALSHA", script.sha, strconv.Itoa(len(keys)))
	shaCmd = append(shaCmd, keys...)
	shaCmd = append(shaCmd, args...)
	reply, err := c.do(ctx, shaCmd...)
	var re redisError
	if err != nil && errors.As(err, &re) && strings.HasPrefix(string(re), "NOSCRIPT") {
		evalCmd := make([]string, 0, 3+len(keys)+len(args))
		evalCmd = append(evalCmd, "EVAL", script.src, strconv.Itoa(len(keys)))
		evalCmd = append(evalCmd, keys...)
		evalCmd = append(evalCmd, args...)
		return c.do(ctx, evalCmd...)
	}
	return reply, err
}

func writeRESPCommand(w *bufio.Writer, args []string) error {
	if _, err := fmt.Fprintf(w, "*%d\r\n", len(args)); err != nil {
		return err
	}
	for _, arg := range args {
		if _, err := fmt.Fprintf(w, "$%d\r\n%s\r\n", len(arg), arg); err != nil {
			return err
		}
	}
	return nil
}

func readRESPValue(r *bufio.Reader) (any, error) {
	line, err := readRESPLine(r)
	if err != nil {
		return nil, err
	}
	if len(line) == 0 {
		return nil, errors.New("empty redis response")
	}
	switch line[0] {
	case '+':
		return line[1:], nil
	case '-':
		return nil, redisError(line[1:])
	case ':':
		return strconv.ParseInt(line[1:], 10, 64)
	case '$':
		n, err := strconv.Atoi(line[1:])
		if err != nil {
			return nil, err
		}
		if n < 0 {
			return nil, nil
		}
		buf := make([]byte, n+2)
		if _, err := io.ReadFull(r, buf); err != nil {
			return nil, err
		}
		if buf[n] != '\r' || buf[n+1] != '\n' {
			return nil, errors.New("malformed redis bulk string")
		}
		return string(buf[:n]), nil
	case '*':
		n, err := strconv.Atoi(line[1:])
		if err != nil {
			return nil, err
		}
		if n < 0 {
			return nil, nil
		}
		items := make([]any, n)
		for i := range n {
			item, err := readRESPValue(r)
			if err != nil {
				return nil, err
			}
			items[i] = item
		}
		return items, nil
	default:
		return nil, fmt.Errorf("unexpected redis response prefix %q", line[0])
	}
}

func readRESPLine(r *bufio.Reader) (string, error) {
	line, err := r.ReadString('\n')
	if err != nil {
		return "", err
	}
	if len(line) < 2 || line[len(line)-2] != '\r' {
		return "", errors.New("malformed redis line")
	}
	return line[:len(line)-2], nil
}
