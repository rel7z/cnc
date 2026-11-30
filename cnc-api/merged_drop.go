package cnc

import (
	"bytes"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"time"
)

func newMergedDropToken() string { return rand.Text() }

func dropNamePart(value string, maxBytes int) string {
	clean := strings.Map(func(r rune) rune {
		if (r >= 'a' && r <= 'z') || (r >= 'A' && r <= 'Z') || (r >= '0' && r <= '9') || r == '-' || r == '_' || r == '.' {
			return r
		}
		return '_'
	}, value)
	return clean[:min(len(clean), maxBytes)]
}

func (s *Server) mergedWorkerAuthorized(r *http.Request) bool {
	workerID := r.Header.Get("X-CNC-Worker")
	s.mu.RLock()
	token := ""
	if worker := s.workers[workerID]; worker != nil && worker.Status != WorkerStatusOffline {
		token = worker.mergedDropToken
	}
	s.mu.RUnlock()
	return token != "" && subtle.ConstantTimeCompare([]byte(r.Header.Get("Authorization")), []byte("Bearer "+token)) == 1
}

func (s *Server) handleMergedDrop(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		w.Header().Set("Allow", "POST")
		http.Error(w, "Method not allowed", http.StatusMethodNotAllowed)
		return
	}
	if !s.mergedWorkerAuthorized(r) {
		http.Error(w, "Invalid worker session", http.StatusUnauthorized)
		return
	}
	workerID := r.Header.Get("X-CNC-Worker")
	name := r.URL.Query().Get("name")
	digest := r.Header.Get("X-CNC-SHA256")
	hashBytes, err := hex.DecodeString(digest)
	if name == "" || strings.HasPrefix(name, ".") || strings.ContainsAny(name, "/\\\x00\r\n") ||
		len(name) > 255 || err != nil || len(hashBytes) != sha256.Size || digest != strings.ToLower(digest) {
		http.Error(w, "Invalid file metadata", http.StatusBadRequest)
		return
	}
	if r.ContentLength < 0 || r.ContentLength > maxUploadSize {
		http.Error(w, "Invalid upload size", http.StatusRequestEntityTooLarge)
		return
	}
	canonical, err := s.mergedWatchOutput(name)
	if err != nil {
		http.Error(w, err.Error(), http.StatusConflict)
		return
	}
	key := sha256.Sum256([]byte(workerID + "\x00" + name + "\x00" + digest))
	receiptDir := filepath.Join(s.config.DataDir, "merged-drop-receipts")
	receipt := filepath.Join(receiptDir, hex.EncodeToString(key[:]))
	if _, err := os.Stat(receipt); err == nil && canonical == "" {
		w.WriteHeader(http.StatusNoContent)
		return
	}

	dir := filepath.Join(s.config.DataDir, "merged")
	if cfg := s.driveConfig(); cfg != nil && cfg.WatchDir != "" {
		dir = ExpandPath(cfg.WatchDir)
	}
	if err := os.MkdirAll(dir, 0755); err != nil {
		http.Error(w, "Merged unavailable", http.StatusInternalServerError)
		return
	}
	temp, err := os.CreateTemp(dir, ".cnc-drop-*")
	if err != nil {
		http.Error(w, "Could not stage file", http.StatusInternalServerError)
		return
	}
	defer os.Remove(temp.Name())
	defer temp.Close()
	hash := sha256.New()
	size, err := io.Copy(io.MultiWriter(temp, hash), io.LimitReader(r.Body, maxUploadSize+1))
	if err != nil || size != r.ContentLength || hex.EncodeToString(hash.Sum(nil)) != digest || r.Context().Err() != nil {
		http.Error(w, "File changed or transfer incomplete", http.StatusBadRequest)
		return
	}
	if err := temp.Sync(); err != nil {
		http.Error(w, "Could not save file", http.StatusInternalServerError)
		return
	}
	if err := temp.Close(); err != nil {
		http.Error(w, "Could not save file", http.StatusInternalServerError)
		return
	}
	ext := filepath.Ext(name)
	output := fmt.Sprintf("drop-%s--%s--%x%s", dropNamePart(workerID, 40),
		dropNamePart(strings.TrimSuffix(name, ext), 95), key, dropNamePart(ext, 32))
	watcherFileMu.Lock()
	if canonical != "" {
		err = publishMergedWatchText(temp.Name(), filepath.Join(dir, canonical), receipt)
	} else {
		err = publishMergedDrop(temp.Name(), filepath.Join(dir, output), receipt, digest)
	}
	watcherFileMu.Unlock()
	if err != nil {
		log.Printf("Merged drop publication failed: %v", err)
		http.Error(w, "Could not publish file", http.StatusInternalServerError)
		return
	}
	if uploader := s.driveUploader(); uploader != nil {
		uploader.NotifyResults()
	}
	w.WriteHeader(http.StatusCreated)
}

func publishMergedDrop(staged, destination, receipt, digest string) error {
	if _, err := os.Stat(receipt); err == nil {
		return nil
	}
	if err := os.MkdirAll(filepath.Dir(receipt), 0700); err != nil {
		return err
	}
	if err := os.Link(staged, destination); err != nil {
		if !errors.Is(err, os.ErrExist) {
			return err
		}
		// A previous attempt may have published before persisting its receipt.
		existing, err := os.Open(destination)
		if err != nil {
			return err
		}
		hash := sha256.New()
		n, err := io.Copy(hash, io.LimitReader(existing, maxUploadSize+1))
		existing.Close()
		if err != nil || n > maxUploadSize || hex.EncodeToString(hash.Sum(nil)) != digest {
			return fmt.Errorf("Merged destination collision: %s", filepath.Base(destination))
		}
	}
	if err := syncEnumDirectory(filepath.Dir(destination)); err != nil {
		return err
	}
	return saveMergedDropReceipt(receipt)
}

func saveMergedDropReceipt(receipt string) error {
	file, err := os.OpenFile(receipt, os.O_CREATE|os.O_WRONLY, 0600)
	if err != nil {
		return err
	}
	syncErr := file.Sync()
	closeErr := file.Close()
	if err := errors.Join(syncErr, closeErr); err != nil {
		return err
	}
	return syncEnumDirectory(filepath.Dir(receipt))
}

// Watch uploads carry a digest prefix in their worker spool name. Resolve the
// remaining suffix against the configured names, never against an arbitrary path.
func (s *Server) mergedWatchOutput(name string) (string, error) {
	prefix, suffix, ok := strings.Cut(name, "--")
	if !ok || !strings.HasPrefix(prefix, "watch-") || len(prefix) != len("watch-")+sha256.Size*2 {
		return "", nil
	}
	if _, err := hex.DecodeString(strings.TrimPrefix(prefix, "watch-")); err != nil {
		return "", nil
	}
	if !strings.EqualFold(filepath.Ext(suffix), ".txt") {
		return "", nil
	}
	cfg, err := s.readMergedWatch()
	if err != nil {
		return "", err
	}
	var matched string
	names := append([]string(nil), cfg.Files...)
	for _, entry := range cfg.Watches {
		names = append(names, entry.Files...)
	}
	for _, candidate := range names {
		if candidate == "" || filepath.Base(candidate) != candidate || strings.HasPrefix(candidate, ".") ||
			strings.ContainsAny(candidate, "/\\") || mergedWatchSuffix(candidate) != suffix {
			continue
		}
		if matched != "" && matched != candidate {
			return "", fmt.Errorf("ambiguous watched filename: %s", suffix)
		}
		matched = candidate
	}
	if matched == "" {
		return "", fmt.Errorf("watch filename is no longer configured: %s", suffix)
	}
	return matched, nil
}

func publishMergedWatchText(staged, destination, receipt string) error {
	if err := os.MkdirAll(filepath.Dir(receipt), 0700); err != nil {
		return err
	}
	mode := os.FileMode(0600)
	if info, err := os.Lstat(destination); err == nil {
		if !info.Mode().IsRegular() {
			return fmt.Errorf("Merged destination is not a regular file")
		}
		mode = info.Mode().Perm()
	} else if !errors.Is(err, os.ErrNotExist) {
		return err
	}
	existing, err := os.ReadFile(destination)
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	incoming, err := os.ReadFile(staged)
	if err != nil {
		return err
	}
	temp, err := os.CreateTemp(filepath.Dir(destination), ".merged-watch-publish-*")
	if err != nil {
		return err
	}
	defer os.Remove(temp.Name())
	defer temp.Close()
	if err := temp.Chmod(mode); err != nil {
		return err
	}
	seen := make(map[string]struct{})
	for _, data := range [][]byte{existing, incoming} {
		for line := range bytes.SplitSeq(data, []byte{'\n'}) {
			line = bytes.TrimSuffix(line, []byte{'\r'})
			if len(line) == 0 {
				continue
			}
			key := string(line)
			if _, duplicate := seen[key]; duplicate {
				continue
			}
			seen[key] = struct{}{}
			if _, err := temp.WriteString(key + "\n"); err != nil {
				return err
			}
		}
	}
	if err := temp.Sync(); err != nil {
		return err
	}
	if err := temp.Close(); err != nil {
		return err
	}
	if err := os.Rename(temp.Name(), destination); err != nil {
		return err
	}
	if err := syncEnumDirectory(filepath.Dir(destination)); err != nil {
		return err
	}
	return saveMergedDropReceipt(receipt)
}

func (w *WorkerAgent) mergedDropDir() string {
	return filepath.Join(w.config.DataDir, "merged-drop")
}

type mergedDropObservation struct {
	info       os.FileInfo
	sent       bool
	retryAfter time.Time
}

func sameDropFile(a, b os.FileInfo) bool {
	return os.SameFile(a, b) && a.Size() == b.Size() && a.ModTime() == b.ModTime()
}

func (w *WorkerAgent) mergedDropLoop() {
	defer w.wg.Done()
	ticker := time.NewTicker(2 * time.Second)
	defer ticker.Stop()
	client := &http.Client{
		Timeout:       2 * time.Minute,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
	observed := map[string]mergedDropObservation{}
	watch := mergedWatchConfig{}
	watched := map[string]mergedDropObservation{}
	var nextWatchConfig time.Time
	for {
		select {
		case <-w.ctx.Done():
			return
		case <-ticker.C:
		}
		w.httpAddrMu.RLock()
		addr, workerID, token := w.serverHTTPAddr, w.mergedDropWorker, w.mergedDropToken
		w.httpAddrMu.RUnlock()
		if token == "" {
			continue
		}
		if time.Now().After(nextWatchConfig) {
			nextWatchConfig = time.Now().Add(5 * time.Second)
			if cfg, err := w.fetchMergedWatch(client, addr, workerID, token); err == nil {
				if cfg.Folder != watch.Folder {
					clear(watched)
				}
				watch = cfg
			}
		}
		watched = w.stageMergedWatch(watch, watched)
		entries, err := os.ReadDir(w.mergedDropDir())
		if err != nil {
			log.Printf("Read Merged drop folder: %v", err)
			continue
		}
		latest := make(map[string]string)
		latestTime := make(map[string]time.Time)
		for _, entry := range entries {
			if !strings.HasPrefix(entry.Name(), "watch-") {
				continue
			}
			_, suffix, ok := strings.Cut(entry.Name(), "--")
			info, err := entry.Info()
			if ok && err == nil && info.Mode().IsRegular() && (latest[suffix] == "" || info.ModTime().After(latestTime[suffix])) {
				latest[suffix], latestTime[suffix] = entry.Name(), info.ModTime()
			}
		}
		current := make(map[string]mergedDropObservation, len(entries))
		for _, entry := range entries {
			if strings.HasPrefix(entry.Name(), ".") || !entry.Type().IsRegular() {
				continue
			}
			info, err := entry.Info()
			if err != nil || !info.Mode().IsRegular() {
				continue
			}
			previous, ok := observed[entry.Name()]
			if !ok || !sameDropFile(previous.info, info) {
				current[entry.Name()] = mergedDropObservation{info: info}
				continue
			}
			_, suffix, watched := strings.Cut(entry.Name(), "--")
			refresh := watched && strings.HasPrefix(entry.Name(), "watch-") && latest[suffix] == entry.Name()
			if (!previous.sent || refresh) && time.Now().After(previous.retryAfter) {
				path := filepath.Join(w.mergedDropDir(), entry.Name())
				if err := w.sendMergedDrop(client, addr, workerID, token, path, info); err != nil {
					log.Printf("Merged drop %q: %v", entry.Name(), err)
					previous.retryAfter = time.Now().Add(15 * time.Second)
				} else {
					previous.sent = true
					previous.retryAfter = time.Now().Add(5 * time.Second)
				}
			}
			current[entry.Name()] = previous
		}
		observed = current
	}
}

func (w *WorkerAgent) sendMergedDrop(client *http.Client, addr, workerID, token, path string, expected os.FileInfo) error {
	if expected.Size() > maxUploadSize {
		return fmt.Errorf("file exceeds the 90 MiB Merged upload limit")
	}
	file, err := os.Open(path)
	if err != nil {
		return err
	}
	defer file.Close()
	info, err := file.Stat()
	if err != nil || !sameDropFile(expected, info) {
		return fmt.Errorf("file changed before upload")
	}
	hash := sha256.New()
	n, err := io.Copy(hash, io.LimitReader(file, expected.Size()+1))
	if err != nil || n != expected.Size() {
		return fmt.Errorf("file changed while reading")
	}
	if _, err := file.Seek(0, io.SeekStart); err != nil {
		return err
	}
	var body io.Reader = file
	if n == 0 {
		body = http.NoBody
	}
	endpoint := addr + "/api/workers/merged-drop?" + url.Values{"name": {filepath.Base(path)}}.Encode()
	req, err := http.NewRequestWithContext(w.ctx, http.MethodPost, endpoint, body)
	if err != nil {
		return err
	}
	req.ContentLength = n
	req.Header.Set("X-CNC-Worker", workerID)
	req.Header.Set("X-CNC-SHA256", hex.EncodeToString(hash.Sum(nil)))
	req.Header.Set("Authorization", "Bearer "+token)
	resp, err := client.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusCreated && resp.StatusCode != http.StatusNoContent {
		return fmt.Errorf("controller returned HTTP %d", resp.StatusCode)
	}
	return nil
}
