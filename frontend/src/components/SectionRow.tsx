import React from "react";
import { TableCell, TableRow } from "@/components/ui/table";
import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { Eye, BarChart3, MapPin } from "lucide-react";
import { cn } from "@/lib/utils";
import { CourseDetailsSection } from "@/services/api";
import SectionSchedule from "./SectionSchedule";
import SeatStatusBadge from "./SeatStatusBadge";

interface SectionRowProps {
  section: CourseDetailsSection;
  /** Left out when the sections can't be watched, which hides the watch button. */
  onWatchClick?: (section: CourseDetailsSection) => void;
  isWatchDisabled: boolean;
  isWatchMutationPending: boolean;
  onToggleHistory?: (sectionKey: string) => void;
  isHistoryExpanded?: boolean;
}

const SectionRow: React.FC<SectionRowProps> = ({
  section,
  onWatchClick,
  isWatchDisabled,
  isWatchMutationPending,
  onToggleHistory,
  isHistoryExpanded,
}) => {
  const hasWaitlist = (section.waitlist_count ?? 0) > 0;

  return (
    <TableRow key={section.key} className="border-border/40 transition-colors hover:bg-muted/20">
      <TableCell className="py-3.5 pl-5 font-medium">
        <TooltipProvider delayDuration={200}>
          <Tooltip>
            <TooltipTrigger asChild>
              <span className="cursor-help border-b border-dotted border-muted-foreground/40">
                {section.section}
              </span>
            </TooltipTrigger>
            <TooltipContent side="right">
              <div className="text-xs space-y-1">
                <p className="opacity-80">
                  Key: <span className="font-mono font-medium opacity-100">{section.key}</span>
                </p>
                {section.location && (
                  <p className="opacity-80 flex items-center gap-1">
                    <MapPin className="h-3 w-3" /> {section.location}
                  </p>
                )}
                {section.teacher && <p className="opacity-80">Instructor: {section.teacher}</p>}
              </div>
            </TooltipContent>
          </Tooltip>
        </TooltipProvider>
        <SectionSchedule section={section} className="mt-1" />
      </TableCell>
      <TableCell className="py-3.5 text-center">
        <div className="flex flex-col items-center gap-1">
          <SeatStatusBadge openSeats={section.open_seats} totalSeats={section.total_seats} />
          {hasWaitlist && (
            <p className="text-xs text-muted-foreground">
              WL: {section.waitlist_count}/{section.waitlist_size}
            </p>
          )}
        </div>
      </TableCell>
      <TableCell className="py-3.5 pr-5 text-right">
        <div className="flex items-center justify-end gap-1.5">
          {onToggleHistory && (
            <TooltipProvider delayDuration={100}>
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    variant="ghost"
                    size="icon"
                    onClick={() => onToggleHistory(section.key)}
                    aria-label={`${isHistoryExpanded ? "Hide" : "Show"} history for section ${section.section}`}
                    className={cn("rounded-lg", isHistoryExpanded && "text-primary bg-primary/10")}
                  >
                    <BarChart3 className="h-4 w-4" />
                  </Button>
                </TooltipTrigger>
                <TooltipContent>
                  <p>{isHistoryExpanded ? "Hide seat history" : "View seat history"}</p>
                </TooltipContent>
              </Tooltip>
            </TooltipProvider>
          )}
          {onWatchClick && (
            <TooltipProvider delayDuration={100}>
              <Tooltip>
                <TooltipTrigger asChild>
                  {/* Using a span ensures the tooltip works even when the button is disabled */}
                  <span tabIndex={isWatchDisabled ? -1 : 0}>
                    <Button
                      variant="outline"
                      size="icon"
                      onClick={() => onWatchClick(section)}
                      disabled={isWatchDisabled}
                      aria-label={`Watch section ${section.section}`}
                      className="rounded-lg"
                    >
                      <Eye className="h-4 w-4" />
                    </Button>
                  </span>
                </TooltipTrigger>
                <TooltipContent>
                  {(() => {
                    if (section.open_seats > 0) {
                      return <p>Section is already open</p>;
                    }
                    if (isWatchMutationPending) {
                      // Check if mutation is pending first when seats are 0
                      return <p>Submitting watch request...</p>;
                    }
                    // If not open and not pending, it's available to watch
                    return <p>Watch this section</p>;
                  })()}
                </TooltipContent>
              </Tooltip>
            </TooltipProvider>
          )}
        </div>
      </TableCell>
    </TableRow>
  );
};

export default SectionRow;
