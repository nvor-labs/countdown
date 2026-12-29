package main

import (
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"net/http"
	"net/http/httptest"
	"os"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/nvor-labs/countdown-api/go/countdownapi"
)

const trafalgarSquare = "51.5080,-0.1281"

func stationNamed(t *testing.T, value countdownapi.StoredBikes, id string) countdownapi.BikeStation {
	t.Helper()
	for _, station := range value.Stations {
		if station.ID == id {
			return station
		}
	}
	t.Fatalf("no station %s in %+v", id, value.Stations)
	return countdownapi.BikeStation{}
}

func londonCycle(t *testing.T, position string) countdownapi.StoredBikes {
	t.Helper()
	rdb := newFakeStore(position)
	p, _ := newTestProvider(t, rdb, newFeedServer(t), sixPM)
	if _, err := p.cycle(context.Background()); err != nil {
		t.Fatalf("cycle: %v", err)
	}
	return rdb.value(t, position)
}

func TestLondonHasItsDocksFromTfL(t *testing.T) {
	value := londonCycle(t, trafalgarSquare)

	if len(value.Systems) != 1 || value.Systems[0].ID != "tfl_london" || value.Systems[0].Name != "Santander Cycles" {
		t.Fatalf("systems: %+v", value.Systems)
	}
	if credit := value.Systems[0].Attribution; credit == nil || !strings.HasPrefix(*credit, "Powered by TfL Open Data") {
		t.Errorf("want the credit TfL's terms ask for, got %v", credit)
	}
	craven := stationNamed(t, value, "BikePoints_341")
	if craven.Name != "Craven Street, Strand" || craven.SystemID != "tfl_london" {
		t.Errorf("Craven Street is %q of %q", craven.Name, craven.SystemID)
	}
	if want := (countdownapi.VehicleCounts{Bike: 6, Ebike: 3}); craven.Available != want {
		t.Errorf("Craven Street has %+v, want %+v", craven.Available, want)
	}
	if craven.Capacity == nil || *craven.Capacity != 20 || craven.DocksAvailable == nil || *craven.DocksAvailable != 10 {
		t.Errorf("Craven Street: capacity %v, docks %v; want 20 and 10", craven.Capacity, craven.DocksAvailable)
	}
	if !craven.Renting || !craven.Returning {
		t.Errorf("Craven Street: renting %v, returning %v; want both", craven.Renting, craven.Returning)
	}
	if len(value.Vehicles) != 0 {
		t.Errorf("want no vehicles away from a dock, got %+v", value.Vehicles)
	}
	for _, station := range value.Stations {
		if strings.Contains(station.Name, "VeloPark") {
			t.Errorf("want only docks within %d m, got %s at %d m", maxDistance, station.Name, station.Distance)
		}
	}
}

func TestALockedTfLDockIsClosedAndItsNameTidied(t *testing.T) {
	northumberland := stationNamed(t, londonCycle(t, trafalgarSquare), "BikePoints_354")

	if northumberland.Renting || northumberland.Returning {
		t.Errorf("locked, but renting %v, returning %v", northumberland.Renting, northumberland.Returning)
	}
	if want := "Northumberland Avenue, Strand"; northumberland.Name != want {
		t.Errorf("named %q, want %q", northumberland.Name, want)
	}
}

func TestATfLDockWithNoCountIsLeftOut(t *testing.T) {
	for _, station := range londonCycle(t, trafalgarSquare).Stations {
		if station.ID == "BikePoints_233" {
			t.Errorf("want no dock TfL has no counts for, got %+v", station)
		}
	}
}

// TfL leaves a removal date from 2018 on docks that are back in use, and lists a dock out of use with no docks at all.
func TestATfLDockIsOpenWhileItHasDocksWhateverItsRemovalDate(t *testing.T) {
	value := londonCycle(t, "51.5090,-0.1440")

	if clifford := stationNamed(t, value, "BikePoints_391"); !clifford.Renting {
		t.Errorf("Clifford Street has bikes but isn't renting: %+v", clifford)
	}
	if curzon := stationNamed(t, value, "BikePoints_49"); curzon.Renting || curzon.Returning {
		t.Errorf("Curzon Street has no docks but is open: %+v", curzon)
	}
}

func TestOnlyTfLIsSentTheAppKeyAndNoLogHasIt(t *testing.T) {
	feeds := newFeedServer(t)
	feeds.fail("tfl_london")
	p, logs := newTestProvider(t, newFakeStore(trafalgarSquare), feeds, sixPM)

	if _, err := p.cycle(context.Background()); err != nil {
		t.Fatalf("cycle: %v", err)
	}

	feeds.mu.Lock()
	defer feeds.mu.Unlock()
	toTfL := 0
	for _, r := range feeds.requests {
		want := ""
		if r.system == "tfl_london" {
			toTfL++
			want = testAppKey
		}
		if got := r.header.Get("app_key"); got != want {
			t.Errorf("%s was sent app_key %q, want %q", r.system, got, want)
		}
	}
	if toTfL == 0 {
		t.Error("asked TfL for nothing")
	}
	if !strings.Contains(logs.String(), `"system":"tfl_london"`) {
		t.Errorf("want a warning naming tfl_london:\n%s", logs)
	}
	if strings.Contains(logs.String(), testAppKey) {
		t.Errorf("the log gives away TfL's app key:\n%s", logs)
	}
}

// TfL refuses an app key it doesn't know, an empty one included, but answers with none.
func TestWithNoAppKeyTfLIsSentNone(t *testing.T) {
	for _, config := range defaultSystems("") {
		if _, sent := config.Headers["app_key"]; sent {
			t.Errorf("%s would be sent an empty app_key", config.ID)
		}
	}
}

func TestAnEmptyAnswerFromTfLKeepsTheLastDocks(t *testing.T) {
	rdb := newFakeStore(trafalgarSquare)
	feeds := newFeedServer(t)
	p, _ := newTestProvider(t, rdb, feeds, sixPM)
	if _, err := p.cycle(context.Background()); err != nil {
		t.Fatalf("cycle: %v", err)
	}

	feeds.answer("tfl_london", "[]")
	p.now = func() time.Time { return sixPM.Add(time.Minute) }
	if _, err := p.cycle(context.Background()); err != nil {
		t.Fatalf("cycle: %v", err)
	}

	value := rdb.value(t, trafalgarSquare)
	stationNamed(t, value, "BikePoints_341")
	if !value.FetchedAt.Equal(sixPM) {
		t.Errorf("fetched_at %s, want the last good read's, %s", value.FetchedAt, sixPM)
	}
}

func pointsFrom(t *testing.T, input string) []bikePoint {
	t.Helper()
	var points []bikePoint
	if err := json.Unmarshal([]byte(input), &points); err != nil {
		t.Fatal(err)
	}
	return points
}

// dock is a BikePoint at Craven Street with these properties, as TfL writes them.
func dock(id, name string, lat, lon float64, properties map[string]string) string {
	var props []string
	for key, value := range properties {
		props = append(props, fmt.Sprintf(`{"key": %q, "value": %q}`, key, value))
	}
	return fmt.Sprintf(`{"id": %q, "commonName": %q, "lat": %g, "lon": %g, "additionalProperties": [%s]}`,
		id, name, lat, lon, strings.Join(props, ", "))
}

var openDock = map[string]string{
	"Installed": "true", "Locked": "false", "NbBikes": "9", "NbEBikes": "3", "NbDocks": "20", "NbEmptyDocks": "10",
}

func with(properties map[string]string, key, value string) map[string]string {
	changed := maps.Clone(properties)
	changed[key] = value
	return changed
}

func onlyStation(t *testing.T, points string) countdownapi.BikeStation {
	t.Helper()
	stations := bikePointStations("tfl_london", pointsFrom(t, "["+points+"]"))
	if len(stations) != 1 {
		t.Fatalf("want 1 station, got %+v", stations)
	}
	return stations[0]
}

func TestATfLDockNotInstalledIsClosed(t *testing.T) {
	station := onlyStation(t, dock("BikePoints_1", "A", 51.5, -0.12, with(openDock, "Installed", "false")))

	if station.Renting || station.Returning {
		t.Errorf("not installed, but renting %v, returning %v", station.Renting, station.Returning)
	}
}

func TestTfLCountsAreClamped(t *testing.T) {
	tests := []struct {
		name       string
		properties map[string]string
		want       countdownapi.VehicleCounts
		wantDocks  int
	}{
		{"more e-bikes than bikes", with(openDock, "NbEBikes", "12"), countdownapi.VehicleCounts{Ebike: 9}, 10},
		{"negative e-bikes", with(openDock, "NbEBikes", "-2"), countdownapi.VehicleCounts{Bike: 9}, 10},
		{"negative bikes", with(openDock, "NbBikes", "-4"), countdownapi.VehicleCounts{}, 10},
		{"negative empty docks", with(openDock, "NbEmptyDocks", "-1"), countdownapi.VehicleCounts{Bike: 6, Ebike: 3}, 0},
		{"malformed e-bikes", with(openDock, "NbEBikes", "three"), countdownapi.VehicleCounts{Bike: 9}, 10},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			station := onlyStation(t, dock("BikePoints_1", "A", 51.5, -0.12, tt.properties))

			if station.Available != tt.want {
				t.Errorf("available %+v, want %+v", station.Available, tt.want)
			}
			if station.DocksAvailable == nil || *station.DocksAvailable != tt.wantDocks {
				t.Errorf("docks available %v, want %d", deref(station.DocksAvailable), tt.wantDocks)
			}
		})
	}
}

func TestATfLDockWithNegativeOrMalformedDocksIsClosed(t *testing.T) {
	for _, docks := range []string{"-3", "0"} {
		if station := onlyStation(t, dock("BikePoints_1", "A", 51.5, -0.12, with(openDock, "NbDocks", docks))); station.Renting {
			t.Errorf("NbDocks %s, but renting", docks)
		}
	}
	station := onlyStation(t, dock("BikePoints_1", "A", 51.5, -0.12, with(openDock, "NbDocks", "twenty")))
	if station.Capacity != nil || !station.Renting {
		t.Errorf("NbDocks twenty: capacity %v, renting %v; want unknown and open", deref(station.Capacity), station.Renting)
	}
}

func TestATfLDockWithAMalformedCountOfBikesIsLeftOut(t *testing.T) {
	for _, bikes := range []string{"", "nine", "9.5"} {
		stations := bikePointStations("tfl_london", pointsFrom(t, "["+dock("BikePoints_1", "A", 51.5, -0.12,
			with(openDock, "NbBikes", bikes))+"]"))
		if len(stations) != 0 {
			t.Errorf("NbBikes %q: want the dock left out, got %+v", bikes, stations)
		}
	}
}

func TestATfLDockWithNoIDOrNowhereIsLeftOut(t *testing.T) {
	points := pointsFrom(t, "["+strings.Join([]string{
		dock("", "No id", 51.5, -0.12, openDock),
		dock("BikePoints_2", "Null Island", 0, 0, openDock),
		dock("BikePoints_3", "Too far north", 91, -0.12, openDock),
		dock("BikePoints_4", "Too far west", 51.5, -181, openDock),
		dock("BikePoints_5", "Kept", 51.5, -0.12, openDock),
	}, ", ")+"]")

	stations := bikePointStations("tfl_london", points)

	if len(stations) != 1 || stations[0].ID != "BikePoints_5" {
		t.Errorf("want only BikePoints_5, got %+v", stations)
	}
}

func TestATfLDockWithNoNameIsNamedByItsID(t *testing.T) {
	if station := onlyStation(t, dock("BikePoints_1", "  ", 51.5, -0.12, openDock)); station.Name != "BikePoints_1" {
		t.Errorf("named %q, want its id", station.Name)
	}
}

func TestTheAppKeyIsNotSentOnToAnotherHost(t *testing.T) {
	var elsewhere http.Header
	other := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		elsewhere = r.Header.Clone()
		_, _ = w.Write([]byte("[]"))
	}))
	t.Cleanup(other.Close)
	var sameHost http.Header
	tfl := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/BikePoint":
			http.Redirect(w, r, "/Moved", http.StatusFound)
		case "/Moved":
			sameHost = r.Header.Clone()
			http.Redirect(w, r, other.URL+"/BikePoint", http.StatusFound)
		}
	}))
	t.Cleanup(tfl.Close)
	client := tfl.Client()
	client.CheckRedirect = checkRedirect
	s := &system{config: systemConfig{ID: "tfl_london", BikePoints: tfl.URL + "/BikePoint",
		Headers: map[string]string{"app_key": testAppKey}}}

	_ = s.refresh(context.Background(), client, sixPM)

	if got := sameHost.Get("app_key"); got != testAppKey {
		t.Errorf("redirected on the same host, sent app_key %q, want it", got)
	}
	if elsewhere == nil {
		t.Fatal("never redirected to the other host")
	}
	if got := elsewhere.Get("app_key"); got != "" {
		t.Errorf("redirected to another host, sent app_key %q, want none", got)
	}
}

func TestAnUnchangedAnswerFromTfLIsReadAgainFromTheLastOne(t *testing.T) {
	body, err := os.ReadFile("testdata/tfl_london/BikePoint.json")
	if err != nil {
		t.Fatal(err)
	}
	var asked []string
	tfl := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		asked = append(asked, r.Header.Get("If-None-Match"))
		w.Header().Set("ETag", `"v1"`)
		if r.Header.Get("If-None-Match") == `"v1"` {
			w.WriteHeader(http.StatusNotModified)
			return
		}
		_, _ = w.Write(body)
	}))
	t.Cleanup(tfl.Close)
	s := &system{config: systemConfig{ID: "tfl_london", BikePoints: tfl.URL + "/BikePoint"}}
	if err := s.refresh(context.Background(), tfl.Client(), sixPM); err != nil {
		t.Fatalf("first refresh: %v", err)
	}
	first := len(s.latest.stations)

	later := sixPM.Add(time.Minute)
	if err := s.refresh(context.Background(), tfl.Client(), later); err != nil {
		t.Fatalf("refresh answered 304: %v", err)
	}

	if !slices.Equal(asked, []string{"", `"v1"`}) {
		t.Errorf("sent If-None-Match %q, want none then the ETag", asked)
	}
	if len(s.latest.stations) != first || first == 0 || !s.latest.at.Equal(later) || !s.infoAt.Equal(later) {
		t.Errorf("after a 304: %d stations at %s, info at %s; want %d at %s", len(s.latest.stations), s.latest.at,
			s.infoAt, first, later)
	}
}
