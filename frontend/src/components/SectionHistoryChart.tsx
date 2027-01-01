import React, { useMemo } from "react";
import {
  AreaChart,
  Area,
  XAxis,
  YAxis,
  CartesianGrid,
  Tooltip as RechartsTooltip,
  ResponsiveContainer,
} from "recharts";
import { useSectionHistory } from "@/hooks/useCourseData";
import { Badge } from "@/components/ui/badge";
import { Skeleton } from "@/components/ui/skeleton";
import { Clock, TrendingUp, ArrowUp } from "lucide-react";

interface SectionHistoryChartProps {
  termId: string;
  courseCode: string;
  sectionKey: string;
  sectionName: string;
  /** Current live open seat count (from the course details API) */
  currentOpenSeats?: number;
  /** Current live total seat count */
  currentTotalSeats?: number;
  /** How many hours of history to display. Defaults to 72 (3 days). */
  hours?: number;
}

/**
 * Formats a UTC epoch ms timestamp into a relative time label.
 */
function formatRelativeTimeMs(epochMs: number): string {
  const now = Date.now();
  const diffMs = now - epochMs;
  const diffMins = Math.floor(diffMs / 60000);
  const diffHours = Math.floor(diffMins / 60);
  const diffDays = Math.floor(diffHours / 24);

  if (diffMins < 1) return "now";
  if (diffMins < 60) return `${diffMins}m ago`;
  if (diffHours < 24) return `${diffHours}h ago`;
  return `${diffDays}d ago`;
}

/**
 * Formats epoch ms for X-axis ticks.
 * For windows <= 2 days: use relative time ("3h ago").
 * For longer windows: use short date ("Apr 15").
 */
function formatXAxisTick(epochMs: number, hours: number): string {
  if (hours <= 48) {
    return formatRelativeTimeMs(epochMs);
  }
  return new Date(epochMs).toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

/**
 * Formats epoch ms for the stats row summary (relative).
 */
function formatRelativeTime(dateStr: string): string {
  const date = new Date(dateStr + "Z");
  return formatRelativeTimeMs(date.getTime());
}

/**
 * Formats epoch ms for tooltip display with full date & time.
 */
function formatTooltipTimeMs(epochMs: number): string {
  return new Date(epochMs).toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

interface ChartDataPoint {
  /** Epoch milliseconds — used as numeric X-axis key for even spacing */
  timestamp: number;
  openSeats: number | null;
  totalSeats: number | null;
}

interface TooltipPayloadItem {
  payload: ChartDataPoint;
}

interface CustomTooltipProps {
  active?: boolean;
  payload?: TooltipPayloadItem[];
}

const CustomTooltip = ({ active, payload }: CustomTooltipProps) => {
  if (active && payload && payload.length) {
    const data = payload[0].payload;
    return (
      <div className="rounded-lg border border-border/60 bg-popover/95 backdrop-blur-sm px-3 py-2 shadow-xl">
        <p className="text-xs text-muted-foreground mb-1">{formatTooltipTimeMs(data.timestamp)}</p>
        <p className="text-sm font-semibold">
          <span
            className={
              data.openSeats != null && data.openSeats > 0 ? "text-green-400" : "text-red-400"
            }
          >
            {data.openSeats}
          </span>
          <span className="text-muted-foreground font-normal"> / {data.totalSeats} seats open</span>
        </p>
      </div>
    );
  }
  return null;
};

const SectionHistoryChart: React.FC<SectionHistoryChartProps> = ({
  termId,
  courseCode,
  sectionKey,
  sectionName,
  currentOpenSeats,
  currentTotalSeats,
  hours = 72,
}) => {
  const { data, isLoading, isError } = useSectionHistory(termId, courseCode, sectionKey, hours);

  const chartData = useMemo<ChartDataPoint[]>(() => {
    if (!data?.history || data.history.length === 0) return [];

    const points: ChartDataPoint[] = [];
    let lastMs = -1;

    data.history.forEach((snapshot) => {
      const ms = new Date(snapshot.recorded_at + "Z").getTime();

      // If gap is greater than 2 hours (7200000 ms), insert a null point to break the line
      if (lastMs !== -1 && ms - lastMs > 7200000) {
        points.push({
          timestamp: lastMs + 1000, // Slightly after the last point
          openSeats: null,
          totalSeats: null,
        });
      }

      points.push({
        timestamp: ms,
        openSeats: snapshot.open_seats,
        totalSeats: snapshot.total_seats,
      });
      lastMs = ms;
    });

    // Append a synthetic "now" point using the live seat count so the chart
    // extends to the current moment and correctly reflects the current state.
    const nowMs = Date.now();
    const lastPoint = points[points.length - 1];

    // Gap check for the "now" point as well
    if (lastPoint && lastPoint.openSeats !== null && nowMs - lastPoint.timestamp > 7200000) {
      points.push({
        timestamp: lastPoint.timestamp + 1000,
        openSeats: null,
        totalSeats: null,
      });
    }

    const liveOpenSeats =
      currentOpenSeats ?? (lastPoint?.openSeats !== null ? lastPoint?.openSeats : 0) ?? 0;
    const liveTotalSeats =
      currentTotalSeats ?? (lastPoint?.totalSeats !== null ? lastPoint?.totalSeats : 0) ?? 0;
    // Only append if the last snapshot is more than 30 seconds old
    if (!lastPoint || nowMs - lastPoint.timestamp > 30_000) {
      points.push({ timestamp: nowMs, openSeats: liveOpenSeats, totalSeats: liveTotalSeats });
    }

    return points;
  }, [data, currentOpenSeats, currentTotalSeats]);

  // One tick per calendar day (at local midnight), so a date label never repeats.
  const dayTicks = useMemo<number[] | undefined>(() => {
    if (hours <= 48 || chartData.length === 0) return undefined;
    const end = chartData[chartData.length - 1].timestamp;
    const day = new Date(chartData[0].timestamp);
    day.setHours(24, 0, 0, 0);
    const ticks: number[] = [];
    while (day.getTime() <= end) {
      ticks.push(day.getTime());
      day.setDate(day.getDate() + 1);
    }
    return ticks.length > 0 ? ticks : undefined;
  }, [chartData, hours]);

  const maxSeats = useMemo(() => {
    if (chartData.length === 0) return 5;
    const maxOpen = Math.max(...chartData.map((d) => d.openSeats ?? 0));
    return Math.max(maxOpen + 1, 2); // Ensure at least scale of 2
  }, [chartData]);

  const isAlwaysOpen = useMemo(() => {
    const validData = chartData.filter((d) => d.openSeats !== null);
    return validData.length > 0 && validData.every((d) => d.openSeats! > 0);
  }, [chartData]);

  const isAlwaysClosed = useMemo(() => {
    const validData = chartData.filter((d) => d.openSeats !== null);
    return validData.length > 0 && validData.every((d) => d.openSeats === 0);
  }, [chartData]);

  if (isLoading) {
    return (
      <div className="space-y-3 p-4 sm:px-5">
        <Skeleton className="h-4 w-32" />
        <Skeleton className="h-[120px] w-full" />
      </div>
    );
  }

  if (isError) {
    return (
      <div className="p-4 text-sm text-muted-foreground sm:px-5">
        Could not load seat history for {sectionName}.
      </div>
    );
  }

  const stats = data?.stats;
  const hasHistory = chartData.length > 0;

  return (
    <div className="space-y-3 p-4 animate-in fade-in slide-in-from-top-2 duration-300 sm:px-5">
      {/* Stats row */}
      {stats && (
        <div className="flex flex-wrap items-center justify-center gap-x-4 gap-y-2 text-xs">
          {stats.times_opened > 0 && (
            <div className="flex items-center gap-1.5 text-muted-foreground">
              <TrendingUp className="size-3.5" />
              <span>
                Opened <span className="font-semibold text-foreground">{stats.times_opened}</span>{" "}
                time{stats.times_opened !== 1 ? "s" : ""}
              </span>
            </div>
          )}
          {stats.max_open_seats > 0 && (
            <div className="flex items-center gap-1.5 text-muted-foreground">
              <ArrowUp className="size-3.5" />
              <span>
                Peak: <span className="font-semibold text-foreground">{stats.max_open_seats}</span>{" "}
                seat{stats.max_open_seats !== 1 ? "s" : ""}
              </span>
            </div>
          )}
          {stats.last_opened_at && (
            <div className="flex items-center gap-1.5 text-muted-foreground">
              <Clock className="size-3.5" />
              <span>
                Last opened:{" "}
                <span className="font-semibold text-foreground">
                  {formatRelativeTime(stats.last_opened_at)}
                </span>
              </span>
            </div>
          )}
          {isAlwaysOpen && (
            <Badge
              variant="outline"
              className="text-xs bg-green-500/10 text-green-400 border-green-500/20 rounded-md"
            >
              Consistently Open
            </Badge>
          )}
          {isAlwaysClosed && (
            <Badge
              variant="outline"
              className="text-xs bg-red-500/10 text-red-400 border-red-500/20 rounded-md"
            >
              No openings recorded
            </Badge>
          )}
          {!isAlwaysOpen &&
            !isAlwaysClosed &&
            stats.times_opened === 0 &&
            stats.total_snapshots > 0 && (
              <Badge
                variant="outline"
                className="text-xs bg-muted/10 text-muted-foreground border-muted/20 rounded-md"
              >
                No re-openings recorded
              </Badge>
            )}
        </div>
      )}

      {/* Chart */}
      {hasHistory ? (
        <div className="h-[120px] w-full">
          <ResponsiveContainer width="100%" height="100%">
            <AreaChart data={chartData} margin={{ top: 4, right: 8, left: 0, bottom: 0 }}>
              <defs>
                <linearGradient id={`gradient-${sectionKey}`} x1="0" y1="0" x2="0" y2="1">
                  <stop offset="5%" stopColor="hsl(142, 71%, 45%)" stopOpacity={0.3} />
                  <stop offset="95%" stopColor="hsl(142, 71%, 45%)" stopOpacity={0} />
                </linearGradient>
              </defs>
              <CartesianGrid
                strokeDasharray="3 3"
                stroke="hsl(0, 0%, 100%, 0.06)"
                vertical={false}
              />
              <XAxis
                dataKey="timestamp"
                type="number"
                scale="time"
                domain={["dataMin", "dataMax"]}
                tick={{ fontSize: 10, fill: "hsl(0, 0%, 60%)" }}
                tickLine={false}
                axisLine={false}
                tickFormatter={(ms: number) => formatXAxisTick(ms, hours)}
                minTickGap={48}
                ticks={dayTicks}
                tickCount={5}
                height={20}
              />
              <YAxis
                domain={[0, maxSeats]}
                tick={{ fontSize: 10, fill: "hsl(0, 0%, 60%)" }}
                tickLine={false}
                axisLine={false}
                allowDecimals={false}
                width={24}
                interval={0}
                tickCount={Math.min(maxSeats + 1, 5)}
              />
              <RechartsTooltip
                content={<CustomTooltip />}
                cursor={{ stroke: "hsl(0, 0%, 40%)", strokeDasharray: "3 3" }}
              />
              <Area
                type="stepAfter"
                dataKey="openSeats"
                stroke="hsl(142, 71%, 45%)"
                strokeWidth={2}
                fill={`url(#gradient-${sectionKey})`}
                animationDuration={600}
                animationEasing="ease-out"
                connectNulls={false}
              />
            </AreaChart>
          </ResponsiveContainer>
        </div>
      ) : (
        <div className="flex min-h-20 items-center justify-center rounded-lg border border-dashed border-border/60 px-4 py-3 text-center text-xs leading-relaxed text-balance whitespace-normal text-muted-foreground">
          No seat history data available yet. History is recorded when this section has active watch
          requests.
        </div>
      )}
    </div>
  );
};

export default SectionHistoryChart;
