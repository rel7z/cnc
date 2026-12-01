import { type NextRequest } from "next/server";
import { dashboardEventStream } from "@/lib/dashboard-stream";

export const dynamic = "force-dynamic";

// SSE streaming proxy — Next.js rewrites buffer the response which breaks
// Server-Sent Events. This route handler streams bytes directly from the
// Go server to the browser without buffering.
export async function GET(req: NextRequest) {
  const goURL = process.env.GO_API_URL ?? "http://localhost:8080";

  const upstream = await fetch(`${goURL}/api/events`, {
    headers: { Accept: "text/event-stream" },
    cache: "no-store",
    // @ts-expect-error — Node fetch supports duplex for streaming
    duplex: "half",
    signal: req.signal,
  });

  if (!upstream.ok || !upstream.body) {
    return new Response("Realtime stream unavailable", { status: 502 });
  }
  return new Response(upstream.body.pipeThrough(dashboardEventStream()), {
    headers: {
      "Content-Type": "text/event-stream",
      "Cache-Control": "no-cache, no-transform",
      Connection: "keep-alive",
      "X-Accel-Buffering": "no",
    },
  });
}
