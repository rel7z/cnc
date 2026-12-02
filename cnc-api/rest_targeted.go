package cnc

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"
)

type targetedJobRequest struct {
	Name           string            `json:"name"`
	Command        string            `json:"command"`
	WorkerIDs      []string          `json:"worker_ids"`
	InputFile      string            `json:"input_file"`
	WorkerInputs   map[string]string `json:"worker_inputs"`
	TimeoutSeconds int               `json:"timeout_seconds"`
}

func (s *Server) registerTargetedRoutes(mux *http.ServeMux) {
	mux.HandleFunc("GET /api/jobs/targeted-capabilities", func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, 200, map[string]any{"version": 1, "worker_ids": true, "whole_inputs": true, "worker_inputs": true, "max_workers": 64})
	})
	mux.HandleFunc("POST /api/jobs/targeted", s.handleTargetedJob)
	mux.HandleFunc("GET /api/jobs/targeted-input/", s.handleTargetedInput)
}

func (s *Server) handleTargetedJob(w http.ResponseWriter, r *http.Request) {
	r.Body = http.MaxBytesReader(w, r.Body, 256<<10)
	var request targetedJobRequest
	if err := json.NewDecoder(r.Body).Decode(&request); err != nil {
		http.Error(w, "Invalid targeted job JSON", 400)
		return
	}
	job, err := s.submitTargetedJob(request)
	if err != nil {
		http.Error(w, err.Error(), 400)
		return
	}
	writeJSON(w, http.StatusCreated, map[string]any{"job_id": job.ID, "total_tasks": job.TotalTasks, "status": job.Status})
}

// Inputs are copied whole into an immutable job snapshot. Worker input handling
// retains the bytes under /root as well as the isolated task workspace.
func copyTargetedInput(source, destination string) error {
	info, err := os.Lstat(source)
	if err != nil {
		return err
	}
	if !info.Mode().IsRegular() || info.Size() > 90<<20 {
		return fmt.Errorf("input must be a regular file no larger than 90 MiB")
	}
	in, err := os.Open(source)
	if err != nil {
		return err
	}
	defer in.Close()
	out, err := os.OpenFile(destination, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
	if err != nil {
		return err
	}
	defer out.Close()
	n, err := io.Copy(out, io.LimitReader(in, info.Size()+1))
	if err != nil {
		return err
	}
	if n != info.Size() {
		return fmt.Errorf("input changed while snapshotting")
	}
	return out.Sync()
}

func (s *Server) submitTargetedJob(request targetedJobRequest) (*Job, error) {
	if strings.TrimSpace(request.Command) == "" || len(request.Command) > 128<<10 {
		return nil, fmt.Errorf("command is required and limited to 128 KiB")
	}
	if len(request.WorkerIDs) == 0 || len(request.WorkerIDs) > 64 {
		return nil, fmt.Errorf("select 1..64 worker_ids")
	}
	if request.TimeoutSeconds == 0 {
		request.TimeoutSeconds = 300
	}
	if request.TimeoutSeconds < 1 || request.TimeoutSeconds > 3600 {
		return nil, fmt.Errorf("timeout_seconds must be 1..3600")
	}
	if request.InputFile != "" && len(request.WorkerInputs) > 0 {
		return nil, fmt.Errorf("use input_file or worker_inputs, not both")
	}
	ids := append([]string(nil), request.WorkerIDs...)
	sort.Strings(ids)
	s.mu.Lock()
	for i, id := range ids {
		if i > 0 && id == ids[i-1] {
			s.mu.Unlock()
			return nil, fmt.Errorf("duplicate worker_id")
		}
		worker := s.workers[id]
		if worker == nil || (worker.Status != WorkerStatusOnline && worker.Status != WorkerStatusBusy) {
			s.mu.Unlock()
			return nil, fmt.Errorf("worker %q is not online", id)
		}
	}
	selected := map[string]bool{}
	for _, id := range ids {
		selected[id] = true
	}
	for id := range request.WorkerInputs {
		if !selected[id] {
			s.mu.Unlock()
			return nil, fmt.Errorf("worker_inputs includes an unselected worker")
		}
	}
	s.jobCounter++
	jobID := fmt.Sprintf("job_%d_%d", time.Now().Unix(), s.jobCounter)
	s.mu.Unlock()
	dir := filepath.Join(s.config.DataDir, "rest-inputs", jobID)
	if err := os.MkdirAll(dir, 0700); err != nil {
		return nil, err
	}
	published := false
	defer func() {
		if !published {
			os.RemoveAll(dir)
		}
	}()
	tasks := make([]*Task, 0, len(ids))
	now := time.Now()
	for i, id := range ids {
		payload := map[string]interface{}{"command": request.Command, "timeout_seconds": float64(request.TimeoutSeconds), "rest_targeted": true}
		input := request.InputFile
		if len(request.WorkerInputs) > 0 {
			var exists bool
			input, exists = request.WorkerInputs[id]
			if !exists || input == "" {
				return nil, fmt.Errorf("worker_inputs must cover every selected worker")
			}
		}
		if input != "" {
			name := filepath.Base(input)
			if name == "." || name == ".." || len(name) > 200 {
				return nil, fmt.Errorf("invalid input filename")
			}
			workerDir := filepath.Join(dir, fmt.Sprint(i))
			if err := os.Mkdir(workerDir, 0700); err != nil {
				return nil, err
			}
			snapshot := filepath.Join(workerDir, name)
			if err := copyTargetedInput(input, snapshot); err != nil {
				return nil, fmt.Errorf("snapshot input: %w", err)
			}
			payload["download_url"] = fmt.Sprintf("/api/jobs/targeted-input/%s/%d", jobID, i)
			payload["dest_name"] = name
			payload["chunk_path"] = snapshot
		}
		tasks = append(tasks, &Task{ID: fmt.Sprintf("task_%s_%d", jobID, i), JobID: jobID, Type: "shell", Payload: payload, Status: TaskStatusPending, AssignedTo: id, CreatedAt: now})
	}
	if request.Name == "" {
		request.Name = "REST targeted deployment"
	}
	job := &Job{ID: jobID, Name: request.Name, Command: request.Command, Mode: JobModeBroadcast, Workers: len(ids), TimeoutSeconds: request.TimeoutSeconds, TotalTasks: len(ids), Status: "running", CreatedAt: now, StartedAt: &now}
	s.mu.Lock()
	for _, id := range ids {
		worker := s.workers[id]
		if worker == nil || (worker.Status != WorkerStatusOnline && worker.Status != WorkerStatusBusy) {
			s.mu.Unlock()
			return nil, fmt.Errorf("worker became unavailable before dispatch")
		}
	}
	s.jobs[jobID] = job
	taskIDs := make([]string, 0, len(tasks))
	for _, task := range tasks {
		s.tasks[task.ID] = task
		taskIDs = append(taskIDs, task.ID)
	}
	s.jobTasks[jobID] = taskIDs
	copyJob := *job
	s.mu.Unlock()
	published = true
	s.broadcast(SSEEvent{Type: SSEEventJob, Payload: copyJob})
	for _, task := range tasks {
		s.broadcast(SSEEvent{Type: SSEEventTask, Payload: *task})
		select {
		case s.taskQueue <- task:
		default:
			go func(t *Task) { s.taskQueue <- t }(task)
		}
	}
	return &copyJob, nil
}

func (s *Server) handleTargetedInput(w http.ResponseWriter, r *http.Request) {
	parts := strings.Split(strings.TrimPrefix(r.URL.Path, "/api/jobs/targeted-input/"), "/")
	if len(parts) != 2 {
		http.NotFound(w, r)
		return
	}
	taskID := "task_" + parts[0] + "_" + parts[1]
	s.mu.RLock()
	task := s.tasks[taskID]
	path := ""
	if task != nil && task.JobID == parts[0] && task.Payload["rest_targeted"] == true {
		path, _ = task.Payload["chunk_path"].(string)
	}
	s.mu.RUnlock()
	root, err := filepath.Abs(filepath.Join(s.config.DataDir, "rest-inputs"))
	if err != nil {
		http.NotFound(w, r)
		return
	}
	absolute, err := filepath.Abs(path)
	if path == "" || err != nil || !strings.HasPrefix(absolute, root+string(filepath.Separator)) {
		http.NotFound(w, r)
		return
	}
	http.ServeFile(w, r, path)
}
