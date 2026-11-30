package cnc

import (
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestMergedWatchStagesSelectedStableFiles(t *testing.T) {
	data, source := t.TempDir(), t.TempDir()
	s := &Server{config: &ServerConfig{DataDir: data}}
	r := httptest.NewRecorder()
	body := `{"folder":"` + source + `","files":["report.bin","report.bin","later.txt"]}`
	s.handleMergedWatchConfig(r, httptest.NewRequest(http.MethodPut, "/api/config/merged-watch", strings.NewReader(body)))
	if r.Code != http.StatusOK {
		t.Fatal(r.Code, r.Body.String())
	}
	cfg, err := s.readMergedWatch()
	if err != nil || cfg.Folder != source || len(cfg.Files) != 2 {
		t.Fatalf("bad saved config: %+v, %v", cfg, err)
	}
	w := &WorkerAgent{config: &WorkerConfig{DataDir: data}}
	if err := os.Mkdir(w.mergedDropDir(), 0700); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"report.bin", "unselected.txt"} {
		if err := os.WriteFile(filepath.Join(source, name), []byte("\x00test"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	observed := w.stageMergedWatch(cfg, nil)
	w.stageMergedWatch(cfg, observed)
	entries, err := os.ReadDir(w.mergedDropDir())
	if err != nil || len(entries) != 1 || !strings.HasSuffix(entries[0].Name(), "--report.bin") {
		t.Fatalf("unexpected staged files: %v, %v", entries, err)
	}
	bytes, err := os.ReadFile(filepath.Join(w.mergedDropDir(), entries[0].Name()))
	if err != nil || string(bytes) != "\x00test" {
		t.Fatalf("unexpected staged bytes: %q, %v", bytes, err)
	}
	if _, err := os.Stat(filepath.Join(source, "report.bin")); err != nil {
		t.Fatal(err)
	}
}

func TestMergedWatchMultipleDirectories(t *testing.T) {
	data, a, b := t.TempDir(), t.TempDir(), t.TempDir()
	s := &Server{config: &ServerConfig{DataDir: data}}
	body := `{"watches":[{"folder":"` + a + `","files":["same.txt"]},{"folder":"` + b + `","files":["same.txt"]}]}`
	recorder := httptest.NewRecorder()
	s.handleMergedWatchConfig(recorder, httptest.NewRequest(http.MethodPut, "/api/config/merged-watch", strings.NewReader(body)))
	if recorder.Code != 200 {
		t.Fatal(recorder.Body.String())
	}
	cfg, err := s.readMergedWatch()
	if err != nil || len(cfg.Watches) != 2 {
		t.Fatal(cfg, err)
	}
	w := &WorkerAgent{config: &WorkerConfig{DataDir: data}}
	os.Mkdir(w.mergedDropDir(), 0700)
	os.WriteFile(filepath.Join(a, "same.txt"), []byte("first"), 0600)
	os.WriteFile(filepath.Join(b, "same.txt"), []byte("second"), 0600)
	observed := w.stageMergedWatch(cfg, nil)
	observed = w.stageMergedWatch(cfg, observed)
	w.stageMergedWatch(cfg, observed)
	entries, err := os.ReadDir(w.mergedDropDir())
	if err != nil || len(entries) != 2 {
		t.Fatal(entries, err)
	}
	contents := map[string]bool{}
	for _, entry := range entries {
		data, err := os.ReadFile(filepath.Join(w.mergedDropDir(), entry.Name()))
		if err != nil {
			t.Fatal(err)
		}
		contents[string(data)] = true
		if output, err := s.mergedWatchOutput(entry.Name()); err != nil || output != "same.txt" {
			t.Fatalf("publication route %q: %v", output, err)
		}
	}
	if !contents["first"] || !contents["second"] {
		t.Fatal(contents)
	}
}

func TestMergedWatchRejectsInvalidMultipleDirectories(t *testing.T) {
	s := &Server{config: &ServerConfig{DataDir: t.TempDir()}}
	for _, body := range []string{`{"watches":[{"folder":"relative","files":["a.txt"]}]}`, `{"watches":[{"folder":"/tmp/a","files":["../x"]}]}`, `{"watches":[{"folder":"/tmp/a","files":[]}]}`, `{"watches":[{"folder":"/tmp/a","files":["a"]},{"folder":"/tmp/a/.","files":["b"]}]}`, `{"folder":"/tmp/a","files":["a"],"watches":[{"folder":"/tmp/b","files":["b"]}]}`} {
		r := httptest.NewRecorder()
		s.handleMergedWatchConfig(r, httptest.NewRequest(http.MethodPut, "/api/config/merged-watch", strings.NewReader(body)))
		if r.Code != 400 {
			t.Fatalf("accepted %s: %d", body, r.Code)
		}
	}
}
