package main

import (
	"encoding/json"
	"os"
	"strings"
	"testing"

	"github.com/nvor-labs/countdown-api/go/countdownapi"
	"github.com/nvor-labs/countdown-api/go/countdownapi/keys"
)

const bikesFixture = "../../api/src/countdown_api/fixtures/bikes.json"

type bikesExample struct {
	Positions []struct {
		Key   string                   `json:"key"`
		Value countdownapi.StoredBikes `json:"value"`
	} `json:"positions"`
}

func readBikesExample(t *testing.T) bikesExample {
	t.Helper()
	raw, err := os.ReadFile(bikesFixture)
	if err != nil {
		t.Fatalf("reading the fixture (is the api submodule checked out?): %v", err)
	}
	var example bikesExample
	if err := json.Unmarshal(raw, &example); err != nil {
		t.Fatalf("decoding the fixture: %v", err)
	}
	if len(example.Positions) == 0 {
		t.Fatal("the fixture has no positions")
	}
	return example
}

func TestParsePositionReadsEveryFixtureKey(t *testing.T) {
	for _, p := range readBikesExample(t).Positions {
		member, ok := strings.CutPrefix(p.Key, keys.BikesPrefix)
		if !ok {
			t.Fatalf("%s doesn't start with %s", p.Key, keys.BikesPrefix)
		}
		got, err := parsePosition(member)
		if err != nil {
			t.Errorf("parsePosition(%q): %v", member, err)
			continue
		}
		if got != p.Value.Position {
			t.Errorf("parsePosition(%q) = %+v, want %+v", member, got, p.Value.Position)
		}
	}
}

func TestParsePositionAcceptsTheEdgesOfTheMap(t *testing.T) {
	for member, want := range map[string]countdownapi.BikePosition{
		"90.0000,180.0000":   at(90, 180),
		"-90.0000,-180.0000": at(-90, -180),
		"0.0000,0.0000":      at(0, 0),
	} {
		got, err := parsePosition(member)
		if err != nil {
			t.Errorf("parsePosition(%q): %v", member, err)
			continue
		}
		if got != want {
			t.Errorf("parsePosition(%q) = %+v, want %+v", member, got, want)
		}
	}
}

func TestParsePositionRejects(t *testing.T) {
	for name, member := range map[string]string{
		"nothing":            "",
		"no longitude":       "40.7580",
		"a third number":     "40.7580,-73.9855,10.0000",
		"another separator":  "40.7580;-73.9855",
		"a typo":             "40.7580,-73.98x5",
		"words":              "north,west",
		"not a number":       "NaN,10.7586",
		"past the pole":      "91.0000,10.7586",
		"longitude past 180": "59.9227,180.0001",
		"infinitely east":    "59.9227,+Inf",
	} {
		t.Run(name, func(t *testing.T) {
			_, err := parsePosition(member)
			if err == nil {
				t.Fatalf("parsePosition(%q) gave no error", member)
			}
			for _, part := range strings.Split(member, ",") {
				if part != "" && strings.Contains(err.Error(), part) {
					t.Errorf("the error %q quotes %q: positions are never logged, and errors get logged", err, part)
				}
			}
		})
	}
}

func TestDistanceMetresMatchesTheFixtureToTheMetre(t *testing.T) {
	measured := 0
	for _, p := range readBikesExample(t).Positions {
		from := p.Value.Position
		for i, s := range p.Value.Stations {
			if got := distanceMetres(from, at(s.Latitude, s.Longitude)); got != s.Distance {
				t.Errorf("%s, station %d (%s): %d m, want %d m", p.Key, i, s.Name, got, s.Distance)
			}
			measured++
		}
		for i, v := range p.Value.Vehicles {
			if got := distanceMetres(from, at(v.Latitude, v.Longitude)); got != v.Distance {
				t.Errorf("%s, vehicle %d (%s): %d m, want %d m", p.Key, i, v.Kind, got, v.Distance)
			}
			measured++
		}
	}
	if measured == 0 {
		t.Fatal("the fixture has no stations or vehicles to measure")
	}
}

func TestDistanceMetres(t *testing.T) {
	oslo := at(59.9227, 10.7586)
	for _, tt := range []struct {
		name     string
		from, to countdownapi.BikePosition
		want     int
	}{
		{"no distance", oslo, oslo, 0},
		{"a thousandth of a degree north, on the equator", at(0, 0), at(0.001, 0), 111},
		{"a thousandth of a degree east, across the antimeridian", at(0, 179.9995), at(0, -179.9995), 111},
	} {
		t.Run(tt.name, func(t *testing.T) {
			if got := distanceMetres(tt.from, tt.to); got != tt.want {
				t.Errorf("distanceMetres(%+v, %+v) = %d m, want %d m", tt.from, tt.to, got, tt.want)
			}
			if got := distanceMetres(tt.to, tt.from); got != tt.want {
				t.Errorf("distanceMetres(%+v, %+v) = %d m the other way, want %d m", tt.to, tt.from, got, tt.want)
			}
		})
	}
}
