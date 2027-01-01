import { ScanSearch } from "lucide-react";

import { HealthCard, Headline, Row, SmallLabel } from "@/components/HealthCard";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { SeatChecks } from "@/utils/api";
import { formatDuration, formatShare, formatTime, plural, timeAgo } from "@/lib/format";
import { judgeSeatChecks } from "@/lib/health";

function describeLast(last: NonNullable<SeatChecks["last"]>): string {
  const took = `in ${formatDuration(last.seconds)}`;
  if (last.failed) return `It ended early, without any seats, ${took}`;
  if (last.courses === 0) return "There was nothing to check";
  const courses =
    last.courses_covered === last.courses
      ? `All ${plural(last.courses, "course")}`
      : `${last.courses_covered} of ${plural(last.courses, "course")}`;
  return `${courses} and ${last.groups_fetched} of ${plural(last.groups, "group")} ${took}`;
}

/** A column for each hour: how much was checked, and on top what was missed */
function HourColumn({ hour }: { hour: SeatChecks["by_hour"][number] }) {
  const missed = hour.courses_missed_share;
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <div className="flex min-h-12 min-w-0 flex-1 flex-col gap-px overflow-hidden rounded-sm bg-muted/40">
          {missed !== null && (
            <>
              <div className="bg-red-500" style={{ height: `${missed * 100}%` }} />
              <div className="flex-1 bg-green-500/50" />
            </>
          )}
        </div>
      </TooltipTrigger>
      <TooltipContent>
        {formatTime(hour.start)}:{" "}
        {missed === null
          ? "no checks"
          : `${formatShare(missed)} of courses missed in ${plural(hour.checks, "check")}`}
      </TooltipContent>
    </Tooltip>
  );
}

export function SeatChecksCard({ checks }: { checks: SeatChecks | undefined }) {
  return (
    <HealthCard
      title="Seat Checks"
      icon={<ScanSearch className="h-4 w-4" />}
      verdict={checks ? judgeSeatChecks(checks) : null}
    >
      {checks && (
        <>
          <Headline
            value={checks.last ? `Checked ${timeAgo(checks.last.at)}` : "No check yet"}
            note={checks.last && describeLast(checks.last)}
          />

          <div className="flex max-h-32 flex-1 flex-col gap-1.5">
            <div className="flex flex-1 gap-0.5">
              {checks.by_hour.map((hour) => (
                <HourColumn key={hour.start} hour={hour} />
              ))}
            </div>
            <div className="flex flex-wrap justify-between gap-x-3 text-[11px] text-muted-foreground">
              <span>24 hours ago</span>
              <span className="flex items-center gap-3">
                <span className="inline-flex items-center gap-1.5">
                  <span className="h-2 w-2 rounded-sm bg-green-500/50" /> checked
                </span>
                <span className="inline-flex items-center gap-1.5">
                  <span className="h-2 w-2 rounded-sm bg-red-500" /> missed
                </span>
              </span>
              <span>now</span>
            </div>
          </div>

          <table className="w-full text-xs tabular-nums">
            <thead>
              <tr className="text-right">
                <th className="pb-1.5 text-left">
                  <SmallLabel>Missed</SmallLabel>
                </th>
                {checks.windows.map((w) => (
                  <th key={w.hours} className="pb-1.5">
                    <SmallLabel>{w.hours}h</SmallLabel>
                  </th>
                ))}
              </tr>
            </thead>
            <tbody className="text-right font-semibold">
              <tr>
                <td className="text-left font-normal text-muted-foreground">Courses</td>
                {checks.windows.map((w) => (
                  <td key={w.hours}>{formatShare(w.courses_missed_share)}</td>
                ))}
              </tr>
              <tr>
                <td className="pt-1 text-left font-normal text-muted-foreground">Groups</td>
                {checks.windows.map((w) => (
                  <td key={w.hours} className="pt-1">
                    {w.groups ? formatShare(w.groups_missed / w.groups) : "—"}
                  </td>
                ))}
              </tr>
              {checks.windows.some((w) => w.ended_early > 0) && (
                <tr>
                  <td className="pt-1 text-left font-normal text-muted-foreground">
                    Checks that ended early
                  </td>
                  {checks.windows.map((w) => (
                    <td key={w.hours} className="pt-1">
                      {w.ended_early}
                    </td>
                  ))}
                </tr>
              )}
            </tbody>
          </table>

          <div className="mt-auto border-t border-border/40 pt-3">
            <Row label="A check takes">
              {formatDuration(checks.average_seconds)} on average, up to{" "}
              {formatDuration(checks.longest_seconds)}
            </Row>
          </div>
        </>
      )}
    </HealthCard>
  );
}

export default SeatChecksCard;
