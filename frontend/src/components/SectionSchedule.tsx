import React from "react";
import { Monitor, Moon } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { formatTimeblocks, isOnline, isEvening } from "@/lib/format";
import { cn } from "@/lib/utils";
import { CourseDetailsSection } from "@/services/api";

interface SectionScheduleProps {
  section: CourseDetailsSection;
  className?: string;
}

/**
 * Meeting times plus the Online / Evening tags for a section.
 * Shared by the desktop table row and the mobile card. Each meeting is kept on
 * one line, so narrow screens wrap between meetings and never inside a time range.
 */
const SectionSchedule: React.FC<SectionScheduleProps> = ({ section, className }) => {
  const schedule = formatTimeblocks(section.timeblocks);
  const online = isOnline(section.attrs);
  const evening = isEvening(section.attrs);

  if (!schedule && !online && !evening) return null;

  const meetings = schedule ? schedule.split(" | ") : [];

  return (
    <div
      className={cn(
        "flex flex-wrap items-center gap-x-2 gap-y-1.5 text-xs text-muted-foreground",
        className
      )}
    >
      {schedule && (
        <span className="leading-5 whitespace-normal">
          {meetings.map((meeting, index) => (
            <React.Fragment key={meeting}>
              {index > 0 && " | "}
              <span className="whitespace-nowrap">{meeting}</span>
            </React.Fragment>
          ))}
        </span>
      )}
      {online && (
        <Badge
          variant="outline"
          className="h-5 border-blue-500/20 bg-blue-500/10 px-1.5 py-0 text-[11px] text-blue-400"
        >
          <Monitor /> Online
        </Badge>
      )}
      {evening && (
        <Badge
          variant="outline"
          className="h-5 border-purple-500/20 bg-purple-500/10 px-1.5 py-0 text-[11px] text-purple-400"
        >
          <Moon /> Evening
        </Badge>
      )}
    </div>
  );
};

export default SectionSchedule;
