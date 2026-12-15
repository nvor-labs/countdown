package main

import (
	"slices"
	"testing"
	"time"

	"github.com/nvor-labs/countdown-api/go/countdownapi"
)

func fakeSystem(id string, at time.Time, stations []countdownapi.BikeStation,
	vehicles []countdownapi.BikeVehicle) *system {
	return &system{
		config: systemConfig{ID: id},
		info:   countdownapi.BikeSystem{ID: id, Name: id},
		latest: &snapshot{at: at, stations: stations, vehicles: vehicles},
	}
}

func TestNearbyKeepsTheNearest30StationsAnd50Vehicles(t *testing.T) {
	home := at(59.9227, 10.7586)
	var crowded []countdownapi.BikeStation
	var swarm []countdownapi.BikeVehicle
	for i := range 60 {
		crowded = append(crowded, countdownapi.BikeStation{
			SystemID: "crowded", ID: string(rune('A' + i)), Latitude: home.Latitude + 0.0001*float64(i+1), Longitude: home.Longitude,
		})
		swarm = append(swarm, countdownapi.BikeVehicle{
			SystemID: "crowded", Kind: countdownapi.Scooter, Latitude: home.Latitude, Longitude: home.Longitude + 0.0002*float64(i+1),
		})
	}
	// Within 1,000 m, but farther than the crowded system's 30 nearest stations.
	beyond := []countdownapi.BikeStation{{SystemID: "beyond", ID: "far", Latitude: home.Latitude + 0.008, Longitude: home.Longitude}}
	// Out of reach altogether.
	elsewhere := []countdownapi.BikeVehicle{{SystemID: "elsewhere", Kind: countdownapi.Bike, Latitude: 40.758, Longitude: -73.9855}}

	value := nearby(home, []*system{
		fakeSystem("beyond", sixPM, beyond, nil),
		fakeSystem("crowded", sixPM, crowded, swarm),
		fakeSystem("elsewhere", sixPM, nil, elsewhere),
	}, sixPM)

	if len(value.Stations) != maxStations || len(value.Vehicles) != maxVehicles {
		t.Fatalf("got %d stations and %d vehicles, want %d and %d",
			len(value.Stations), len(value.Vehicles), maxStations, maxVehicles)
	}
	if !slices.IsSortedFunc(value.Stations, func(a, b countdownapi.BikeStation) int { return a.Distance - b.Distance }) ||
		!slices.IsSortedFunc(value.Vehicles, func(a, b countdownapi.BikeVehicle) int { return a.Distance - b.Distance }) {
		t.Error("not nearest first")
	}
	if value.Stations[0].ID != "A" || value.Stations[0].Distance != 11 {
		t.Errorf("nearest station %s at %d m, want A at 11 m", value.Stations[0].ID, value.Stations[0].Distance)
	}
	if len(value.Systems) != 1 || value.Systems[0].ID != "crowded" {
		t.Errorf("systems %+v, want only crowded: beyond's only station didn't make the nearest 30", value.Systems)
	}
}

func TestNearbySortsTiesTheSameEveryTime(t *testing.T) {
	home := at(59.9227, 10.7586)
	here := func(system, id string) countdownapi.BikeStation {
		return countdownapi.BikeStation{SystemID: system, ID: id, Latitude: home.Latitude, Longitude: home.Longitude}
	}
	systems := []*system{
		fakeSystem("b", sixPM, []countdownapi.BikeStation{here("b", "2"), here("b", "1")}, nil),
		fakeSystem("a", sixPM, []countdownapi.BikeStation{here("a", "9")}, nil),
	}

	value := nearby(home, systems, sixPM)

	var order []string
	for _, s := range value.Stations {
		order = append(order, s.SystemID+s.ID)
	}
	if want := []string{"a9", "b1", "b2"}; !slices.Equal(order, want) {
		t.Errorf("order %v, want %v", order, want)
	}
}

func TestNearbyWithNothingNearHasEmptyListsAndNow(t *testing.T) {
	value := nearby(at(51.4893, -0.0997), []*system{fakeSystem("nyc", sixPM.Add(-time.Minute), nil, []countdownapi.BikeVehicle{
		{SystemID: "nyc", Kind: countdownapi.Bike, Latitude: 40.758, Longitude: -73.9855},
	})}, sixPM)

	if value.Systems == nil || value.Stations == nil || value.Vehicles == nil {
		t.Errorf("want empty lists, which JSON writes as [], not nil, which it writes as null: %+v", value)
	}
	if !value.FetchedAt.Equal(sixPM) {
		t.Errorf("fetched_at %s, want now, %s", value.FetchedAt, sixPM)
	}
}
