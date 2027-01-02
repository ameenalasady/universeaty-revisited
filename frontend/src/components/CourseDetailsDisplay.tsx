import React, { useState, useMemo, useCallback, useEffect } from "react";
import {
  useCourseDetails,
  useAddWatchRequest,
  useAddBatchWatchRequest,
  useTerms,
  useTermbundle,
  useTextWatchLimit,
  usePushKey,
} from "@/hooks/useCourseData";
import { useCourseSelection } from "@/hooks/useCourseSelection";
import CourseDetailsSkeleton from "./CourseDetailsSkeleton";
import WatchSectionDialog from "./WatchSectionDialog";
import SectionBlock from "./SectionBlock";
import CourseStatsPanel from "./CourseStatsPanel";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardFooter,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Eye, Info, History, BookMarked, Coins, User, ChevronDown } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { cn } from "@/lib/utils";
import { CourseDetailsSection, CourseOffering, ApiError, WatchContacts } from "@/services/api";
import { toast } from "sonner";
import CourseDetailsEmptyState from "./CourseDetailsEmptyState";
import DonationBanner from "./DonationBanner";

interface CourseDetailsDisplayProps {
  /** Opens the Manage page in place of this one */
  onManage: () => void;
}

export const CourseDetailsDisplay: React.FC<CourseDetailsDisplayProps> = ({ onManage }) => {
  // --- State from Context ---
  const { selectedTerm, selectedCourse } = useCourseSelection();

  // --- Data Fetching Hooks ---
  const {
    data: courseDetails,
    isLoading,
    isFetching,
    isError,
    error,
  } = useCourseDetails(selectedTerm, selectedCourse);
  const { data: terms } = useTerms();
  const { data: termbundle } = useTermbundle();
  const { data: textWatchLimit = 0 } = useTextWatchLimit();
  const pushKey = usePushKey();

  // --- Local UI State ---
  const [watchSection, setWatchSection] = useState<CourseDetailsSection | null>(null);
  const [isWatchDialogOpen, setIsWatchDialogOpen] = useState(false);
  const [isBatchMode, setIsBatchMode] = useState(false);
  // Decided when the dialog opens, so that nothing in it can come or go while it is open
  const [dialogTexts, setDialogTexts] = useState({ limit: 0, offered: false });
  const [dialogPushKey, setDialogPushKey] = useState<string | null>(null);
  const [showDonationBanner, setShowDonationBanner] = useState(false);
  const [historyHours, setHistoryHours] = useState(72);
  const [isDescriptionExpanded, setIsDescriptionExpanded] = useState(false);

  // Collapse the description whenever a new course is loaded
  useEffect(() => {
    setIsDescriptionExpanded(false);
  }, [selectedCourse]);

  // --- Donation Banner Logic ---
  const triggerDonationBanner = useCallback(() => {
    try {
      const lastShown = localStorage.getItem("universeaty_donation_banner_shown_at");
      const now = Date.now();
      if (!lastShown || now - parseInt(lastShown) > 24 * 60 * 60 * 1000) {
        setShowDonationBanner(true);
        localStorage.setItem("universeaty_donation_banner_shown_at", now.toString());
      }
    } catch (e) {
      console.warn("Failed to read/write donation banner state from localStorage:", e);
    }
  }, []);

  const dismissDonationBanner = useCallback(() => {
    setShowDonationBanner(false);
  }, []);

  // --- Mutation Hooks ---
  const addWatchMutation = useAddWatchRequest();
  const addBatchWatchMutation = useAddBatchWatchRequest();

  // --- Derived State ---
  const termName = useMemo(() => {
    if (!selectedTerm || !terms) return "Selected Term";
    return terms.find((t) => t.id === selectedTerm)?.name || "Selected Term";
  }, [terms, selectedTerm]);

  const isTermFinished = !!terms?.find((t) => t.id === selectedTerm)?.finished;

  const offering = useMemo(() => {
    if (!courseDetails) return undefined;
    return courseDetails.offering as CourseOffering | undefined;
  }, [courseDetails]);

  const academicGroupName = offering?.academic_group
    ? termbundle?.academic_groups?.[offering.academic_group]
    : undefined;

  const courseDetailEntries = useMemo(() => {
    if (!courseDetails) return [] as [string, CourseDetailsSection[]][];
    return Object.entries(courseDetails).filter(([key]) => key !== "offering") as [
      string,
      CourseDetailsSection[],
    ][];
  }, [courseDetails]);

  const closedSections = useMemo(() => {
    return courseDetailEntries
      .flatMap(([, sections]) => sections)
      .filter((sec) => sec.open_seats === 0);
  }, [courseDetailEntries]);

  // --- Callbacks ---
  const openWatchDialog = useCallback(
    (section: CourseDetailsSection | null) => {
      setWatchSection(section);
      setIsBatchMode(!section);
      // A request for more sections than a number can be on is refused
      const count = section ? 1 : closedSections.length;
      setDialogTexts({ limit: textWatchLimit, offered: count <= textWatchLimit });
      setDialogPushKey(pushKey);
      setIsWatchDialogOpen(true);
    },
    [textWatchLimit, pushKey, closedSections.length]
  );

  const handleWatchSubmit = useCallback(
    (contacts: WatchContacts, notifiesDevice: boolean) => {
      if (!selectedTerm || !selectedCourse) {
        toast.error("Missing Information", {
          description: "Cannot submit watch request. Course data is missing.",
        });
        return;
      }

      try {
        localStorage.setItem("universeaty_userEmail", contacts.email);
        if (contacts.phone !== undefined)
          localStorage.setItem("universeaty_userPhone", contacts.phone);
      } catch (e) {
        console.warn("Failed to save contacts to localStorage:", e);
      }

      if (isBatchMode) {
        if (closedSections.length === 0) return;
        const payload = {
          ...contacts,
          term_id: selectedTerm,
          course_code: selectedCourse,
          section_keys: closedSections.map((s) => s.key),
          pushKey: notifiesDevice ? dialogPushKey : null,
        };
        addBatchWatchMutation.mutate(payload, {
          onSuccess: (data) => {
            toast.success(data.message || "Batch watch request submitted successfully!");
            setIsWatchDialogOpen(false);
            triggerDonationBanner();
          },
          onError: (err: Error | ApiError) => {
            let errorMessage = "Failed to submit batch watch request.";
            if (err instanceof ApiError) errorMessage = err.message;
            else if (err instanceof Error) errorMessage = err.message;
            toast.error("Submission Failed", { description: errorMessage });
          },
        });
      } else {
        if (!watchSection) return;
        const payload = {
          ...contacts,
          term_id: selectedTerm,
          course_code: selectedCourse,
          section_key: watchSection.key,
          pushKey: notifiesDevice ? dialogPushKey : null,
        };
        addWatchMutation.mutate(payload, {
          onSuccess: (data) => {
            toast.success(data.message || "Watch request submitted successfully!");
            setIsWatchDialogOpen(false);
            setWatchSection(null);
            triggerDonationBanner();
          },
          onError: (err: Error | ApiError) => {
            let errorMessage = "Failed to submit watch request.";
            if (err instanceof ApiError) errorMessage = err.message;
            else if (err instanceof Error) errorMessage = err.message;
            toast.error("Submission Failed", { description: errorMessage });
          },
        });
      }
    },
    [
      selectedTerm,
      selectedCourse,
      watchSection,
      isBatchMode,
      closedSections,
      dialogPushKey,
      addWatchMutation,
      addBatchWatchMutation,
      triggerDonationBanner,
    ]
  );

  // --- Render Logic ---

  // Show skeleton only if a course is selected and we are loading/fetching initial data
  if (selectedCourse && (isLoading || (isFetching && !courseDetails))) {
    return <CourseDetailsSkeleton />;
  }

  if (!selectedCourse) {
    return <CourseDetailsEmptyState />;
  }

  // Show error card only if a course is selected and an error occurred
  if (selectedCourse && isError) {
    return (
      <Card className="border-destructive/30 bg-card/40 backdrop-blur-sm">
        <CardHeader className="flex flex-row items-start gap-3">
          <div className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-destructive/10">
            <Info className="size-5 text-destructive" />
          </div>
          <div className="space-y-1">
            <CardTitle className="text-destructive">Error Loading Details</CardTitle>
            <CardDescription>
              Could not load details for <span className="font-semibold">{selectedCourse}</span>.{" "}
              {error instanceof Error ? error.message : "Server error"}. Please try again later or
              select a different course/term.
            </CardDescription>
          </div>
        </CardHeader>
      </Card>
    );
  }

  // Show "No Sections Found" card if a course is selected, not loading, but no details fetched
  if (
    selectedCourse &&
    !isLoading &&
    !isFetching &&
    (!courseDetails || courseDetailEntries.length === 0)
  ) {
    return (
      <Card className="border-border/50 bg-card/40 backdrop-blur-sm">
        <CardHeader className="flex flex-row items-start gap-3">
          <div className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-muted/40">
            <Info className="size-5 text-muted-foreground" />
          </div>
          <div className="space-y-1">
            <CardTitle>No Sections Found</CardTitle>
            <CardDescription>
              No sections are currently listed for{" "}
              <span className="font-semibold">{selectedCourse}</span> in the{" "}
              <span className="font-semibold">{termName}</span> term, or the data might be
              temporarily unavailable.
            </CardDescription>
          </div>
        </CardHeader>
      </Card>
    );
  }

  // We have data to display

  return (
    <>
      {/* Donation Banner */}
      {showDonationBanner && <DonationBanner onDismiss={dismissDonationBanner} />}

      <Card className="flex flex-col gap-0 overflow-hidden border-border/50 bg-card/40 py-0 shadow-sm backdrop-blur-sm sm:gap-0 sm:py-0">
        <CardHeader className="gap-3 border-b border-border/40 pt-5 sm:pt-6">
          <CardTitle className="text-xl leading-tight font-bold tracking-tight sm:text-2xl">
            {offering?.title || selectedCourse}
          </CardTitle>
          {(offering?.title || academicGroupName) && (
            <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
              {offering?.title && (
                <Badge
                  variant="secondary"
                  className="px-2.5 py-1 font-mono font-semibold tracking-wide"
                >
                  {selectedCourse}
                </Badge>
              )}
              {academicGroupName && (
                <p className="flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
                  <BookMarked className="size-3.5" />
                  {academicGroupName}
                </p>
              )}
            </div>
          )}
          {offering?.description && (
            <Button
              variant="ghost"
              size="sm"
              className="-my-2 -ml-2.5 h-11 justify-self-start text-xs text-muted-foreground hover:text-foreground sm:hidden"
              onClick={() => setIsDescriptionExpanded((v) => !v)}
              aria-expanded={isDescriptionExpanded}
            >
              <Info className="size-3.5" />
              Course description
              <ChevronDown
                className={cn(
                  "size-3.5 transition-transform duration-200",
                  isDescriptionExpanded && "rotate-180"
                )}
              />
            </Button>
          )}
          <CardDescription
            className={cn(
              "max-w-3xl leading-relaxed text-pretty",
              offering?.description && !isDescriptionExpanded && "hidden sm:block"
            )}
          >
            {offering?.description ? (
              <span className="whitespace-pre-line">{offering.description}</span>
            ) : (
              <>
                Sections for <span className="font-semibold">{selectedCourse}</span> in{" "}
                <span className="font-semibold">{termName}</span>.
                {!isTermFinished && (
                  <>
                    {" "}
                    Click <Eye className="mx-0.5 inline h-4 w-4 align-[-0.15em]" /> to watch a
                    closed section.
                  </>
                )}
              </>
            )}
          </CardDescription>
          {offering && (offering.credits > 0 || offering.instructor) && (
            <div className="flex flex-wrap gap-2">
              {offering.credits > 0 && (
                <Badge variant="outline" className="gap-1.5 px-2.5 py-1">
                  <Coins className="text-muted-foreground" />
                  {offering.credits} credits
                </Badge>
              )}
              {offering.instructor && (
                <Badge
                  variant="outline"
                  className="max-w-full shrink gap-1.5 px-2.5 py-1 whitespace-normal"
                >
                  <User className="text-muted-foreground" />
                  {offering.instructor}
                </Badge>
              )}
            </div>
          )}
        </CardHeader>
        <CardContent className="space-y-5 py-5 sm:space-y-6 sm:py-6">
          {/* Course Stats Panel */}
          <CourseStatsPanel
            termId={selectedTerm}
            courseCode={selectedCourse}
            hours={historyHours}
          />

          {/* Batch Watch Button */}
          {closedSections.length > 0 && !isTermFinished && (
            <div className="flex flex-col justify-between gap-4 rounded-xl border border-border/50 bg-muted/20 p-4 sm:flex-row sm:items-center sm:p-5">
              <div>
                <p className="text-base font-bold leading-tight">Watch All Sections</p>
                <p className="mt-1 text-sm text-pretty text-muted-foreground">
                  There {closedSections.length === 1 ? "is" : "are"}{" "}
                  <span className="font-semibold text-foreground">{closedSections.length}</span>{" "}
                  closed {closedSections.length === 1 ? "section" : "sections"} for this course.
                </p>
              </div>
              <Button
                variant="secondary"
                size="lg"
                className="h-11 w-full rounded-lg border border-border/50 font-semibold shadow-sm sm:h-10 sm:w-auto"
                onClick={() => openWatchDialog(null)}
              >
                <Eye />
                Watch All ({closedSections.length})
              </Button>
            </div>
          )}

          {/* History Range Selector */}
          <div className="flex items-center justify-between gap-3 border-t border-border/40 pt-5 sm:pt-6">
            <span className="flex items-center gap-2 text-xs font-medium text-muted-foreground">
              <History className="size-3.5" />
              Seat history range
            </span>
            <Select value={String(historyHours)} onValueChange={(v) => setHistoryHours(Number(v))}>
              <SelectTrigger
                className="w-[140px] rounded-lg border-border/50 bg-muted/20 max-sm:!h-11"
                aria-label="Seat history range"
              >
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="72">Last 3 days</SelectItem>
                <SelectItem value="168">Last 7 days</SelectItem>
                <SelectItem value="336">Last 2 weeks</SelectItem>
              </SelectContent>
            </Select>
          </div>

          {/* Map entries and render SectionBlock */}
          <div className="space-y-6 sm:space-y-8">
            {courseDetailEntries.map(([blockType, sections]) => (
              <SectionBlock
                key={blockType}
                blockType={blockType}
                sections={sections}
                onWatchClick={isTermFinished ? undefined : openWatchDialog}
                isWatchMutationPending={addWatchMutation.isPending}
                termId={selectedTerm ?? undefined}
                courseCode={selectedCourse ?? undefined}
                hours={historyHours}
              />
            ))}
          </div>
        </CardContent>
        <CardFooter className="border-t border-border/40 bg-muted/20 py-4 text-xs text-muted-foreground sm:text-sm">
          <div className="flex gap-3">
            <Info className="mt-0.5 size-4 shrink-0 opacity-60" />
            <p className="leading-relaxed">
              {isTermFinished
                ? "This term is over, so its sections can no longer be watched."
                : "Seat availability is updated periodically. Notifications are sent when a watched seat becomes available. We track historical trends to help you decide which sections to watch."}
            </p>
          </div>
        </CardFooter>
      </Card>

      {/* Dialog Component - receives derived/context state as props */}
      <WatchSectionDialog
        isOpen={isWatchDialogOpen}
        onOpenChange={setIsWatchDialogOpen}
        section={isBatchMode ? null : watchSection}
        sections={isBatchMode ? closedSections : []}
        isBatch={isBatchMode}
        termName={termName}
        courseCode={selectedCourse}
        textWatchLimit={dialogTexts.limit}
        offersTexts={dialogTexts.offered}
        pushKey={dialogPushKey}
        onSubmit={handleWatchSubmit}
        onManage={onManage}
        isPending={isBatchMode ? addBatchWatchMutation.isPending : addWatchMutation.isPending}
      />
    </>
  );
};

export default CourseDetailsDisplay;
