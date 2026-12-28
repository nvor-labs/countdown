package main

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/redis/go-redis/v9"
)

func TestRedisOptions(t *testing.T) {
	tests := []struct {
		name         string
		env          map[string]string
		wantAddr     string
		wantDB       int
		wantPassword string
	}{
		{name: "defaults", env: map[string]string{}, wantAddr: "127.0.0.1:6379"},
		{
			name:     "REDIS_PASSWORD alone, as the cluster sets it",
			env:      map[string]string{"REDIS_PASSWORD": "from-env"},
			wantAddr: "127.0.0.1:6379", wantPassword: "from-env",
		},
		{
			name:     "url",
			env:      map[string]string{"REDIS_URL": "redis://redis.internal:6380/2"},
			wantAddr: "redis.internal:6380", wantDB: 2,
		},
		{
			name:     "password from the url",
			env:      map[string]string{"REDIS_URL": "redis://:from-url@127.0.0.1:6379/0"},
			wantAddr: "127.0.0.1:6379", wantPassword: "from-url",
		},
		{
			name:     "user and password from the url",
			env:      map[string]string{"REDIS_URL": "redis://countdown:from-url@redis.internal:6379/1"},
			wantAddr: "redis.internal:6379", wantDB: 1, wantPassword: "from-url",
		},
		{
			name: "REDIS_PASSWORD wins over the url's",
			env: map[string]string{
				"REDIS_URL":      "redis://:from-url@127.0.0.1:6379/0",
				"REDIS_PASSWORD": "from-env",
			},
			wantAddr: "127.0.0.1:6379", wantPassword: "from-env",
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			getenv := func(key string) string { return tt.env[key] }

			opts, err := redisOptions(getenv)
			if err != nil {
				t.Fatalf("redisOptions: %v", err)
			}
			if opts.Addr != tt.wantAddr || opts.DB != tt.wantDB || opts.Password != tt.wantPassword {
				t.Errorf("got addr %q, db %d, password %q; want %q, %d, %q",
					opts.Addr, opts.DB, opts.Password, tt.wantAddr, tt.wantDB, tt.wantPassword)
			}
		})
	}
}

func TestRedisOptionsRejectsABadURL(t *testing.T) {
	for _, url := range []string{
		"http://:hunter2@127.0.0.1:6379",
		"https://:hunter2@127.0.0.1:6379",
		"127.0.0.1:6379",
		"redis://:hunter2@127.0.0.1:port/0",
		"redis://:hunter2@127.0.0.1:6379/zero",
	} {
		t.Run(url, func(t *testing.T) {
			getenv := func(key string) string {
				if key == "REDIS_URL" {
					return url
				}
				return ""
			}

			_, err := redisOptions(getenv)

			if err == nil {
				t.Fatal("want an error")
			}
			if strings.Contains(err.Error(), "hunter2") {
				t.Errorf("the error gives away the password, and errors get logged: %v", err)
			}
		})
	}
}

func TestLoggerWritesTheFieldsVictoriaLogsReads(t *testing.T) {
	var out bytes.Buffer
	logger := newLogger(&out)

	logger.Info("Read the subscriptions", "positions", 2)
	logger.Warn("A feed failed")

	lines := strings.Split(strings.TrimSpace(out.String()), "\n")
	if len(lines) != 2 {
		t.Fatalf("want 2 lines, got %d: %q", len(lines), out.String())
	}
	var info, warn map[string]any
	if err := json.Unmarshal([]byte(lines[0]), &info); err != nil {
		t.Fatalf("not JSON: %q", lines[0])
	}
	if err := json.Unmarshal([]byte(lines[1]), &warn); err != nil {
		t.Fatalf("not JSON: %q", lines[1])
	}

	if info["_msg"] != "Read the subscriptions" || info["level"] != "info" || info["positions"] != 2.0 {
		t.Errorf("info line: %v", info)
	}
	if warn["level"] != "warn" {
		t.Errorf("want level warn, got %v", warn["level"])
	}
	for _, field := range []string{"time", "msg"} {
		if _, ok := info[field]; ok {
			t.Errorf("want no %q field: the log driver stamps the time, and VictoriaLogs reads _msg", field)
		}
	}
}

func TestTheTfLAppKeyIsTrimmedAndItsAbsenceWarned(t *testing.T) {
	var logs bytes.Buffer
	if got := tflAppKey(func(string) string { return " key\n" }, newLogger(&logs)); got != "key" {
		t.Errorf("app key %q, want %q", got, "key")
	}
	if logs.Len() != 0 {
		t.Errorf("want no warning with a key:\n%s", &logs)
	}

	if got := tflAppKey(func(string) string { return "  " }, newLogger(&logs)); got != "" {
		t.Errorf("app key %q, want none", got)
	}
	if !strings.Contains(logs.String(), "TFL_APP_KEY") || !strings.Contains(logs.String(), `"level":"warn"`) {
		t.Errorf("want a warning naming TFL_APP_KEY:\n%s", &logs)
	}
}

func TestForwardWarnsWhenTheSubscriptionCloses(t *testing.T) {
	var logs bytes.Buffer
	messages := make(chan *redis.Message, 1)
	changed := make(chan struct{}, 1)
	messages <- &redis.Message{}
	close(messages)

	forward(context.Background(), messages, changed, newLogger(&logs))

	if len(changed) != 1 {
		t.Error("want the change passed on")
	}
	if !strings.Contains(logs.String(), `"level":"warn"`) {
		t.Errorf("want a warning:\n%s", &logs)
	}
}

func TestForwardIsQuietWhenStopped(t *testing.T) {
	var logs bytes.Buffer
	ctx, cancel := context.WithCancel(context.Background())
	cancel()

	forward(ctx, make(chan *redis.Message), make(chan struct{}, 1), newLogger(&logs))

	if logs.Len() != 0 {
		t.Errorf("want no log:\n%s", &logs)
	}
}

func TestTheClientOnlyConnectsToPublicAddresses(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte("{}"))
	}))
	t.Cleanup(server.Close)

	if resp, err := newHTTPClient(nil).Get(server.URL); err != nil {
		t.Fatalf("without a check: %v", err)
	} else {
		_ = resp.Body.Close()
	}
	if _, err := newHTTPClient(publicOnly).Get(server.URL); err == nil {
		t.Error("connected to a loopback address")
	}
}

func TestPublicOnly(t *testing.T) {
	for address, public := range map[string]bool{
		"151.101.1.1:443":       true,
		"[2a04:4e42::1]:443":    true,
		"127.0.0.1:443":         false,
		"[::1]:443":             false,
		"10.0.0.8:443":          false,
		"172.16.4.4:443":        false,
		"192.168.1.1:443":       false,
		"100.64.0.1:443":        false,
		"169.254.169.254:80":    false,
		"[fe80::1]:443":         false,
		"[fd00::1]:443":         false,
		"[::ffff:10.0.0.1]:443": false,
		"0.0.0.0:443":           false,
	} {
		if err := publicOnly("tcp", address, nil); (err == nil) != public {
			t.Errorf("%s: error %v, want public %v", address, err, public)
		}
	}
}
