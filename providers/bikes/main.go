package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"regexp"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/redis/go-redis/v9"
)

const defaultRedisURL = "redis://127.0.0.1:6379/0"

var redisURLPattern = regexp.MustCompile(`^redis://(:(?P<password>.+)@)?(?P<addr>.+:\d{1,5})(/(?P<db>\d+))?$`)

func redisOptions(getenv func(string) string) (*redis.Options, error) {
	redisURL := getenv("REDIS_URL")
	if redisURL == "" {
		redisURL = defaultRedisURL
	}
	match := redisURLPattern.FindStringSubmatch(redisURL)
	if match == nil {
		return nil, errors.New("REDIS_URL is not a redis://[:password@]host:port[/db] URL")
	}
	opts := &redis.Options{
		Addr:     match[redisURLPattern.SubexpIndex("addr")],
		Password: match[redisURLPattern.SubexpIndex("password")],
	}
	if password := getenv("REDIS_PASSWORD"); password != "" {
		opts.Password = password
	}
	if db := match[redisURLPattern.SubexpIndex("db")]; db != "" {
		n, err := strconv.Atoi(db)
		if err != nil {
			return nil, fmt.Errorf("database in REDIS_URL: %w", err)
		}
		opts.DB = n
	}
	return opts, nil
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

	p := newProvider(rdb, &http.Client{Timeout: 30 * time.Second}, defaultSystems(os.Getenv("TFL_APP_KEY")), logger)
	changed := make(chan struct{}, 1)
	go listen(ctx, rdb, changed)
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
