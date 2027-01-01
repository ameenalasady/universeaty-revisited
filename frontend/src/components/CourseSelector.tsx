import React, { useCallback, useMemo, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { useCourses } from "@/hooks/useCourseData";
import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import { Dialog, DialogTrigger } from "@/components/ui/dialog";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Loader2, ChevronsUpDown, BookOpen } from "lucide-react";
import { cn } from "@/lib/utils";
import { useCourseSelection } from "@/hooks/useCourseSelection";
import { useMediaQuery } from "@/hooks/useMediaQuery";
import CoursePicker from "./CoursePicker";
import CourseSheet from "./CourseSheet";

export const CourseSelector: React.FC = () => {
  // No props needed from App
  // Get state and setters from context
  const { selectedTerm, selectedCourse, setSelectedCourse } = useCourseSelection();

  // Fetch courses based on selectedTerm from context
  const { data: courses = [], isLoading, isFetching, isError, error } = useCourses(selectedTerm);

  const [isOpen, setIsOpen] = useState(false);
  const buttonRef = useRef<HTMLButtonElement>(null);
  // Touch screens of any size have a keyboard that would cover a dropdown
  const isTouch = useMediaQuery("(pointer: coarse)");

  const close = useCallback(() => setIsOpen(false), []);

  const handleSelect = (courseCode: string) => {
    if (courseCode !== selectedCourse) {
      setSelectedCourse(courseCode); // Use context setter
    }
    close();
  };

  // Determine placeholder text based on context and query state
  const courseSelectPlaceholder = useMemo(() => {
    if (!selectedTerm) return "Select a term first";
    if (isLoading) return "Loading courses...";
    if (isFetching) return "Updating courses...";
    if (isError) return `Error: ${error?.message.substring(0, 30) || "Failed to load"}`;
    if (courses.length === 0 && !isLoading && !isFetching) return "No courses found";
    return "Select course...";
    // Depends on selectedTerm from context
  }, [selectedTerm, isLoading, isFetching, isError, error, courses.length]);

  // Determine if the button should be disabled
  const isDisabled = !selectedTerm || isLoading || (!courses && !isError);

  const button = (
    <Button
      ref={buttonRef}
      id="course-select-button"
      variant="outline"
      role="combobox"
      aria-expanded={isOpen}
      className={cn(
        "w-full justify-between h-11 rounded-lg font-normal",
        isError && "border-destructive/50 text-destructive"
      )}
      disabled={isDisabled}
      // Use selectedCourse from context
      aria-label={selectedCourse ? `Selected course: ${selectedCourse}` : "Select Course"}
    >
      <span className="truncate">
        {/* Use selectedCourse from context */}
        {selectedCourse || courseSelectPlaceholder}
      </span>
      {isLoading || isFetching ? (
        <Loader2 className="animate-spin" />
      ) : (
        <ChevronsUpDown className="opacity-50" />
      )}
    </Button>
  );

  const pickerProps = {
    courses,
    selectedCourse,
    isLoading: isFetching,
    onSelect: handleSelect,
  };

  return (
    <div className="space-y-2">
      <Label
        htmlFor="course-select-button"
        className="flex items-center gap-1.5 text-sm font-medium"
      >
        <BookOpen className="h-3.5 w-3.5 text-muted-foreground" />
        Course
      </Label>
      {isTouch ? (
        <Dialog
          open={isOpen}
          // iOS only opens the keyboard for a field that gets the focus during the tap itself
          onOpenChange={(open) => flushSync(() => setIsOpen(open))}
        >
          <DialogTrigger asChild>{button}</DialogTrigger>
          {isOpen && <CourseSheet {...pickerProps} onClose={close} buttonRef={buttonRef} />}
        </Dialog>
      ) : (
        <Popover open={isOpen} onOpenChange={setIsOpen}>
          <PopoverTrigger asChild>{button}</PopoverTrigger>
          <PopoverContent
            className="w-(--radix-popover-trigger-width) p-0"
            align="start"
            collisionPadding={8}
          >
            <CoursePicker {...pickerProps} />
          </PopoverContent>
        </Popover>
      )}
    </div>
  );
};

export default CourseSelector;
