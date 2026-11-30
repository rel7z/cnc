# Merged Watch

Open **Server → Merged Watch**, choose **Add folder**, and specify the worker folder and filenames for each entry. Save applies the list to all connected workers. Use **Disable watch** to clear the list. Existing single-folder settings remain readable.

Each entry accepts an absolute directory and 1–64 filenames. Up to 32 directories may be configured. Duplicate directory entries are rejected. Missing directories do not prevent other entries from syncing. Source files are retained. Same-named TXT files from different directories contribute to the same Merged filename through the existing deduplicating publication path; worker observations remain independent for each source directory.

Authenticated `PUT /api/config/merged-watch` example:

```json
{"watches":[{"folder":"/root/results","files":["x.txt"]},{"folder":"/root/reports","files":["report.txt"]}]}
```

Send `{"watches":[]}` to disable. Legacy `{"folder":"/root/results","files":["x.txt"]}` remains accepted. Do not combine legacy fields with a nonempty watch list.
