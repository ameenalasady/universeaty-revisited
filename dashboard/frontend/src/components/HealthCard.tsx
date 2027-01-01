import { CircleAlert, CircleCheck, CircleMinus, TriangleAlert } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import type { HealthLevel } from "@/utils/api";
import type { Verdict } from "@/lib/health";
import { formatDateTime, timeAgo } from "@/lib/format";
import { cn } from "@/lib/utils";

const levelStyle: Record<HealthLevel, { badge: string; card: string; icon: typeof CircleAlert }> = {
  ok: {
    badge: "border-green-500/25 bg-green-500/10 text-green-400",
    card: "",
    icon: CircleCheck,
  },
  warning: {
    badge: "border-yellow-500/25 bg-yellow-500/10 text-yellow-400",
    card: "border-yellow-500/30",
    icon: TriangleAlert,
  },
  error: {
    badge: "border-red-500/40 bg-red-500/15 text-red-400",
    card: "border-red-500/50",
    icon: CircleAlert,
  },
  off: {
    badge: "border-border/60 bg-muted/30 text-muted-foreground",
    card: "",
    icon: CircleMinus,
  },
};

/** One part of the system: its name, how it is, and what is wrong if anything is */
export function HealthCard({
  title,
  icon,
  verdict,
  children,
}: {
  title: string;
  icon: React.ReactNode;
  verdict: Verdict | null;
  children?: React.ReactNode;
}) {
  const style = levelStyle[verdict?.level ?? "off"];
  const Icon = style.icon;
  return (
    <Card className={cn("gap-4 bg-card/40 backdrop-blur-sm", style.card)}>
      <CardHeader>
        <CardTitle className="flex min-h-6 flex-wrap items-center gap-2 text-sm font-bold tracking-tight">
          <span className="text-muted-foreground">{icon}</span>
          {title}
          {verdict && (
            <Badge variant="outline" className={cn("ml-auto", style.badge)}>
              <Icon aria-hidden="true" />
              {verdict.label}
            </Badge>
          )}
        </CardTitle>
      </CardHeader>
      <CardContent className="flex flex-1 flex-col gap-4">
        {verdict?.message && (
          <p role="status" className={cn("rounded-lg border px-3 py-2 text-xs", style.badge)}>
            {verdict.message}
          </p>
        )}
        {verdict ? children : <div className="h-64 animate-pulse rounded-lg bg-muted/30" />}
      </CardContent>
    </Card>
  );
}

/** The most important number of a card */
export function Headline({ value, note }: { value: string; note: React.ReactNode }) {
  return (
    <div className="flex flex-col gap-1">
      <span className="text-2xl font-bold leading-none tracking-tight">{value}</span>
      <span className="text-xs text-muted-foreground">{note}</span>
    </div>
  );
}

export function SmallLabel({ children }: { children: React.ReactNode }) {
  return (
    <span className="text-[10px] font-bold tracking-wider text-muted-foreground uppercase">
      {children}
    </span>
  );
}

export function Row({ label, children }: { label: React.ReactNode; children: React.ReactNode }) {
  return (
    <div className="flex items-baseline justify-between gap-3 text-xs">
      <span className="text-muted-foreground">{label}</span>
      <span className="text-right font-semibold tabular-nums">{children}</span>
    </div>
  );
}

/** A dot in a series' color with its name */
export function SeriesKey({ color, children }: { color: string; children: React.ReactNode }) {
  return (
    <span className="inline-flex items-center gap-1.5 text-muted-foreground">
      <span className="h-2 w-2 shrink-0 rounded-full" style={{ backgroundColor: color }} />
      {children}
    </span>
  );
}

/** How much of a limit is used, by one or more parts */
export function Meter({
  label,
  limit,
  parts,
  mark,
}: {
  label: string;
  limit: number;
  parts: { value: number; color: string }[];
  /** A second limit within the first */
  mark?: number;
}) {
  const percent = (value: number) => `${limit > 0 ? Math.min((value / limit) * 100, 100) : 0}%`;
  const total = parts.reduce((sum, part) => sum + part.value, 0);
  return (
    <div
      role="meter"
      aria-label={label}
      aria-valuemin={0}
      aria-valuemax={limit}
      aria-valuenow={Math.min(total, limit)}
      className="relative"
    >
      <div className="flex h-2 gap-0.5 overflow-hidden rounded-full bg-muted/50">
        {parts
          .filter((part) => part.value > 0)
          .map((part) => (
            <div
              key={part.color}
              className="h-full min-w-0.5 transition-all duration-500"
              style={{ width: percent(part.value), backgroundColor: part.color }}
            />
          ))}
      </div>
      {mark !== undefined && mark < limit && (
        <span
          className="absolute -inset-y-1 w-0.5 rounded-full bg-foreground/70"
          style={{ left: percent(mark) }}
        />
      )}
    </div>
  );
}

/** The last few problems, newest first */
export function Problems({
  title,
  count,
  problems,
}: {
  title: string;
  count: number;
  problems: { at: number; text: string }[];
}) {
  return (
    <div className="mt-auto flex flex-col gap-1.5 border-t border-border/40 pt-3">
      <Row label={title}>{count.toLocaleString()}</Row>
      {problems.length > 0 && (
        <ul className="flex flex-col gap-1.5 text-[11px] leading-snug text-muted-foreground">
          {problems.map((problem, i) => (
            <li key={`${problem.at}-${i}`} className="flex gap-2">
              <time className="w-14 shrink-0 tabular-nums" title={formatDateTime(problem.at)}>
                {timeAgo(problem.at)}
              </time>
              <span className="line-clamp-3 min-w-0 break-words" title={problem.text}>
                {problem.text}
              </span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
