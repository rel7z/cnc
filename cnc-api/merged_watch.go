package cnc

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"time"
)

type mergedWatchEntry struct {
	Folder string   `json:"folder"`
	Files  []string `json:"files"`
}

type mergedWatchConfig struct {
	Watches []mergedWatchEntry `json:"watches,omitempty"`
	Folder  string             `json:"folder"`
	Files   []string           `json:"files"`
}

func (s *Server) readMergedWatch() (mergedWatchConfig, error) {
	var cfg mergedWatchConfig
	data, err := os.ReadFile(filepath.Join(s.config.DataDir, "merged-watch.json"))
	if errors.Is(err, os.ErrNotExist) {
		return cfg, nil
	}
	if err != nil {
		return cfg, err
	}
	err = json.Unmarshal(data, &cfg)
	return cfg, err
}

func (s *Server) handleMergedWatchConfig(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	if r.Method == http.MethodGet {
		s.writeMergedWatch(w)
		return
	}
	if r.Method != http.MethodPut {
		w.Header().Set("Allow", "GET, PUT")
		http.Error(w, "Method not allowed", http.StatusMethodNotAllowed)
		return
	}
	var cfg mergedWatchConfig
	decoder := json.NewDecoder(http.MaxBytesReader(w, r.Body, 32<<10))
	decoder.DisallowUnknownFields()
	if decoder.Decode(&cfg) != nil || decoder.Decode(new(any)) != io.EOF {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "Invalid watch configuration."})
		return
	}
	if len(cfg.Watches) > 0 {
		if cfg.Folder != "" || len(cfg.Files) > 0 || len(cfg.Watches) > 32 {
			writeJSON(w, http.StatusBadRequest, map[string]string{"error": "Use either watches (up to 32 folders) or the legacy folder/files configuration."})
			return
		}
		seen := map[string]bool{}
		for i := range cfg.Watches {
			entry := &cfg.Watches[i]
			entry.Folder = strings.TrimSpace(entry.Folder)
			if !filepath.IsAbs(entry.Folder) || strings.ContainsAny(entry.Folder, "\x00\r\n") || len(entry.Files) == 0 || len(entry.Files) > 64 {
				writeJSON(w, http.StatusBadRequest, map[string]string{"error": "Each watch needs an absolute folder and 1–64 filenames."})
				return
			}
			entry.Folder = filepath.Clean(entry.Folder)
			if seen[entry.Folder] {
				writeJSON(w, http.StatusBadRequest, map[string]string{"error": "Each folder may appear only once."})
				return
			}
			seen[entry.Folder] = true
			names := []string{}
			unique := map[string]bool{}
			for _, name := range entry.Files {
				if name == "" || strings.HasPrefix(name, ".") || strings.ContainsAny(name, "/\\\x00\r\n") || len(name) > 255 {
					writeJSON(w, http.StatusBadRequest, map[string]string{"error": "Enter filenames only, without directories or leading dots."})
					return
				}
				if !unique[name] {
					names = append(names, name)
					unique[name] = true
				}
			}
			entry.Files = names
		}
	}
	cfg.Folder = strings.TrimSpace(cfg.Folder)
	if (cfg.Folder == "") != (len(cfg.Files) == 0) || len(cfg.Files) > 64 ||
		(cfg.Folder != "" && (!filepath.IsAbs(cfg.Folder) || strings.ContainsAny(cfg.Folder, "\x00\r\n"))) {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "Enter an absolute folder and 1–64 filenames, or clear both to turn off the watch."})
		return
	}
	seen := make(map[string]bool, len(cfg.Files))
	names := make([]string, 0, len(cfg.Files))
	for _, name := range cfg.Files {
		if name == "" || strings.HasPrefix(name, ".") || strings.ContainsAny(name, "/\\\x00\r\n") || len(name) > 255 {
			writeJSON(w, http.StatusBadRequest, map[string]string{"error": "Enter filenames only, without directories or leading dots."})
			return
		}
		if !seen[name] {
			names = append(names, name)
			seen[name] = true
		}
	}
	cfg.Files = names
	if cfg.Folder != "" {
		cfg.Folder = filepath.Clean(cfg.Folder)
	}
	if err := s.saveMergedWatch(cfg); err != nil {
		log.Printf("Save Merged watch config: %v", err)
		writeJSON(w, http.StatusInternalServerError, map[string]string{"error": "Could not save the watch configuration."})
		return
	}
	writeJSON(w, http.StatusOK, cfg)
}

func (s *Server) saveMergedWatch(cfg mergedWatchConfig) error {
	dir := s.config.DataDir
	file, err := os.CreateTemp(dir, ".merged-watch-*")
	if err != nil {
		return err
	}
	defer os.Remove(file.Name())
	defer file.Close()
	if err := json.NewEncoder(file).Encode(cfg); err != nil {
		return err
	}
	if err := file.Sync(); err != nil {
		return err
	}
	if err := file.Close(); err != nil {
		return err
	}
	if err := os.Rename(file.Name(), filepath.Join(dir, "merged-watch.json")); err != nil {
		return err
	}
	return syncEnumDirectory(dir)
}

func (s *Server) writeMergedWatch(w http.ResponseWriter) {
	cfg, err := s.readMergedWatch()
	if err != nil {
		writeJSON(w, http.StatusInternalServerError, map[string]string{"error": "Could not read the watch configuration."})
		return
	}
	writeJSON(w, http.StatusOK, cfg)
}

func (s *Server) handleWorkerMergedWatch(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	if !s.mergedWorkerAuthorized(r) {
		http.Error(w, "Invalid worker session", http.StatusUnauthorized)
		return
	}
	s.writeMergedWatch(w)
}

func (w *WorkerAgent) fetchMergedWatch(client *http.Client, addr, workerID, token string) (mergedWatchConfig, error) {
	var cfg mergedWatchConfig
	ctx, cancel := context.WithTimeout(w.ctx, 5*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, addr+"/api/workers/merged-watch", nil)
	if err != nil {
		return cfg, err
	}
	req.Header.Set("X-CNC-Worker", workerID)
	req.Header.Set("Authorization", "Bearer "+token)
	response, err := client.Do(req)
	if err != nil {
		return cfg, err
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusOK {
		return cfg, fmt.Errorf("watch configuration HTTP %d", response.StatusCode)
	}
	err = json.NewDecoder(io.LimitReader(response.Body, 32<<10)).Decode(&cfg)
	return cfg, err
}

func (w *WorkerAgent) stageMergedWatch(cfg mergedWatchConfig, observed map[string]mergedDropObservation) map[string]mergedDropObservation {
	if len(cfg.Watches) == 0 {
		return w.stageMergedWatchEntry(mergedWatchEntry{Folder: cfg.Folder, Files: cfg.Files}, observed)
	}
	current := map[string]mergedDropObservation{}
	for _, entry := range cfg.Watches {
		prefix := entry.Folder + "\x00"
		previous := map[string]mergedDropObservation{}
		for _, name := range entry.Files {
			if value, ok := observed[prefix+name]; ok {
				previous[name] = value
			}
		}
		for name, value := range w.stageMergedWatchEntry(entry, previous) {
			current[prefix+name] = value
		}
	}
	return current
}

func (w *WorkerAgent) stageMergedWatchEntry(cfg mergedWatchEntry, observed map[string]mergedDropObservation) map[string]mergedDropObservation {
	current := make(map[string]mergedDropObservation, len(cfg.Files))
	if cfg.Folder == "" {
		return current
	}
	root, err := os.OpenRoot(cfg.Folder)
	if err != nil {
		return current
	}
	defer root.Close()
	sourceDir, err := root.Stat(".")
	if err != nil {
		return current
	}
	if dropDir, err := os.Stat(w.mergedDropDir()); err == nil && os.SameFile(sourceDir, dropDir) {
		return current
	}
	for _, name := range cfg.Files {
		info, err := root.Lstat(name)
		if err != nil || !info.Mode().IsRegular() {
			continue
		}
		previous, ok := observed[name]
		if !ok || !sameDropFile(previous.info, info) {
			current[name] = mergedDropObservation{info: info}
			continue
		}
		if !previous.sent && time.Now().After(previous.retryAfter) {
			if err := w.copyMergedWatchFile(root, name, info); err != nil {
				log.Printf("Merged watch %q: %v", name, err)
				previous.retryAfter = time.Now().Add(15 * time.Second)
			} else {
				previous.sent = true
			}
		}
		current[name] = previous
	}
	return current
}

func (w *WorkerAgent) copyMergedWatchFile(root *os.Root, name string, expected os.FileInfo) error {
	if expected.Size() > maxUploadSize {
		return fmt.Errorf("file exceeds the 90 MiB Merged upload limit")
	}
	src, err := root.Open(name)
	if err != nil {
		return err
	}
	defer src.Close()
	info, err := src.Stat()
	if err != nil || !sameDropFile(expected, info) {
		return fmt.Errorf("file changed before staging")
	}
	dir := w.mergedDropDir()
	temp, err := os.CreateTemp(dir, ".merged-watch-*")
	if err != nil {
		return err
	}
	defer os.Remove(temp.Name())
	defer temp.Close()
	hash := sha256.New()
	io.WriteString(hash, root.Name()+"\x00"+name+"\x00")
	size, err := io.Copy(io.MultiWriter(temp, hash), io.LimitReader(src, expected.Size()+1))
	info, statErr := src.Stat()
	if err != nil || statErr != nil || size != expected.Size() || !sameDropFile(expected, info) {
		return fmt.Errorf("file changed while staging")
	}
	if err := temp.Sync(); err != nil {
		return err
	}
	if err := temp.Close(); err != nil {
		return err
	}
	dest := fmt.Sprintf("watch-%x--%s", hash.Sum(nil), mergedWatchSuffix(name))
	if err := os.Link(temp.Name(), filepath.Join(dir, dest)); err != nil && !errors.Is(err, os.ErrExist) {
		return err
	}
	return syncEnumDirectory(dir)
}

func mergedWatchSuffix(name string) string {
	ext := filepath.Ext(name)
	return dropNamePart(strings.TrimSuffix(name, ext), 95) + dropNamePart(ext, 32)
}
