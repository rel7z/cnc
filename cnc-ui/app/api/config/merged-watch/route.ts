import { type NextRequest } from "next/server";
import { sameOrigin, SESSION_COOKIE, validSession } from "@/lib/auth";

const headers = { "Cache-Control": "no-store" };

async function forward(request: NextRequest) {
  if (!validSession(request.cookies.get(SESSION_COOKIE)?.value)) {
    return Response.json({ error: "Please sign in." }, { status: 401, headers });
  }
  if (request.method === "PUT" && !sameOrigin(request)) {
    return Response.json({ error: "Use the CNC dashboard to change this setting." }, { status: 403, headers });
  }
  const body = request.method === "PUT" ? await request.text() : undefined;
  if (body && Buffer.byteLength(body) > 32 * 1024) {
    return Response.json({ error: "Configuration is too large." }, { status: 413, headers });
  }
  try {
    const response = await fetch(`${process.env.GO_API_URL || "http://localhost:8080"}/api/config/merged-watch`, {
      method: request.method,
      body,
      headers: { "Content-Type": "application/json" },
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.any([request.signal, AbortSignal.timeout(8000)]),
    });
    return new Response(response.body, {
      status: response.status,
      headers: { ...headers, "Content-Type": response.headers.get("Content-Type") || "application/json" },
    });
  } catch {
    return Response.json({ error: "Merged Watch is unavailable." }, { status: 503, headers });
  }
}

export const GET = forward;
export const PUT = forward;
