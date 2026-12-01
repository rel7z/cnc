package cnc

import "sort"

// Bootstrap state must fit a forwarding tunnel. Historical job details remain
// available through /api/jobs/{id}/tasks; this does not remove stored tasks.
const dashboardTaskLimit = 100

// Caller holds s.mu for reading. Sorting a separate slice leaves storage intact.
func (s *Server) dashboardTasksLocked(limit int) []*Task {
	tasks := make([]*Task, 0, len(s.tasks))
	for _, task := range s.tasks {
		tasks = append(tasks, task)
	}
	sort.Slice(tasks, func(i, j int) bool {
		if tasks[i].CreatedAt.Equal(tasks[j].CreatedAt) {
			return tasks[i].ID < tasks[j].ID
		}
		return tasks[i].CreatedAt.After(tasks[j].CreatedAt)
	})
	if limit > 0 && len(tasks) > limit {
		tasks = tasks[:limit]
	}
	for i, task := range tasks {
		copy := *task
		tasks[i] = &copy
	}
	return tasks
}

// Realtime events carry bounded previews. Stored tasks and detail APIs retain
// full output; reconnecting clients must not retransmit megabytes of old logs.
func dashboardTaskSummary(task *Task) *Task {
	if task == nil {
		return nil
	}
	summary := *task
	summary.Payload = nil
	summary.Error = dashboardPreview(task.Error, 1024)
	if task.Result != nil {
		result := *task.Result
		result.Stdout = dashboardPreview(result.Stdout, 4096)
		result.Stderr = dashboardPreview(result.Stderr, 4096)
		summary.Result = &result
	}
	return &summary
}

func dashboardPreview(value string, limit int) string {
	if len(value) <= limit {
		return value
	}
	return "[Preview truncated; full output is available in job details]\n" + value[len(value)-limit:]
}
