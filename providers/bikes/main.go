package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"os"
	"os/signal"
	"strings"
	"syscall"

	"github.com/redis/go-redis/v9"
)

const defaultRedisURL = "redis://127.0.0.1:6379/0"

func redisOptions(getenv func(string) string) (*redis.Options, error) {
	redisURL := getenv("REDIS_URL")
	if redisURL == "" {
		redisURL = defaultRedisURL
	}
	opts, err := redis.ParseURL(redisURL)
	if err != nil {
		// ParseURL's errors can quote the URL, password and all.
		return nil, errors.New("REDIS_URL is not a redis:// URL")
	}
	if password := getenv("REDIS_PASSWORD"); password != "" {
		opts.Password = password
	}
	return opts, nil
}

// tflAppKey is TFL_APP_KEY, which without one TfL answers, but limits harder.
func tflAppKey(getenv func(string) string, logger *slog.Logger) string {
	key := strings.TrimSpace(getenv("TFL_APP_KEY"))
	if key == "" {
		logger.Warn("TFL_APP_KEY isn't set: TfL is asked without an app key, which it limits harder")
	}
	return key
}

func newLogger(w io.Writer) *slog.Logger {
	return slog.New(slog.NewJSONHandler(w, &slog.HandlerOptions{ReplaceAttr: victoriaLogsFields}))
}

func victoriaLogsFields(groups []string, a slog.Attr) slog.Attr {
	if len(groups) > 0 {
		return a
	}
	switch a.Key {
	case slog.TimeKey:
		return slog.Attr{}
	case slog.MessageKey:
		a.Key = "_msg"
	case slog.LevelKey:
		a.Value = slog.StringValue(strings.ToLower(a.Value.String()))
	}
	return a
}

// redisLogger puts go-redis's own messages in the log as JSON lines like the rest.
type redisLogger struct {
	logger *slog.Logger
}

func (l redisLogger) Printf(ctx context.Context, format string, v ...any) {
	l.logger.WarnContext(ctx, fmt.Sprintf(format, v...), "logger", "go-redis")
}

func run(ctx context.Context, logger *slog.Logger) error {
	opts, err := redisOptions(os.Getenv)
	if err != nil {
		return err
	}
	redis.SetLogger(redisLogger{logger: logger})
	rdb := redis.NewClient(opts)
	defer func() { _ = rdb.Close() }()

	p := newProvider(rdb, newHTTPClient(publicOnly), defaultSystems(tflAppKey(os.Getenv, logger)), logger)
	p.states = statesTo(ctx, os.Getenv, logger)
	changed := make(chan struct{}, 1)
	go listen(ctx, rdb, changed, logger)
	logger.Info("Starting the bikes provider", "systems", len(p.systems))
	p.run(ctx, changed)
	logger.Info("Stopped the bikes provider")
	return nil
}

func main() {
	logger := newLogger(os.Stderr)
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	err := run(ctx, logger)
	stop()
	if err != nil {
		logger.Error("The bikes provider stopped", "error", err.Error())
		os.Exit(1)
	}
}
