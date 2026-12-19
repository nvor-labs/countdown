package main

import (
	"encoding/json"
	"math"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/nvor-labs/countdown-api/go/countdownapi"
)

func TestFlexBoolReadsBooleansAndOnesAndZeros(t *testing.T) {
	for input, want := range map[string]bool{"true": true, "1": true, "false": false, "0": false, "null": false} {
		var got struct {
			B flexBool `json:"b"`
		}
		if err := json.Unmarshal([]byte(`{"b":`+input+`}`), &got); err != nil {
			t.Fatalf("%s: %v", input, err)
		}
		if bool(got.B) != want {
			t.Errorf("%s read as %v, want %v", input, got.B, want)
		}
	}
}

func TestFlexTimeReadsSecondsAndRFC3339(t *testing.T) {
	want := time.Date(2026, 12, 11, 17, 59, 20, 0, time.UTC)
	for input, want := range map[string]*time.Time{
		`1797011960`:                  &want,
		`"2026-12-11T17:59:20Z"`:      &want,
		`"2026-12-11T18:59:20+01:00"`: &want,
		`86400`:                       nil,
		`"yesterday"`:                 nil,
		`null`:                        nil,
	} {
		var got struct {
			T flexTime `json:"t"`
		}
		if err := json.Unmarshal([]byte(`{"t":`+input+`}`), &got); err != nil {
			t.Fatalf("%s: %v", input, err)
		}
		reported := plausible(got.T)
		switch {
		case want == nil && reported != nil:
			t.Errorf("%s read as %s, want unknown", input, reported)
		case want != nil && (reported == nil || !reported.Equal(*want) || reported.Location() != time.UTC):
			t.Errorf("%s read as %v, want %s in UTC", input, reported, want)
		}
	}
}

func TestLocalizedPicksTheRidersLanguage(t *testing.T) {
	var texts struct {
		Plain    localized `json:"plain"`
		Many     localized `json:"many"`
		Missing  localized `json:"missing"`
		Nullable localized `json:"nullable"`
	}
	input := `{"plain": "Olaf Ryes plass", "nullable": null,
		"many": [{"text": "Central Station", "language": "en"}, {"text": "Jernbanetorget", "language": "nb"}]}`
	if err := json.Unmarshal([]byte(input), &texts); err != nil {
		t.Fatal(err)
	}
	for _, tt := range []struct {
		text      localized
		languages []string
		want      string
	}{
		{texts.Plain, []string{"nb"}, "Olaf Ryes plass"},
		{texts.Many, []string{"nb", "en"}, "Jernbanetorget"},
		{texts.Many, []string{"de"}, "Central Station"},
		{texts.Missing, []string{"en"}, ""},
		{texts.Nullable, []string{"en"}, ""},
	} {
		if got := tt.text.in(tt.languages); got != tt.want {
			t.Errorf("%+v in %v = %q, want %q", tt.text, tt.languages, got, tt.want)
		}
	}
}

func TestDiscoverFeedsReadsEveryVersion(t *testing.T) {
	for _, tt := range []struct {
		system    string
		languages []string
		want      string
	}{
		{"bcycle_lametro", []string{"en"}, "{{base}}/bcycle_lametro/station_status.json"},
		{"lyft_nyc", []string{"en"}, "{{base}}/lyft_nyc/en/station_status.json"},
		{"lyft_nyc", nil, "{{base}}/lyft_nyc/en/station_status.json"},
		{"lyft_nyc", []string{"fr"}, "{{base}}/lyft_nyc/fr/station_status.json"},
		{"oslobysykkel", []string{"en"}, "{{base}}/oslobysykkel/station_status.json"},
		{"voioslo", []string{"nb"}, "{{base}}/voioslo/station_status"},
	} {
		raw, err := os.ReadFile("testdata/" + tt.system + "/gbfs.json")
		if err != nil {
			t.Fatal(err)
		}
		var discovery envelope[json.RawMessage]
		if err := json.Unmarshal(raw, &discovery); err != nil {
			t.Fatal(err)
		}
		feeds, err := discoverFeeds(discovery.Data, tt.languages)
		if err != nil {
			t.Errorf("%s: %v", tt.system, err)
			continue
		}
		if got := feeds["station_status"]; got != tt.want {
			t.Errorf("%s in %v: station_status at %q, want %q", tt.system, tt.languages, got, tt.want)
		}
	}
}

func TestDiscoverFeedsPicksTheSameLanguageEveryTime(t *testing.T) {
	data := json.RawMessage(`{"fr": {"feeds": [{"name": "station_status", "url": "fr"}]},
		"de": {"feeds": [{"name": "station_status", "url": "de"}]},
		"sv": {"feeds": [{"name": "station_status", "url": "sv"}]}}`)
	for range 20 {
		feeds, err := discoverFeeds(data, []string{"nb"})
		if err != nil {
			t.Fatal(err)
		}
		if feeds["station_status"] != "de" {
			t.Fatalf("picked %q, want de, the first alphabetically", feeds["station_status"])
		}
	}
	if _, err := discoverFeeds(json.RawMessage(`{"en": {"feeds": []}}`), nil); err == nil {
		t.Error("a gbfs.json listing no feeds read as fine")
	}
}

func TestKindOf(t *testing.T) {
	for _, tt := range []struct {
		formFactor, propulsion string
		want                   vehicleType
	}{
		{"bicycle", "human", vehicleType{kind: countdownapi.Bike, human: true}},
		{"bicycle", "electric_assist", vehicleType{kind: countdownapi.Ebike}},
		{"bicycle", "electric", vehicleType{kind: countdownapi.Ebike}},
		{"cargo_bicycle", "electric_assist", vehicleType{kind: countdownapi.CargoBike}},
		{"cargo_bicycle", "human", vehicleType{kind: countdownapi.CargoBike, human: true}},
		{"scooter", "electric", vehicleType{kind: countdownapi.Scooter}},
		{"scooter_standing", "electric", vehicleType{kind: countdownapi.Scooter}},
		{"scooter_seated", "electric", vehicleType{kind: countdownapi.Scooter}},
		{"moped", "electric", vehicleType{kind: countdownapi.Moped}},
		{"car", "combustion", vehicleType{car: true}},
		{"other", "electric", vehicleType{kind: countdownapi.Other}},
		{"hoverboard", "electric", vehicleType{kind: countdownapi.Other}},
	} {
		if got := kindOf(tt.formFactor, tt.propulsion); got != tt.want {
			t.Errorf("kindOf(%q, %q) = %+v, want %+v", tt.formFactor, tt.propulsion, got, tt.want)
		}
	}
}

func TestVehiclesOf(t *testing.T) {
	var feed vehicleStatusFeed
	input := `{"vehicles": [
		{"lat": 1, "lon": 1, "vehicle_type_id": "pedal", "current_range_meters": 5000.4, "is_reserved": false, "is_disabled": false},
		{"lat": 2, "lon": 2, "vehicle_type_id": "mystery", "current_range_meters": 1200.6, "is_reserved": false, "is_disabled": false},
		{"lat": 3, "lon": 3, "is_reserved": false, "is_disabled": false},
		{"lat": 4, "lon": 4, "vehicle_type_id": "car", "is_reserved": false, "is_disabled": false},
		{"lat": 5, "lon": 5, "vehicle_type_id": "pedal", "station_id": "dock-1", "is_reserved": false, "is_disabled": false},
		{"lat": 6, "lon": 6, "vehicle_type_id": "pedal", "station_id": "parking-area", "is_reserved": 0, "is_disabled": 0}
	]}`
	if err := json.Unmarshal([]byte(input), &feed); err != nil {
		t.Fatal(err)
	}
	types := map[string]vehicleType{"pedal": kindOf("bicycle", "human"), "car": kindOf("car", "combustion")}

	got := vehiclesOf("s", feed, types, map[string]bool{"dock-1": true})

	want := []struct {
		lat          float64
		kind         countdownapi.VehicleKind
		vehicleRange *int
	}{
		{1, countdownapi.Bike, nil},
		{2, countdownapi.Other, ptr(1201)},
		{3, countdownapi.Other, nil},
		{6, countdownapi.Bike, nil},
	}
	if len(got) != len(want) {
		t.Fatalf("got %d vehicles, want %d: %+v", len(got), len(want), got)
	}
	for i, w := range want {
		g := got[i]
		if g.Latitude != w.lat || g.Kind != w.kind || !samePtr(g.Range, w.vehicleRange) || g.SystemID != "s" {
			t.Errorf("vehicle %d: %+v (range %v), want lat %v, %s, range %v", i, g, deref(g.Range), w.lat, w.kind, deref(w.vehicleRange))
		}
	}
}

func TestStationsSkipNothingButStationsWithoutStatus(t *testing.T) {
	infos := []stationInfo{
		{ID: "a", Name: localized{{Text: "A"}}, Lat: 1, Lon: 1},
		{ID: "b", Lat: 2, Lon: 2},
		{ID: "c", Name: localized{{Text: "C"}}, Lat: 3, Lon: 3},
	}
	statuses := stationStatusFeed{Stations: []stationStatus{{ID: "a"}, {ID: "b"}, {ID: "gone"}}}

	got := stationsOf("s", nil, infos, statuses, nil)

	if len(got) != 2 || got[0].Name != "A" || got[1].Name != "b" {
		t.Errorf("want A, and b named by its id; got %+v", got)
	}
}

func TestTheContractTypesRoundTripTheFixture(t *testing.T) {
	for key, raw := range fixtureValues(t) {
		decoder := json.NewDecoder(strings.NewReader(string(raw)))
		decoder.DisallowUnknownFields()
		var value countdownapi.StoredBikes
		if err := decoder.Decode(&value); err != nil {
			t.Errorf("%s: %v", key, err)
			continue
		}
		again, err := json.Marshal(value)
		if err != nil {
			t.Fatal(err)
		}
		sameJSON(t, key, again, raw)
	}
}

func ptr(n int) *int {
	return &n
}

func samePtr(a, b *int) bool {
	return (a == nil && b == nil) || (a != nil && b != nil && *a == *b)
}

func deref(n *int) any {
	if n == nil {
		return nil
	}
	return *n
}

func TestStationsAndVehiclesNowhereAreLeftOut(t *testing.T) {
	infos := []stationInfo{
		{ID: "null-island", Lat: 0, Lon: 0},
		{ID: "nan", Lat: math.NaN(), Lon: 1},
		{ID: "inf", Lat: 1, Lon: math.Inf(1)},
		{ID: "south", Lat: -90.5, Lon: 1},
		{ID: "kept", Lat: 1, Lon: 1},
	}
	var statuses stationStatusFeed
	for _, info := range infos {
		statuses.Stations = append(statuses.Stations, stationStatus{ID: info.ID})
	}
	vehicles := vehicleStatusFeed{Vehicles: []vehicleStatus{
		{Lat: 0, Lon: 0}, {Lat: math.NaN(), Lon: 1}, {Lat: 1, Lon: 180.5}, {Lat: 2, Lon: 2},
	}}

	stations := stationsOf("s", nil, infos, statuses, nil)
	free := vehiclesOf("s", vehicles, nil, nil)

	if len(stations) != 1 || stations[0].ID != "kept" {
		t.Errorf("want only the station somewhere, got %+v", stations)
	}
	if len(free) != 1 || free[0].Latitude != 2 {
		t.Errorf("want only the vehicle somewhere, got %+v", free)
	}
}
