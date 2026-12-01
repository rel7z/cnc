import { TelegramWebAppInit } from "@/components/providers/TelegramWebAppInit";
import { fetchJobs, fetchStats, fetchWorkers, toRecord } from "@/lib/api";
import { summarizeWorker } from "@/lib/dashboard-stream";
import { EventProvider } from "@/components/providers/EventProvider";
import { Sidebar } from "@/components/dashboard/Sidebar";
import { ConnectionBanner } from "@/components/ui/ConnectionBanner";
import type { DashboardState } from "@/components/providers/EventProvider";

export default async function DashboardLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  // Fetch initial data server-side to pre-seed the EventProvider.
  // If the Go server is not running, gracefully fall back to empty state.
  let initialData: Partial<DashboardState> = {};
  try {
    const [stats, workers, jobs] = await Promise.all([
      fetchStats(),
      fetchWorkers(),
      fetchJobs(),
    ]);
    initialData = {
      stats,
      workers: toRecord(workers.map(summarizeWorker)),
      jobs: toRecord(jobs),
      tasks: {},
    };
  } catch {
    // Server not reachable — EventProvider will populate via SSE once connected.
  }

  return (
    <EventProvider initialData={initialData}>
      <TelegramWebAppInit />
      <ConnectionBanner />
      <div className="flex flex-col-reverse md:flex-row h-[100dvh] overflow-hidden bg-[#0a0a0f]">
        <Sidebar />
        <main className="flex-1 overflow-y-auto min-w-0 bg-[#0a0a0f] pb-[env(safe-area-inset-bottom)]">
          {children}
        </main>
      </div>
    </EventProvider>
  );
}
