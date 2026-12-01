type RequestMetrics = { active: number; queued: number; cancelled: number };

// The dashboard displays totals. Per-request historical keys can grow without
// bound across scans and do not belong in every worker heartbeat sent to a tab.
export function summarizeWorker<T extends { enum_requests?: Record<string, RequestMetrics> }>(worker: T): T {
  if (!worker.enum_requests) return worker;
  const total = { active: 0, queued: 0, cancelled: 0 };
  for (const metrics of Object.values(worker.enum_requests)) {
    total.active += metrics.active;
    total.queued += metrics.queued;
    total.cancelled += metrics.cancelled;
  }
  return { ...worker, enum_requests: { total } };
}

export function projectEventFrame(frame: string): string {
  const lines = frame.split("\n");
  const name = lines.find(line => line.startsWith("event:"))?.slice(6).trim();
  if (name !== "snapshot" && name !== "worker_update") return frame;
  const data = lines.filter(line => line.startsWith("data:")).map(line => line.slice(5).trimStart()).join("\n");
  if (!data) return frame;
  try {
    const payload = JSON.parse(data);
    const projected = name === "snapshot"
      ? { ...payload, workers: payload.workers.map(summarizeWorker), tasks: [] }
      : summarizeWorker(payload);
    // Full task history is fetched by JobDetail for the selected job. Keep
    // it off the bootstrap stream; otherwise old stdout delays live telemetry.
    let wrote = false;
    return lines.flatMap(line => {
      if (!line.startsWith("data:")) return [line];
      if (wrote) return [];
      wrote = true;
      return ["data: " + JSON.stringify(projected)];
    }).join("\n");
  } catch {
    return frame;
  }
}

export function dashboardEventStream(): TransformStream<Uint8Array, Uint8Array> {
  const decoder = new TextDecoder();
  const encoder = new TextEncoder();
  let parts: string[] = [];
  let tail = "";
  function consume(text: string, controller: TransformStreamDefaultController<Uint8Array>, final = false) {
    const data = tail + text;
    const boundaries = /\r?\n\r?\n/g;
    let start = 0;
    let match;
    while ((match = boundaries.exec(data)) !== null) {
      parts.push(data.slice(start, match.index));
      const frame = parts.join("").replaceAll("\r\n", "\n");
      controller.enqueue(encoder.encode(projectEventFrame(frame) + "\n\n"));
      parts = [];
      start = match.index + match[0].length;
    }
    const remaining = data.slice(start);
    const held = final ? 0 : Math.min(3, remaining.length);
    if (remaining.length > held) parts.push(remaining.slice(0, remaining.length - held));
    tail = held ? remaining.slice(-held) : "";
    if (final && parts.length) {
      controller.enqueue(encoder.encode(parts.join("")));
      parts = [];
    }
  }
  return new TransformStream({
    transform(chunk, controller) { consume(decoder.decode(chunk, { stream: true }), controller); },
    flush(controller) { consume(decoder.decode(), controller, true); },
  });
}
