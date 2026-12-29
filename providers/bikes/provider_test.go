package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path"
	"reflect"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/nvor-labs/countdown-api/go/countdownapi"
	"github.com/nvor-labs/countdown-api/go/countdownapi/keys"
	"github.com/redis/go-redis/v9"
)

var sixPM = time.Date(2026, 12, 11, 18, 0, 0, 0, time.UTC)

const testAppKey = "tfl-app-key"

const grunerlokka = "59.9227,10.7586"

type written struct {
	value []byte
	ttl   time.Duration
}

type fakeStore struct {
	sets     map[string][]string
	readErr  error
	writeErr error
	writes   map[string]written
}

func newFakeStore(members ...string) *fakeStore {
	return &fakeStore{
		sets:   map[string][]string{keys.Subscription(keys.SourceBikes): members},
		writes: map[string]written{},
	}
}

func (f *fakeStore) SMembers(_ context.Context, key string) *redis.StringSliceCmd {
	return redis.NewStringSliceResult(f.sets[key], f.readErr)
}

func (f *fakeStore) Pipelined(_ context.Context, fn func(redis.Pipeliner) error) ([]redis.Cmder, error) {
	if err := fn(fakePipe{store: f}); err != nil {
		return nil, err
	}
	return nil, f.writeErr
}

// fakePipe is a pipeline that only has Set: calling anything else panics.
type fakePipe struct {
	redis.Pipeliner
	store *fakeStore
}

func (p fakePipe) Set(_ context.Context, key string, value any, ttl time.Duration) *redis.StatusCmd {
	p.store.writes[key] = written{value: value.([]byte), ttl: ttl}
	return redis.NewStatusResult("OK", nil)
}

func (f *fakeStore) value(t *testing.T, member string) countdownapi.StoredBikes {
	t.Helper()
	w, ok := f.writes[keys.Bikes(member)]
	if !ok {
		t.Fatalf("nothing written for %s", member)
	}
	var value countdownapi.StoredBikes
	if err := json.Unmarshal(w.value, &value); err != nil {
		t.Fatalf("the value written for %s doesn't decode: %v", member, err)
	}
	return value
}

type request struct {
	system string
	header http.Header
}

// feedServer serves testdata's feeds, with {{base}} in them standing for its own URL.
type feedServer struct {
	*httptest.Server
	mu       sync.Mutex
	requests []request
	failing  map[string]bool
	answers  map[string]string // what a system answers every request with, in place of its testdata
	handlers map[string]http.HandlerFunc
}

func newFeedServer(t *testing.T) *feedServer {
	t.Helper()
	fs := &feedServer{failing: map[string]bool{}, answers: map[string]string{}, handlers: map[string]http.HandlerFunc{}}
	fs.Server = httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		system, _, _ := strings.Cut(strings.TrimPrefix(r.URL.Path, "/"), "/")
		fs.mu.Lock()
		fs.requests = append(fs.requests, request{system: system, header: r.Header.Clone()})
		failing := fs.failing[system]
		answer, answered := fs.answers[system]
		handler := fs.handlers[system]
		fs.mu.Unlock()
		if handler != nil {
			handler(w, r)
			return
		}
		if failing {
			http.Error(w, "down for maintenance", http.StatusServiceUnavailable)
			return
		}
		if answered {
			_, _ = w.Write([]byte(answer))
			return
		}
		file := r.URL.Path
		if path.Ext(file) == "" {
			file += ".json"
		}
		data, err := os.ReadFile("testdata" + file)
		if err != nil {
			http.NotFound(w, r)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write(bytes.ReplaceAll(data, []byte("{{base}}"), []byte(fs.URL)))
	}))
	t.Cleanup(fs.Close)
	return fs
}

func (fs *feedServer) systems() []systemConfig {
	configs := defaultSystems(testAppKey)
	for i := range configs {
		if configs[i].BikePoints != "" {
			configs[i].BikePoints = fs.URL + "/" + configs[i].ID + "/BikePoint"
			continue
		}
		configs[i].Discovery = fs.URL + "/" + configs[i].ID + "/gbfs.json"
	}
	return configs
}

func (fs *feedServer) fail(system string) {
	fs.mu.Lock()
	defer fs.mu.Unlock()
	fs.failing[system] = true
}

func (fs *feedServer) answer(system, body string) {
	fs.mu.Lock()
	defer fs.mu.Unlock()
	fs.answers[system] = body
}

func (fs *feedServer) handle(system string, handler http.HandlerFunc) {
	fs.mu.Lock()
	defer fs.mu.Unlock()
	fs.handlers[system] = handler
}

// systemsAsked are the systems asked for anything since the last call, sorted.
func (fs *feedServer) systemsAsked() []string {
	fs.mu.Lock()
	defer fs.mu.Unlock()
	var systems []string
	for _, r := range fs.requests {
		if !slices.Contains(systems, r.system) {
			systems = append(systems, r.system)
		}
	}
	fs.requests = nil
	slices.Sort(systems)
	return systems
}

func newTestProvider(t *testing.T, rdb store, feeds *feedServer, now time.Time) (*provider, *bytes.Buffer) {
	t.Helper()
	var logs bytes.Buffer
	p := newProvider(rdb, feeds.Client(), feeds.systems(), newLogger(&logs))
	p.now = func() time.Time { return now }
	return p, &logs
}

func fixtureValues(t *testing.T) map[string]json.RawMessage {
	t.Helper()
	raw, err := os.ReadFile(bikesFixture)
	if err != nil {
		t.Fatalf("reading the fixture: %v", err)
	}
	var example struct {
		Positions []struct {
			Key   string          `json:"key"`
			Value json.RawMessage `json:"value"`
		} `json:"positions"`
	}
	if err := json.Unmarshal(raw, &example); err != nil {
		t.Fatalf("decoding the fixture: %v", err)
	}
	values := map[string]json.RawMessage{}
	for _, p := range example.Positions {
		values[p.Key] = p.Value
	}
	return values
}

func sameJSON(t *testing.T, what string, got, want []byte) {
	t.Helper()
	var g, w any
	if err := json.Unmarshal(got, &g); err != nil {
		t.Fatalf("%s: got isn't JSON: %v", what, err)
	}
	if err := json.Unmarshal(want, &w); err != nil {
		t.Fatalf("%s: want isn't JSON: %v", what, err)
	}
	if !reflect.DeepEqual(g, w) {
		gotIndented, _ := json.MarshalIndent(g, "", "  ")
		wantIndented, _ := json.MarshalIndent(w, "", "  ")
		t.Errorf("%s:\ngot  %s\nwant %s", what, gotIndented, wantIndented)
	}
}

// The feeds in testdata are each system's real shape, with the fixture's stations and vehicles in them, and more
// that each rule drops: a cycle over the fixture's positions writes exactly the fixture.
func TestACycleWritesTheFixture(t *testing.T) {
	fixture := fixtureValues(t)
	var members []string
	for key := range fixture {
		members = append(members, strings.TrimPrefix(key, keys.BikesPrefix))
	}
	rdb := newFakeStore(members...)
	feeds := newFeedServer(t)
	p, logs := newTestProvider(t, rdb, feeds, sixPM)

	if _, err := p.cycle(context.Background()); err != nil {
		t.Fatalf("cycle: %v", err)
	}

	if len(rdb.writes) != len(fixture) {
		t.Errorf("wrote %d keys, want %d", len(rdb.writes), len(fixture))
	}
	for key, want := range fixture {
		got, ok := rdb.writes[key]
		if !ok {
			t.Errorf("nothing written at %s", key)
			continue
		}
		if got.ttl != keys.BikesTTL {
			t.Errorf("%s written with a TTL of %s, want %s", key, got.ttl, keys.BikesTTL)
		}
		sameJSON(t, key, got.value, want)
	}
	for _, member := range members {
		for _, part := range strings.Split(member, ",") {
			if strings.Contains(logs.String(), part) {
				t.Errorf("the log gives away a position (%s):\n%s", part, logs)
			}
		}
	}
}

func TestEnturAndOsloBysykkelAreToldWhoIsAsking(t *testing.T) {
	feeds := newFeedServer(t)
	p, _ := newTestProvider(t, newFakeStore("59.9227,10.7586"), feeds, sixPM)

	if _, err := p.cycle(context.Background()); err != nil {
		t.Fatalf("cycle: %v", err)
	}

	feeds.mu.Lock()
	defer feeds.mu.Unlock()
	asked := 0
	for _, r := range feeds.requests {
		var header string
		switch r.system {
		case "voioslo", "rydeoslo", "boltoslo":
			header = "ET-Client-Name"
		case "oslobysykkel":
			header = "Client-Identifier"
		default:
			continue
		}
		asked++
		if got := r.header.Get(header); got != clientName {
			t.Errorf("%s was sent %s %q, want %q", r.system, header, got, clientName)
		}
	}
	if asked == 0 {
		t.Fatal("asked no Oslo system for anything")
	}
}

func TestAGBFS11SystemCountsItsEbikesWhereItSaysHowMany(t *testing.T) {
	const downtownLA = "34.0480,-118.2560"
	rdb := newFakeStore(downtownLA)
	p, _ := newTestProvider(t, rdb, newFeedServer(t), sixPM)

	if _, err := p.cycle(context.Background()); err != nil {
		t.Fatalf("cycle: %v", err)
	}

	value := rdb.value(t, downtownLA)
	if len(value.Systems) != 1 || value.Systems[0].Name != "Metro Bike Share" || value.Systems[0].Operator != nil {
		t.Errorf("systems: %+v", value.Systems)
	}
	if len(value.Stations) != 2 {
		t.Fatalf("want 2 stations, got %+v", value.Stations)
	}
	flower, olive := value.Stations[0], value.Stations[1]
	if flower.Name != "7th & Flower" {
		flower, olive = olive, flower
	}
	if want := (countdownapi.VehicleCounts{Bike: 16, Ebike: 6}); flower.Available != want {
		t.Errorf("7th & Flower has %+v, want %+v", flower.Available, want)
	}
	if flower.Capacity != nil || flower.DocksAvailable == nil || *flower.DocksAvailable != 9 {
		t.Errorf("7th & Flower: capacity %v, docks %v; want none (unsaid) and 9", flower.Capacity, flower.DocksAvailable)
	}
	if !flower.Renting || olive.Renting || !olive.Returning {
		t.Errorf("renting %v and %v, Olive & 8th returning %v; want true, false and true",
			flower.Renting, olive.Renting, olive.Returning)
	}
	if want := time.Date(2026, 12, 11, 17, 58, 10, 0, time.UTC); flower.ReportedAt == nil || !flower.ReportedAt.Equal(want) {
		t.Errorf("7th & Flower reported at %v, want %v", flower.ReportedAt, want)
	}
}

func TestASystemThatFailsKeepsItsLastReadUntilTheTTL(t *testing.T) {
	rdb := newFakeStore(grunerlokka)
	feeds := newFeedServer(t)
	p, logs := newTestProvider(t, rdb, feeds, sixPM)
	if _, err := p.cycle(context.Background()); err != nil {
		t.Fatalf("cycle: %v", err)
	}

	feeds.fail("voioslo")
	p.now = func() time.Time { return sixPM.Add(time.Minute) }
	if _, err := p.cycle(context.Background()); err != nil {
		t.Fatalf("cycle: %v", err)
	}
	value := rdb.value(t, grunerlokka)
	if !hasSystem(value, "voioslo") || countOf(value.Vehicles, "voioslo") != 3 {
		t.Errorf("a minute after Voi's feed failed, want its last 3 vehicles, got %+v", value.Vehicles)
	}
	if !value.FetchedAt.Equal(sixPM) {
		t.Errorf("fetched_at %s, want the oldest read's, %s", value.FetchedAt, sixPM)
	}
	if !strings.Contains(logs.String(), `"system":"voioslo"`) {
		t.Errorf("want a warning naming voioslo:\n%s", logs)
	}

	later := sixPM.Add(time.Minute + keys.BikesTTL)
	p.now = func() time.Time { return later }
	if _, err := p.cycle(context.Background()); err != nil {
		t.Fatalf("cycle: %v", err)
	}
	value = rdb.value(t, grunerlokka)
	if hasSystem(value, "voioslo") || countOf(value.Vehicles, "voioslo") != 0 {
		t.Errorf("past the TTL, want none of Voi, got %+v", value.Systems)
	}
	if !value.FetchedAt.Equal(later) {
		t.Errorf("fetched_at %s, want %s", value.FetchedAt, later)
	}
}

func TestSystemsFarFromEveryPositionAreReadHourly(t *testing.T) {
	feeds := newFeedServer(t)
	p, _ := newTestProvider(t, newFakeStore("59.9227,10.7586"), feeds, sixPM)
	cycleAt := func(at time.Time) []string {
		t.Helper()
		p.now = func() time.Time { return at }
		if _, err := p.cycle(context.Background()); err != nil {
			t.Fatalf("cycle: %v", err)
		}
		return feeds.systemsAsked()
	}

	all := []string{
		"bcycle_lametro", "boltoslo", "lime_new_york", "lyft_nyc", "oslobysykkel", "rydeoslo", "tfl_london", "voioslo",
	}
	if got := cycleAt(sixPM); !slices.Equal(got, all) {
		t.Errorf("first cycle asked %v, want every system", got)
	}
	// Bolt's only scooter is 2.5 km away; its car isn't stored, so it isn't where Bolt reaches.
	if got, want := cycleAt(sixPM.Add(time.Minute)), []string{"oslobysykkel", "rydeoslo", "voioslo"}; !slices.Equal(got, want) {
		t.Errorf("next cycle asked %v, want only the systems near Oslo, %v", got, want)
	}
	if got := cycleAt(sixPM.Add(time.Hour)); !slices.Equal(got, all) {
		t.Errorf("an hour on, asked %v, want every system", got)
	}
}

func TestACycleWithNoPositionsReadsNoFeeds(t *testing.T) {
	rdb := newFakeStore()
	feeds := newFeedServer(t)
	p, _ := newTestProvider(t, rdb, feeds, sixPM)

	if _, err := p.cycle(context.Background()); err != nil {
		t.Fatalf("cycle: %v", err)
	}

	if asked := feeds.systemsAsked(); len(asked) != 0 || len(rdb.writes) != 0 {
		t.Errorf("asked %v and wrote %d keys, want neither", asked, len(rdb.writes))
	}
}

func TestACycleSkipsAMemberThatIsntAPosition(t *testing.T) {
	rdb := newFakeStore("north,west", "59.9227,10.7586")
	p, logs := newTestProvider(t, rdb, newFeedServer(t), sixPM)

	if _, err := p.cycle(context.Background()); err != nil {
		t.Fatalf("cycle: %v", err)
	}

	if len(rdb.writes) != 1 {
		t.Errorf("wrote %d keys, want 1", len(rdb.writes))
	}
	if !strings.Contains(logs.String(), `"skipped":1`) || strings.Contains(logs.String(), "north") {
		t.Errorf("want a warning counting 1 skipped, without the member:\n%s", logs)
	}
}

func TestACycleReturnsRedisErrorsWithoutThePositions(t *testing.T) {
	down := errors.New("connection refused")
	for name, rdb := range map[string]*fakeStore{
		"reading": {readErr: down},
		"writing": {sets: newFakeStore("59.9227,10.7586").sets, writeErr: down, writes: map[string]written{}},
	} {
		t.Run(name, func(t *testing.T) {
			p, _ := newTestProvider(t, rdb, newFeedServer(t), sixPM)

			_, err := p.cycle(context.Background())

			if !errors.Is(err, down) {
				t.Errorf("want an error wrapping %v, got %v", down, err)
			}
			if err != nil && (strings.Contains(err.Error(), "59.9227") || strings.Contains(err.Error(), "10.7586")) {
				t.Errorf("the error gives away the position: %v", err)
			}
		})
	}
}

func hasSystem(value countdownapi.StoredBikes, id string) bool {
	return slices.ContainsFunc(value.Systems, func(s countdownapi.BikeSystem) bool { return s.ID == id })
}

func countOf(vehicles []countdownapi.BikeVehicle, systemID string) int {
	n := 0
	for _, v := range vehicles {
		if v.SystemID == systemID {
			n++
		}
	}
	return n
}

func TestASystemWithNothingIsReadAgainNextCycle(t *testing.T) {
	feeds := newFeedServer(t)
	p, _ := newTestProvider(t, newFakeStore("40.7580,-73.9855"), feeds, sixPM)
	feeds.handle("lime_new_york", func(w http.ResponseWriter, r *http.Request) {
		if strings.HasSuffix(r.URL.Path, "/free_bike_status") || strings.HasSuffix(r.URL.Path, "/station_status") {
			_, _ = w.Write([]byte(`{"data": {"bikes": [], "stations": []}}`))
			return
		}
		file := r.URL.Path
		if path.Ext(file) == "" {
			file += ".json"
		}
		data, _ := os.ReadFile("testdata" + file)
		_, _ = w.Write(bytes.ReplaceAll(data, []byte("{{base}}"), []byte(feeds.URL)))
	})
	if _, err := p.cycle(context.Background()); err != nil {
		t.Fatalf("cycle: %v", err)
	}
	feeds.systemsAsked()
	for _, s := range p.systems {
		if s.config.ID == "lime_new_york" && s.latest == nil {
			t.Fatal("Lime wasn't read")
		}
	}

	p.now = func() time.Time { return sixPM.Add(time.Minute) }
	if _, err := p.cycle(context.Background()); err != nil {
		t.Fatalf("cycle: %v", err)
	}

	if asked := feeds.systemsAsked(); !slices.Contains(asked, "lime_new_york") {
		t.Errorf("asked %v; want Lime, which had nothing last time, asked again", asked)
	}
}

func TestASystemThatAsksForPatienceIsLeftUntilItSaysSo(t *testing.T) {
	feeds := newFeedServer(t)
	feeds.handle("lyft_nyc", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Retry-After", "150")
		http.Error(w, "slow down", http.StatusTooManyRequests)
	})
	p, logs := newTestProvider(t, newFakeStore("40.7580,-73.9855"), feeds, sixPM)
	cycleAt := func(at time.Time) []string {
		t.Helper()
		p.now = func() time.Time { return at }
		if _, err := p.cycle(context.Background()); err != nil {
			t.Fatalf("cycle: %v", err)
		}
		return feeds.systemsAsked()
	}

	if asked := cycleAt(sixPM); !slices.Contains(asked, "lyft_nyc") {
		t.Fatalf("first cycle asked %v, want Citi Bike", asked)
	}
	if !strings.Contains(logs.String(), "429") {
		t.Errorf("want the 429 logged:\n%s", logs)
	}
	if asked := cycleAt(sixPM.Add(2 * time.Minute)); slices.Contains(asked, "lyft_nyc") {
		t.Errorf("asked Citi Bike again %s before its Retry-After", 2*time.Minute)
	}
	if asked := cycleAt(sixPM.Add(3 * time.Minute)); !slices.Contains(asked, "lyft_nyc") {
		t.Errorf("asked %v after its Retry-After, want Citi Bike", asked)
	}
}

func TestRetryAfter(t *testing.T) {
	tests := []struct {
		header string
		want   time.Duration
	}{
		{"", 5 * time.Minute},
		{"30", 30 * time.Second},
		{"-30", 5 * time.Minute},
		{"soon", 5 * time.Minute},
		{"86400", time.Hour},
		{sixPM.Add(10 * time.Minute).Format(http.TimeFormat), 10 * time.Minute},
	}
	for _, tt := range tests {
		if got := retryAfter(tt.header, sixPM); got != tt.want {
			t.Errorf("Retry-After %q: %s, want %s", tt.header, got, tt.want)
		}
	}
}

func TestAFailedAnswerLeavesTheConnectionToUseAgain(t *testing.T) {
	var connections atomic.Int32
	server := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		http.Error(w, strings.Repeat("down for maintenance ", 1000), http.StatusServiceUnavailable)
	}))
	server.Config.ConnState = func(_ net.Conn, state http.ConnState) {
		if state == http.StateNew {
			connections.Add(1)
		}
	}
	server.StartTLS()
	t.Cleanup(server.Close)
	s := &system{config: systemConfig{ID: "s"}}

	for range 3 {
		var into any
		if err := s.get(context.Background(), server.Client(), server.URL+"/gbfs.json", &into); err == nil {
			t.Fatal("want an error")
		}
	}

	if n := connections.Load(); n != 1 {
		t.Errorf("opened %d connections for 3 requests, want 1", n)
	}
}

func TestOnlyHTTPSIsRead(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte("{}"))
	}))
	t.Cleanup(server.Close)
	s := &system{config: systemConfig{ID: "s"}}

	var into any
	if err := s.get(context.Background(), server.Client(), server.URL+"/gbfs.json", &into); err == nil {
		t.Error("read a feed over plain http")
	}
	for _, config := range defaultSystems(testAppKey) {
		if !strings.HasPrefix(config.Discovery+config.BikePoints, "https://") {
			t.Errorf("%s isn't read over https", config.ID)
		}
	}
}
