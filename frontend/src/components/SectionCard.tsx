import React from "react";
import { Button } from "@/components/ui/button";
import { Eye, BarChart3, MapPin, CheckCircle2 } from "lucide-react";
import { cn } from "@/lib/utils";
import { CourseDetailsSection } from "@/services/api";
import SectionHistoryChart from "./SectionHistoryChart";
import SectionSchedule from "./SectionSchedule";
import SeatStatusBadge from "./SeatStatusBadge";

interface SectionCardProps {
  section: CourseDetailsSection;
  blockType?: string;
  /** Left out when the sections can't be watched, which hides the watch button. */
  onWatchClick?: (section: CourseDetailsSection) => void;
  isWatchMutationPending: boolean;
  termId?: string;
  courseCode?: string;
  hours?: number;
}

const SectionCard: React.FC<SectionCardProps> = ({
  section,
  blockType,
  onWatchClick,
  isWatchMutationPending,
  termId,
  courseCode,
  hours = 72,
}) => {
  const [isHistoryExpanded, setIsHistoryExpanded] = React.useState(false);
  const hasOpenSeats = section.open_seats > 0;
  const hasHistorySupport = !!(termId && courseCode);
  const hasWaitlist = (section.waitlist_count ?? 0) > 0;

  return (
    <div className="overflow-hidden rounded-xl border border-border/50 bg-card/40 shadow-sm backdrop-blur-sm transition-colors hover:border-border">
      <div className="flex flex-col gap-3 p-4">
        <div className="flex items-start justify-between gap-3">
          <div className="flex min-w-0 flex-col">
            <span className="text-lg leading-7 font-bold tracking-tight">{section.section}</span>
            {section.location && (
              <span className="flex items-start gap-1 text-xs leading-5 text-muted-foreground">
                <MapPin className="mt-1 size-3 shrink-0" /> {section.location}
              </span>
            )}
          </div>

          <div className="flex shrink-0 flex-col items-end gap-1">
            <SeatStatusBadge openSeats={section.open_seats} totalSeats={section.total_seats} />
            {hasWaitlist && (
              <span className="text-xs text-muted-foreground">
                WL: {section.waitlist_count}/{section.waitlist_size}
              </span>
            )}
          </div>
        </div>

        <SectionSchedule section={section} />

        <div className="flex items-center gap-2">
          {onWatchClick && (
            <Button
              variant={hasOpenSeats ? "ghost" : "outline"}
              size="default"
              className={cn(
                "h-11 flex-1 rounded-lg font-semibold",
                hasOpenSeats && "text-green-400/80 hover:bg-transparent hover:text-green-400/80"
              )}
              onClick={() => onWatchClick(section)}
              disabled={hasOpenSeats || isWatchMutationPending}
            >
              {isWatchMutationPending ? (
                <>
                  <Eye className="h-4 w-4" />
                  Watching...
                </>
              ) : hasOpenSeats ? (
                <>
                  <CheckCircle2 className="h-4 w-4" />
                  Seats Open
                </>
              ) : (
                <>
                  <Eye className="h-4 w-4" />
                  Watch Section
                </>
              )}
            </Button>
          )}

          {hasHistorySupport && (
            <Button
              variant="secondary"
              size="icon"
              className={cn(
                "size-11 rounded-lg",
                isHistoryExpanded && "bg-primary/20 text-primary border-primary/30"
              )}
              onClick={() => setIsHistoryExpanded((v) => !v)}
              aria-label="Toggle seat history"
            >
              <BarChart3 />
            </Button>
          )}
        </div>
      </div>

      {isHistoryExpanded && termId && courseCode && (
        <div className="border-t border-border/40 bg-muted/10 animate-in slide-in-from-top-2 duration-300">
          <SectionHistoryChart
            termId={termId}
            courseCode={courseCode}
            sectionKey={section.key}
            sectionName={blockType ? `${blockType} ${section.section}` : section.section}
            currentOpenSeats={section.open_seats}
            currentTotalSeats={section.total_seats}
            hours={hours}
          />
        </div>
      )}
    </div>
  );
};

export default SectionCard;
