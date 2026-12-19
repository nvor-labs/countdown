package main

import (
	"context"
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
	if err := p.cycle(context.Background()); err != nil {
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

	if err := p.cycle(context.Background()); err != nil {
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
	if err := p.cycle(context.Background()); err != nil {
		t.Fatalf("cycle: %v", err)
	}

	feeds.answer("tfl_london", "[]")
	p.now = func() time.Time { return sixPM.Add(time.Minute) }
	if err := p.cycle(context.Background()); err != nil {
		t.Fatalf("cycle: %v", err)
	}

	value := rdb.value(t, trafalgarSquare)
	stationNamed(t, value, "BikePoints_341")
	if !value.FetchedAt.Equal(sixPM) {
		t.Errorf("fetched_at %s, want the last good read's, %s", value.FetchedAt, sixPM)
	}
}
