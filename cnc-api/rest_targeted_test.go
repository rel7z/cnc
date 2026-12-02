package cnc

import (
	"bytes"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
)

func TestRESTTargetedWorkerAndWholeBinary(t *testing.T) {
	s := NewServer(&ServerConfig{DataDir: t.TempDir()})
	for _, id := range []string{"selected", "untouched"} {
		s.workers[id] = &Worker{ID: id, Status: WorkerStatusOnline}
	}
	source := filepath.Join(t.TempDir(), "agent.tar.gz")
	data := append([]byte{0, 1, 2, 255}, bytes.Repeat([]byte("binary\x00\n"), 10000)...)
	if err := os.WriteFile(source, data, 0600); err != nil {
		t.Fatal(err)
	}
	job, err := s.submitTargetedJob(targetedJobRequest{Command: "true", WorkerIDs: []string{"selected"}, InputFile: source})
	if err != nil {
		t.Fatal(err)
	}
	if job.TotalTasks != 1 {
		t.Fatalf("tasks=%d", job.TotalTasks)
	}
	task := s.tasks[s.jobTasks[job.ID][0]]
	if task.AssignedTo != "selected" {
		t.Fatal("wrong worker")
	}
	os.WriteFile(source, []byte("changed after submission"), 0600)
	mux := http.NewServeMux()
	s.registerTargetedRoutes(mux)
	request := httptest.NewRequest("GET", task.Payload["download_url"].(string), nil)
	request.RemoteAddr = "10.104.0.3:12345"
	s.config.LocalAdminOnly = true
	s.config.HTTPAddr = "10.104.0.10:8080"
	response := httptest.NewRecorder()
	s.localAdminMiddleware(mux).ServeHTTP(response, request)
	actual, _ := io.ReadAll(response.Result().Body)
	if response.Code != 200 || !bytes.Equal(actual, data) {
		t.Fatalf("input changed, split, or corrupted: status %d", response.Code)
	}
	if _, err := s.submitTargetedJob(targetedJobRequest{Command: "true", WorkerIDs: []string{"missing"}}); err == nil {
		t.Fatal("accepted unknown worker")
	}
	if _, err := s.submitTargetedJob(targetedJobRequest{Command: "true", WorkerIDs: []string{"selected", "selected"}}); err == nil {
		t.Fatal("accepted duplicate worker")
	}
}
func TestRESTTargetedSeparateWorkerInputs(t *testing.T) {
	s := NewServer(&ServerConfig{DataDir: t.TempDir()})
	inputs := map[string]string{}
	for _, id := range []string{"one", "two"} {
		s.workers[id] = &Worker{ID: id, Status: WorkerStatusOnline}
		p := filepath.Join(t.TempDir(), id)
		os.WriteFile(p, []byte(id), 0600)
		inputs[id] = p
	}
	job, err := s.submitTargetedJob(targetedJobRequest{Command: "true", WorkerIDs: []string{"one", "two"}, WorkerInputs: inputs})
	if err != nil {
		t.Fatal(err)
	}
	for _, id := range s.jobTasks[job.ID] {
		task := s.tasks[id]
		b, err := os.ReadFile(task.Payload["chunk_path"].(string))
		if err != nil || string(b) != task.AssignedTo {
			t.Fatal("worker-specific inputs crossed")
		}
	}
}
