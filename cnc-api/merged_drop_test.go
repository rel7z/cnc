package cnc

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestMergedDropWorkerFilesAndReplay(t *testing.T) {
	central := t.TempDir()
	merged := filepath.Join(central, "watch")
	s := &Server{
		config: &ServerConfig{DataDir: central, LocalAdminOnly: true, GDrive: &GDriveWrapper{WatchDir: merged}},
		workers: map[string]*Worker{
			"one": {ID: "one", Status: WorkerStatusOnline, mergedDropToken: "token-one"},
			"two": {ID: "two", Status: WorkerStatusOnline, mergedDropToken: "token-two"},
		},
	}
	server := httptest.NewServer(s.localAdminMiddleware(http.HandlerFunc(s.handleMergedDrop)))
	defer server.Close()
	worker := &WorkerAgent{ctx: context.Background()}
	path := filepath.Join(t.TempDir(), "same.bin")
	send := func(id, token, payload string) error {
		t.Helper()
		if err := os.WriteFile(path, []byte(payload), 0600); err != nil {
			t.Fatal(err)
		}
		info, err := os.Stat(path)
		if err != nil {
			t.Fatal(err)
		}
		return worker.sendMergedDrop(server.Client(), server.URL, id, token, path, info)
	}
	for _, id := range []string{"one", "two"} {
		if err := send(id, "token-"+id, "\x00same"); err != nil {
			t.Fatal(err)
		}
	}
	if err := send("one", "token-one", "\xffnew"); err != nil {
		t.Fatal(err)
	}
	if err := send("one", "token-two", "unauthorized"); err == nil {
		t.Fatal("accepted another worker's token")
	}
	entries, err := os.ReadDir(merged)
	if err != nil || len(entries) != 3 {
		t.Fatalf("expected three separate files, got %v, %v", entries, err)
	}
	counts := map[string]int{}
	for _, entry := range entries {
		content, err := os.ReadFile(filepath.Join(merged, entry.Name()))
		if err != nil {
			t.Fatal(err)
		}
		counts[string(content)]++
		// Model the existing uploader removing the local copy after a successful sync.
		if err := os.Remove(filepath.Join(merged, entry.Name())); err != nil {
			t.Fatal(err)
		}
	}
	if counts["\x00same"] != 2 || counts["\xffnew"] != 1 {
		t.Fatalf("unexpected content counts: %v", counts)
	}
	if err := send("one", "token-one", "\x00same"); err != nil {
		t.Fatal(err)
	}
	entries, err = os.ReadDir(merged)
	if err != nil || len(entries) != 0 {
		t.Fatalf("replay republished a previously acknowledged file: %v, %v", entries, err)
	}
}

func TestMergedWatchCombinesWorkerTextSnapshots(t *testing.T) {
	dir := t.TempDir()
	creates, updates := 0, 0
	uploader := restoreFixture(t, func(r *http.Request) (*http.Response, error) {
		if query := r.URL.Query().Get("q"); query != "" {
			if !strings.Contains(query, "name = 'my results.txt'") {
				t.Errorf("Drive lookup used the wrong filename: %q", query)
			}
			if creates == 0 {
				return restoreResponse(r, `{"files":[]}`), nil
			}
			return restoreResponse(r, `{"files":[{"id":"canonical"}]}`), nil
		}
		switch r.Method {
		case http.MethodPost:
			creates++
		case http.MethodPatch:
			if !strings.HasSuffix(r.URL.Path, "/canonical") {
				t.Errorf("updated the wrong Drive file: %s", r.URL.Path)
			}
			updates++
		case http.MethodGet:
			return restoreResponse(r, "first\nshared\n"), nil
		}
		return restoreResponse(r, `{"id":"canonical"}`), nil
	})
	s := &Server{
		config: &ServerConfig{DataDir: dir},
		workers: map[string]*Worker{
			"one": {ID: "one", Status: WorkerStatusOnline, mergedDropToken: "token-one"},
			"two": {ID: "two", Status: WorkerStatusOnline, mergedDropToken: "token-two"},
		},
	}
	if err := s.saveMergedWatch(mergedWatchConfig{Folder: "/watch", Files: []string{"my results.txt"}}); err != nil {
		t.Fatal(err)
	}
	server := httptest.NewServer(http.HandlerFunc(s.handleMergedDrop))
	defer server.Close()
	worker := &WorkerAgent{ctx: context.Background()}
	spool := t.TempDir()
	merged := filepath.Join(dir, "merged")
	for i, upload := range []struct{ id, data string }{
		{"one", "first\nshared\n"}, {"two", "shared\r\nsecond\n"}, {"one", "first\nshared\n"},
	} {
		path := filepath.Join(spool, fmt.Sprintf("watch-%064x--my_results.txt", i))
		if err := os.WriteFile(path, []byte(upload.data), 0600); err != nil {
			t.Fatal(err)
		}
		info, err := os.Stat(path)
		if err != nil {
			t.Fatal(err)
		}
		if err := worker.sendMergedDrop(server.Client(), server.URL, upload.id, "token-"+upload.id, path, info); err != nil {
			t.Fatal(err)
		}
		if i < 2 {
			if err := uploader.syncFile(filepath.Join(merged, "my results.txt"), "my results.txt", ""); err != nil {
				t.Fatal(err)
			}
		}
	}
	if creates != 1 || updates != 1 {
		t.Fatalf("expected one Drive create and one update, got %d and %d", creates, updates)
	}
	entries, err := os.ReadDir(merged)
	if err != nil || len(entries) != 1 || entries[0].Name() != "my results.txt" {
		t.Fatalf("expected one canonical file: %v, %v", entries, err)
	}
	data, err := os.ReadFile(filepath.Join(merged, "my results.txt"))
	if err != nil || string(data) != "first\nshared\nsecond\n" {
		t.Fatalf("incorrect combined contents: %q, %v", data, err)
	}
}

func TestMergedWatchPublishesEmptyFile(t *testing.T) {
	dir := t.TempDir()
	staged := filepath.Join(dir, "empty")
	destination := filepath.Join(dir, "results.txt")
	receipt := filepath.Join(dir, "receipts", "empty")
	if err := os.WriteFile(staged, nil, 0600); err != nil {
		t.Fatal(err)
	}
	if err := publishMergedWatchText(staged, destination, receipt); err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(destination)
	if err != nil || info.Size() != 0 {
		t.Fatalf("expected a published zero-byte file: %v, %v", info, err)
	}
	if err := os.Remove(destination); err != nil {
		t.Fatal(err)
	}
	if err := publishMergedWatchText(staged, destination, receipt); err != nil {
		t.Fatal(err)
	}
	if info, err := os.Stat(destination); err != nil || info.Size() != 0 {
		t.Fatal("previous receipt prevented recreating the empty file")
	}
	if err := os.WriteFile(staged, []byte("new line\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := publishMergedWatchText(staged, destination, receipt+"-changed"); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(destination)
	if err != nil || string(data) != "new line\n" {
		t.Fatalf("empty file did not receive subsequent update: %q, %v", data, err)
	}
}
