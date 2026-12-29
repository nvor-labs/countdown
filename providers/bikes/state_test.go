package main

import (
	"bytes"
	"context"
	"encoding/json"
	"net"
	"net/http"
	"os"
	"slices"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/eclipse/paho.golang/packets"
	"github.com/nvor-labs/countdown-api/go/countdownapi"
)

const (
	timesSquare  = "40.7580,-73.9855"
	statesSample = "../../api/src/countdown_api/fixtures/provider_states.json"
)

var allSystems = []string{
	"bcycle_lametro", "boltoslo", "lime_new_york", "lyft_nyc", "oslobysykkel", "rydeoslo", "tfl_london", "voioslo",
}

// tellingProvider is a provider that tells how it is, on the channel its connection to Mosquitto reads.
func tellingProvider(t *testing.T, rdb store, feeds *feedServer) (*provider, *bytes.Buffer) {
	t.Helper()
	p, logs := newTestProvider(t, rdb, feeds, sixPM)
	p.since = sixPM.Add(-time.Hour)
	p.states = make(chan countdownapi.ProviderState, 1)
	return p, logs
}

// stateAfterCycle runs a cycle at a time, and returns what the provider then tells.
func stateAfterCycle(t *testing.T, p *provider, at time.Time) countdownapi.ProviderState {
	t.Helper()
	p.now = func() time.Time { return at }
	p.runCycle(context.Background())
	select {
	case state := <-p.states:
		if (state.API == countdownapi.ProviderStateAPIBackingOff) != (state.WaitingUntil != nil) {
			t.Errorf("api %s with waiting_until %v: want one exactly while the API is left alone", state.API, state.WaitingUntil)
		}
		return state
	default:
		t.Fatal("told nothing")
		return countdownapi.ProviderState{}
	}
}

func limit(feeds *feedServer, retryAfter string, systems ...string) {
	for _, system := range systems {
		feeds.handle(system, func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Retry-After", retryAfter)
			http.Error(w, "slow down", http.StatusTooManyRequests)
		})
	}
}

func TestAGoodCycleIsOk(t *testing.T) {
	p, _ := tellingProvider(t, newFakeStore(grunerlokka, timesSquare, "north,west"), newFeedServer(t))

	state := stateAfterCycle(t, p, sixPM)

	if state.Provider != "bikes" || state.Source == nil || *state.Source != "bikes" || state.IntervalS != 60 {
		t.Errorf("want bikes, reading bikes every 60 s, got %+v", state)
	}
	if state.Subscriptions == nil || *state.Subscriptions != 2 {
		t.Errorf("subscriptions %v, want the 2 that are positions", state.Subscriptions)
	}
	if state.API != countdownapi.ProviderStateAPIOk || !state.RanAt.Equal(sixPM) {
		t.Errorf("api %s, ran_at %s; want ok at %s", state.API, state.RanAt, sixPM)
	}
	calls := state.Calls
	if calls.Worked < len(allSystems) || !calls.Since.Equal(sixPM.Add(-time.Hour)) {
		t.Errorf("want every system's calls worked, since the provider started, got %+v", calls)
	}
	if calls.Throttled+calls.Refused+calls.ServerError+calls.NoAnswer != 0 {
		t.Errorf("want no call failed, got %+v", calls)
	}
}

func TestTookSIsHowLongTheCycleTook(t *testing.T) {
	p, _ := tellingProvider(t, newFakeStore(), newFeedServer(t))
	at := sixPM
	p.now = func() time.Time {
		defer func() { at = at.Add(1234567 * time.Microsecond) }()
		return at
	}

	p.runCycle(context.Background())

	if state := <-p.states; state.TookS != 1.235 || !state.RanAt.Equal(sixPM) {
		t.Errorf("took_s %v from %s, want 1.235 from %s", state.TookS, state.RanAt, sixPM)
	}
}

func TestNoPositionsIsAsleep(t *testing.T) {
	p, _ := tellingProvider(t, newFakeStore(), newFeedServer(t))

	state := stateAfterCycle(t, p, sixPM)

	if state.Subscriptions == nil || *state.Subscriptions != 0 || state.API != countdownapi.ProviderStateAPIOk {
		t.Errorf("want 0 subscriptions and ok, got %+v", state)
	}
}

func TestEverySystemFailingIsFailingUntilOneWorks(t *testing.T) {
	rdb, feeds := newFakeStore(grunerlokka), newFeedServer(t)
	p, _ := tellingProvider(t, rdb, feeds)
	for _, system := range allSystems {
		feeds.fail(system)
	}

	state := stateAfterCycle(t, p, sixPM)
	if state.API != countdownapi.ProviderStateAPIFailing || state.Calls.ServerError != len(allSystems) {
		t.Errorf("want failing with %d server errors, got %+v", len(allSystems), state)
	}

	members := rdb.sets["v1:sub:bikes"]
	rdb.sets["v1:sub:bikes"] = nil
	if state = stateAfterCycle(t, p, sixPM.Add(time.Minute)); state.API != countdownapi.ProviderStateAPIFailing {
		t.Errorf("a cycle with no calls made it %s, want it left as it was", state.API)
	}

	rdb.sets["v1:sub:bikes"] = members
	feeds.mu.Lock()
	delete(feeds.failing, "voioslo")
	feeds.mu.Unlock()
	if state = stateAfterCycle(t, p, sixPM.Add(2*time.Minute)); state.API != countdownapi.ProviderStateAPIOk {
		t.Errorf("with Voi back it's %s, want ok", state.API)
	}
}

func TestOneSystemAtRestWhileOthersWorkIsOk(t *testing.T) {
	feeds := newFeedServer(t)
	limit(feeds, "150", "voioslo")
	p, _ := tellingProvider(t, newFakeStore(grunerlokka), feeds)

	for _, at := range []time.Time{sixPM, sixPM.Add(time.Minute)} {
		if state := stateAfterCycle(t, p, at); state.API != countdownapi.ProviderStateAPIOk || state.Calls.Throttled != 1 {
			t.Errorf("at %s: want ok with 1 throttled, got %+v", at, state)
		}
	}
}

func TestOneSystemAtRestWhileTheOthersFailIsFailing(t *testing.T) {
	feeds := newFeedServer(t)
	for _, system := range allSystems[1:] {
		feeds.fail(system)
	}
	limit(feeds, "150", allSystems[0])
	p, _ := tellingProvider(t, newFakeStore(grunerlokka), feeds)

	if state := stateAfterCycle(t, p, sixPM); state.API != countdownapi.ProviderStateAPIFailing {
		t.Errorf("want failing, got %+v", state)
	}
}

func TestEverySystemAtRestIsBackingOffUntilTheFirstMayBeAsked(t *testing.T) {
	rdb, feeds := newFakeStore(grunerlokka), newFeedServer(t)
	limit(feeds, "600", allSystems...)
	limit(feeds, "150", "voioslo")
	p, _ := tellingProvider(t, rdb, feeds)
	until := sixPM.Add(150 * time.Second)

	for _, at := range []time.Time{sixPM, sixPM.Add(time.Minute)} {
		state := stateAfterCycle(t, p, at)
		if state.WaitingUntil == nil || !state.WaitingUntil.Equal(until) || state.Calls.Throttled != len(allSystems) {
			t.Errorf("at %s: want backing_off until %s, got %+v", at, until, state)
		}
	}

	// With nobody to fetch for it still leaves them alone.
	members := rdb.sets["v1:sub:bikes"]
	rdb.sets["v1:sub:bikes"] = nil
	if state := stateAfterCycle(t, p, sixPM.Add(2*time.Minute)); state.WaitingUntil == nil {
		t.Errorf("want it still backing off, got %+v", state)
	}

	rdb.sets["v1:sub:bikes"] = members
	feeds.mu.Lock()
	delete(feeds.handlers, "voioslo")
	feeds.mu.Unlock()
	if state := stateAfterCycle(t, p, sixPM.Add(3*time.Minute)); state.API != countdownapi.ProviderStateAPIOk {
		t.Errorf("with Voi answering again: want ok, got %+v", state)
	}
}

// Only the systems it would read now count: those with nothing near a position are read hourly.
func TestTheSystemsNearAPositionAllAtRestIsBackingOff(t *testing.T) {
	feeds := newFeedServer(t)
	p, _ := tellingProvider(t, newFakeStore(grunerlokka), feeds)
	stateAfterCycle(t, p, sixPM)
	limit(feeds, "600", "oslobysykkel", "rydeoslo", "voioslo")

	state := stateAfterCycle(t, p, sixPM.Add(time.Minute))

	if want := sixPM.Add(11 * time.Minute); state.WaitingUntil == nil || !state.WaitingUntil.Equal(want) {
		t.Errorf("want backing_off until %s, got %+v", want, state)
	}
}

func TestARestThatEndsWithinTheCycleIsUntilTheNext(t *testing.T) {
	feeds := newFeedServer(t)
	limit(feeds, "1", allSystems...)
	p, _ := tellingProvider(t, newFakeStore(grunerlokka), feeds)
	at := sixPM
	p.now = func() time.Time {
		defer func() { at = at.Add(5 * time.Second) }()
		return at
	}

	p.runCycle(context.Background())

	state := <-p.states
	if want := sixPM.Add(every); state.WaitingUntil == nil || !state.WaitingUntil.Equal(want) {
		t.Errorf("want backing_off until the next cycle, %s, got %+v", want, state)
	}
}

func TestACallIsCountedByItsAnswer(t *testing.T) {
	status := func(code int) http.HandlerFunc {
		return func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(code) }
	}
	tests := map[string]struct {
		handler http.HandlerFunc
		want    callCounts
	}{
		"200":       {func(w http.ResponseWriter, _ *http.Request) { _, _ = w.Write([]byte("{}")) }, callCounts{worked: 1}},
		"not JSON":  {func(w http.ResponseWriter, _ *http.Request) { _, _ = w.Write([]byte("<html>")) }, callCounts{worked: 1}},
		"404":       {status(http.StatusNotFound), callCounts{worked: 1}},
		"401":       {status(http.StatusUnauthorized), callCounts{refused: 1}},
		"429":       {status(http.StatusTooManyRequests), callCounts{throttled: 1}},
		"502":       {status(http.StatusBadGateway), callCounts{serverError: 1}},
		"no answer": {func(http.ResponseWriter, *http.Request) { panic(http.ErrAbortHandler) }, callCounts{noAnswer: 1}},
		"half an answer": {func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Content-Length", "100")
			_, _ = w.Write([]byte("{"))
		}, callCounts{noAnswer: 1}},
	}
	for name, tt := range tests {
		t.Run(name, func(t *testing.T) {
			feeds := newFeedServer(t)
			feeds.handle("s", tt.handler)
			s := &system{config: systemConfig{ID: "s"}}

			var into any
			_ = s.get(context.Background(), feeds.Client(), feeds.URL+"/s/gbfs.json", &into)

			if s.calls != tt.want {
				t.Errorf("counted %+v, want %+v", s.calls, tt.want)
			}
		})
	}
}

func TestAnUnchangedFeedWorked(t *testing.T) {
	feeds := newFeedServer(t)
	feeds.handle("s", func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("If-None-Match") != "" {
			w.WriteHeader(http.StatusNotModified)
			return
		}
		w.Header().Set("ETag", `"1"`)
		_, _ = w.Write([]byte("{}"))
	})
	s := &system{config: systemConfig{ID: "s"}}

	for range 2 {
		var into any
		if err := s.get(context.Background(), feeds.Client(), feeds.URL+"/s/gbfs.json", &into); err != nil {
			t.Fatal(err)
		}
	}

	if want := (callCounts{worked: 2}); s.calls != want {
		t.Errorf("counted %+v, want %+v", s.calls, want)
	}
}

func TestACycleThatCouldntReadThePositionsTellsNothing(t *testing.T) {
	rdb := newFakeStore(grunerlokka)
	rdb.readErr = context.DeadlineExceeded
	p, _ := tellingProvider(t, rdb, newFeedServer(t))

	p.runCycle(context.Background())

	if len(p.states) != 0 {
		t.Errorf("told %+v", <-p.states)
	}
}

func TestACycleThatCouldntWriteTellsHowTheAPIsAre(t *testing.T) {
	rdb := newFakeStore(grunerlokka)
	rdb.writeErr = context.DeadlineExceeded
	p, _ := tellingProvider(t, rdb, newFeedServer(t))

	if state := stateAfterCycle(t, p, sixPM); *state.Subscriptions != 1 || state.API != countdownapi.ProviderStateAPIOk {
		t.Errorf("want 1 subscription and ok, got %+v", state)
	}
}

func TestACycleThatWasStoppedTellsNothing(t *testing.T) {
	p, _ := tellingProvider(t, newFakeStore(grunerlokka), newFeedServer(t))
	ctx, stop := context.WithCancel(context.Background())
	stop()

	p.runCycle(ctx)

	if len(p.states) != 0 {
		t.Errorf("told %+v", <-p.states)
	}
}

func TestTellingNeverWaitsAndKeepsTheNewest(t *testing.T) {
	p, _ := tellingProvider(t, newFakeStore(), newFeedServer(t))

	for i := range 3 {
		p.tell(cycleResult{ranAt: sixPM.Add(time.Duration(i) * time.Minute), subscriptions: i})
	}

	if state := <-p.states; *state.Subscriptions != 2 {
		t.Errorf("kept the state with %d subscriptions, want the last", *state.Subscriptions)
	}
}

func TestTheStateHasNoPositionAndEveryField(t *testing.T) {
	raw, err := os.ReadFile(statesSample)
	if err != nil {
		t.Fatal(err)
	}
	var samples map[string]json.RawMessage
	if err := json.Unmarshal(raw, &samples); err != nil {
		t.Fatal(err)
	}
	p, logs := tellingProvider(t, newFakeStore(grunerlokka), newFeedServer(t))

	told, err := json.Marshal(stateAfterCycle(t, p, sixPM))
	if err != nil {
		t.Fatal(err)
	}

	for part := range strings.SplitSeq(grunerlokka, ",") {
		if bytes.Contains(told, []byte(part)) || strings.Contains(logs.String(), part) {
			t.Errorf("gives away the position:\n%s\n%s", told, logs)
		}
	}
	if got, want := fieldsOf(t, told), fieldsOf(t, samples["ok"]); !slices.Equal(got, want) {
		t.Errorf("fields %v, want the contract's %v", got, want)
	}
	if !bytes.Contains(told, []byte(`"waiting_until":null`)) {
		t.Errorf("want waiting_until sent as null: %s", told)
	}
}

func fieldsOf(t *testing.T, raw []byte) []string {
	t.Helper()
	var fields map[string]any
	if err := json.Unmarshal(raw, &fields); err != nil {
		t.Fatal(err)
	}
	var names []string
	for name, value := range fields {
		names = append(names, name)
		if nested, ok := value.(map[string]any); ok {
			for inner := range nested {
				names = append(names, name+"."+inner)
			}
		}
	}
	slices.Sort(names)
	return names
}

// testBroker is as much of an MQTT 5 broker as the provider needs: it lets in, or refuses, and acknowledges.
type testBroker struct {
	port     string
	refuse   bool
	mu       sync.Mutex
	conns    []net.Conn
	connects []packets.Connect
	got      chan packets.Publish
	listener net.Listener
}

func newTestBroker(t *testing.T, address string, refuse bool) *testBroker {
	t.Helper()
	listener, err := net.Listen("tcp", address)
	if err != nil {
		t.Fatal(err)
	}
	b := &testBroker{refuse: refuse, listener: listener, got: make(chan packets.Publish, 10)}
	_, b.port, _ = net.SplitHostPort(listener.Addr().String())
	t.Cleanup(b.close)
	go func() {
		for {
			conn, err := listener.Accept()
			if err != nil {
				return
			}
			b.mu.Lock()
			b.conns = append(b.conns, conn)
			b.mu.Unlock()
			go b.serve(conn)
		}
	}()
	return b
}

func (b *testBroker) serve(conn net.Conn) {
	for {
		packet, err := packets.ReadPacket(conn)
		if err != nil {
			return
		}
		switch content := packet.Content.(type) {
		case *packets.Connect:
			b.mu.Lock()
			b.connects = append(b.connects, *content)
			b.mu.Unlock()
			answer := packets.NewControlPacket(packets.CONNACK)
			if b.refuse {
				answer.Content.(*packets.Connack).ReasonCode = packets.ConnackNotAuthorized
			}
			_, _ = answer.WriteTo(conn)
		case *packets.Publish:
			b.got <- *content
			answer := packets.NewControlPacket(packets.PUBACK)
			answer.Content.(*packets.Puback).PacketID = content.PacketID
			_, _ = answer.WriteTo(conn)
		}
	}
}

func (b *testBroker) close() {
	_ = b.listener.Close()
	b.mu.Lock()
	defer b.mu.Unlock()
	for _, conn := range b.conns {
		_ = conn.Close()
	}
}

func (b *testBroker) signIns() []packets.Connect {
	b.mu.Lock()
	defer b.mu.Unlock()
	return slices.Clone(b.connects)
}

func (b *testBroker) next(t *testing.T) packets.Publish {
	t.Helper()
	select {
	case published := <-b.got:
		return published
	case <-time.After(10 * time.Second):
		t.Fatal("nothing was published")
		return packets.Publish{}
	}
}

// safeBuffer is a log that the connection's goroutines write while a test reads it.
type safeBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *safeBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *safeBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

func quickReconnects(t *testing.T) {
	t.Helper()
	first, longest := reconnectFirst, reconnectLongest
	reconnectFirst, reconnectLongest = 10*time.Millisecond, 50*time.Millisecond
	t.Cleanup(func() { reconnectFirst, reconnectLongest = first, longest })
}

func stateWith(subscriptions int) countdownapi.ProviderState {
	source := "bikes"
	return countdownapi.ProviderState{Provider: "bikes", Source: &source, Subscriptions: &subscriptions}
}

func TestAStateIsPublishedForDevi(t *testing.T) {
	broker := newTestBroker(t, "127.0.0.1:0", false)
	states := publishStates(t.Context(), "127.0.0.1:"+broker.port, "hunter2", newLogger(&safeBuffer{}))

	states <- stateWith(3)

	published := broker.next(t)
	if published.Topic != "v1/providers/bikes/state" || published.QoS != 1 || !published.Retain {
		t.Errorf("published to %s, QoS %d, retained %t", published.Topic, published.QoS, published.Retain)
	}
	if expiry := published.Properties.MessageExpiry; expiry == nil || *expiry != 7*24*60*60 {
		t.Errorf("expires after %v s, want 7 days", expiry)
	}
	var state countdownapi.ProviderState
	if err := json.Unmarshal(published.Payload, &state); err != nil || *state.Subscriptions != 3 {
		t.Errorf("published %s (%v)", published.Payload, err)
	}
	signIn := broker.signIns()[0]
	if signIn.Username != "providers" || string(signIn.Password) != "hunter2" || signIn.ProtocolVersion != 5 {
		t.Errorf("signed in as %q over MQTT %d", signIn.Username, signIn.ProtocolVersion)
	}
}

func TestTheNewestStateIsPublishedOnceMosquittoIsBack(t *testing.T) {
	quickReconnects(t)
	broker := newTestBroker(t, "127.0.0.1:0", false)
	address := "127.0.0.1:" + broker.port
	broker.close()
	logs := &safeBuffer{}
	p := &provider{states: publishStates(t.Context(), address, "hunter2", newLogger(logs))}
	for i := range 3 {
		p.tell(cycleResult{ranAt: sixPM, subscriptions: i})
	}
	waitFor(t, func() bool { return strings.Contains(logs.String(), "No connection to Mosquitto") })
	time.Sleep(100 * time.Millisecond) // a few more tries

	back := newTestBroker(t, address, false)

	if published := back.next(t); !bytes.Contains(published.Payload, []byte(`"subscriptions":2`)) {
		t.Errorf("published %s, want the newest", published.Payload)
	}
	if n := strings.Count(logs.String(), "No connection to Mosquitto"); n != 1 {
		t.Errorf("said %d times that there's no connection, want once:\n%s", n, logs)
	}
	if strings.Contains(logs.String(), "hunter2") {
		t.Error("logged the password")
	}
	select {
	case extra := <-back.got:
		t.Errorf("published another, %s", extra.Payload)
	case <-time.After(50 * time.Millisecond):
	}
}

func TestARefusedSignInIsLoggedOnceAndHoldsNothingUp(t *testing.T) {
	quickReconnects(t)
	broker := newTestBroker(t, "127.0.0.1:0", true)
	logs := &safeBuffer{}
	p := &provider{states: publishStates(t.Context(), "127.0.0.1:"+broker.port, "wrong-one", newLogger(logs))}

	for i := range 5 {
		p.tell(cycleResult{ranAt: sixPM, subscriptions: i})
	}
	waitFor(t, func() bool { return len(broker.signIns()) >= 3 })

	if n := strings.Count(logs.String(), "No connection to Mosquitto"); n != 1 || strings.Contains(logs.String(), "wrong-one") {
		t.Errorf("want it said once, without the password:\n%s", logs)
	}
	if len(broker.got) != 0 {
		t.Error("published without being let in")
	}
}

func waitFor(t *testing.T, done func() bool) {
	t.Helper()
	for deadline := time.Now().Add(10 * time.Second); !done(); time.Sleep(5 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatal("timed out")
		}
	}
}

func TestWithoutMosquittoItRunsAsBefore(t *testing.T) {
	for name, tt := range map[string]struct {
		env    map[string]string
		logged bool
	}{
		"no host":     {map[string]string{"MQTT_PASSWORD": "hunter2"}, false},
		"no password": {map[string]string{"MQTT_HOST": "mosquitto"}, true},
	} {
		t.Run(name, func(t *testing.T) {
			var logs bytes.Buffer
			states := statesTo(t.Context(), func(key string) string { return tt.env[key] }, newLogger(&logs))
			if states != nil {
				t.Error("connects to Mosquitto")
			}
			if logged := strings.Contains(logs.String(), "No MQTT_PASSWORD"); logged != tt.logged {
				t.Errorf("logged that there's no password: %s", strconv.FormatBool(logged))
			}

			rdb := newFakeStore(grunerlokka)
			p, _ := newTestProvider(t, rdb, newFeedServer(t), sixPM)
			p.states = states
			p.runCycle(context.Background())
			if len(rdb.writes) != 1 {
				t.Errorf("wrote %d positions, want 1", len(rdb.writes))
			}
		})
	}
}
