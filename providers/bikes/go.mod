module github.com/nvor-labs/countdown/providers/bikes

go 1.27.5

require (
	github.com/eclipse/paho.golang v0.24.0
	github.com/nvor-labs/countdown-api v0.0.0-00010101000000-000000000000
	github.com/redis/go-redis/v9 v9.24.1
)

require (
	github.com/apapsch/go-jsonmerge/v2 v2.0.0 // indirect
	github.com/cespare/xxhash/v2 v2.3.0 // indirect
	github.com/google/uuid v1.6.0 // indirect
	github.com/gorilla/websocket v1.5.3 // indirect
	github.com/oapi-codegen/runtime v1.11.0 // indirect
	go.uber.org/atomic v1.12.0 // indirect
	golang.org/x/net v0.64.0 // indirect
	golang.org/x/sys v0.50.0 // indirect
)

// The contract at the commit the api/ submodule records, not a download: what's tested is what's released.
replace github.com/nvor-labs/countdown-api => ../../api
