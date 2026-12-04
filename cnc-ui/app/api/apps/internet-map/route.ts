export const dynamic = "force-dynamic";

export function GET() {
  const url = new URL(process.env.CNC_INTERNET_MAP_URL || "http://127.0.0.1:13501/");
  if (!["http:", "https:"].includes(url.protocol) || !["localhost", "127.0.0.1", "[::1]"].includes(url.hostname) || url.username || url.password) {
    return new Response("Dashboard link is not configured", { status: 503 });
  }
  return Response.redirect(url.href, 307);
}
