"use client";

import { type FormEvent, useEffect, useState } from "react";

const endpoint = "/api/config/merged-watch";
type WatchEntry = { folder: string; files: string[] | null };
type WatchConfig = { folder?: string; files?: string[] | null; watches?: WatchEntry[] };
type Row = { folder: string; files: string };
const rowsFrom = (config: WatchConfig): Row[] => (config.watches?.length ? config.watches : config.folder ? [{folder: config.folder, files: config.files ?? []}] : []).map(entry => ({folder: entry.folder, files: entry.files?.join("\n") ?? ""}));

export function MergedWatchPanel() {
  const [rows, setRows] = useState<Row[]>([{folder: "", files: ""}]);
  const [active, setActive] = useState<boolean | null>(null);
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    async function load() {
      try {
        const response = await fetch(endpoint, { cache: "no-store", signal: controller.signal });
        if (!response.ok) throw new Error();
        const config: WatchConfig = await response.json();
        const loaded = rowsFrom(config);
        setRows(loaded.length ? loaded : [{folder: "", files: ""}]);
        setActive(loaded.length > 0);
      } catch {
        if (!controller.signal.aborted) setError("Could not load Merged Watch settings.");
      }
    }
    void load();
    return () => controller.abort();
  }, []);

  async function save(config: WatchConfig) {
    setSaving(true);
    setError("");
    setMessage("");
    try {
      const response = await fetch(endpoint, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(config),
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || "Could not save Merged Watch settings.");
      const loaded = rowsFrom(result);
      setRows(loaded.length ? loaded : [{folder: "", files: ""}]);
      setActive(loaded.length > 0);
      setMessage(loaded.length ? `${loaded.length} folder watches saved for all workers.` : "Watch disabled.");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not save Merged Watch settings.");
    } finally {
      setSaving(false);
    }
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const watches = rows.map(row => ({folder: row.folder.trim(), files: row.files.split("\n").map(name => name.trim()).filter(Boolean)}));
    if (watches.some(entry => !entry.folder || !entry.files.length)) { setError("Each folder needs a path and at least one filename."); return; }
    void save({ watches });
  }

  const input = "w-full rounded-lg border border-gray-700 bg-gray-950 px-3 py-2 font-mono text-sm text-white focus:border-blue-500 focus:outline-none";
  return (
    <section className="overflow-auto p-6">
      <form onSubmit={submit} className="max-w-xl space-y-5">
        <div>
          <h2 className="text-lg font-semibold text-white">Merged Watch</h2>
          <p className="mt-1 text-sm text-gray-400">Watch multiple folders on every worker. Choose filenames separately for each folder. Files are copied to Merged when they appear or change.</p>
        </div>
        {rows.map((row, index) => <fieldset key={index} className="space-y-3 rounded-lg border border-gray-700 p-4">
          <div className="flex items-center justify-between"><legend className="text-sm text-gray-200">Folder {index + 1}</legend><button type="button" disabled={saving || rows.length === 1} onClick={() => setRows(rows.filter((_, i) => i !== index))} className="text-sm text-gray-400 disabled:opacity-40">Remove</button></div>
          <label className="block text-sm text-gray-200">Worker folder<input className={input} value={row.folder} onChange={e => setRows(rows.map((r,i) => i === index ? {...r, folder:e.target.value} : r))} placeholder="/root/example" required /></label>
          <label className="block text-sm text-gray-200">Filenames, one per line<textarea className={input} rows={4} value={row.files} onChange={e => setRows(rows.map((r,i) => i === index ? {...r, files:e.target.value} : r))} placeholder={"results.txt\nreport.json"} required /></label>
        </fieldset>)}
        <button type="button" disabled={saving || rows.length >= 32} onClick={() => setRows([...rows, {folder:"",files:""}])} className="text-sm text-blue-300 disabled:opacity-50">+ Add folder</button>
        <div className="flex flex-wrap items-center gap-3">
          <button type="submit" disabled={saving || active === null} className="rounded-lg bg-blue-600 px-4 py-2 text-sm font-medium text-white disabled:opacity-50">Save watch</button>
          <button type="button" disabled={saving || !active} onClick={() => void save({ watches: [] })} className="rounded-lg border border-gray-700 px-4 py-2 text-sm text-gray-200 disabled:opacity-50">Disable watch</button>
          <span className="text-sm text-gray-400">{active === null ? "Loading…" : active ? "Enabled" : "Disabled"}</span>
        </div>
        {message && <p role="status" className="text-sm text-emerald-300">{message}</p>}
        {error && <p role="alert" className="text-sm text-red-300">{error}</p>}
      </form>
    </section>
  );
}
