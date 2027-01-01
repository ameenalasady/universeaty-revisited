import React, { useMemo, useRef, useState } from "react";
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from "@/components/ui/command";
import { Check } from "lucide-react";
import { cn } from "@/lib/utils";

// How many courses to show at first, and to add when the end of the list comes near.
// The first batch has to be taller than any screen, or the list couldn't be scrolled.
const BATCH_SIZE = 60;

// The height of a row (px)
const MIN_LIST_HEIGHT = 44;

/** So that "compsci1jc3" finds "COMPSCI 1JC3" */
const normalize = (text: string) => text.replace(/\s+/g, "").toLowerCase();

interface CoursePickerProps {
  courses: string[];
  selectedCourse: string;
  isLoading: boolean;
  onSelect: (courseCode: string) => void;
  /** Fills its parent, with the list between the search field and the on-screen keyboard */
  isSheet?: boolean;
  /** Goes before the search field */
  closeButton?: React.ReactNode;
}

/** The search field and the list of courses. Mount it only while it is open. */
export const CoursePicker: React.FC<CoursePickerProps> = ({
  courses,
  selectedCourse,
  isLoading,
  onSelect,
  isSheet = false,
  closeButton,
}) => {
  const [query, setQuery] = useState("");
  const [visibleCount, setVisibleCount] = useState(BATCH_SIZE);
  const commandRef = useRef<HTMLDivElement>(null);
  const listRef = useRef<HTMLDivElement>(null);

  const matches = useMemo(() => {
    const search = normalize(query);
    return search ? courses.filter((course) => normalize(course).includes(search)) : courses;
  }, [courses, query]);

  const handleQueryChange = (value: string) => {
    setQuery(value);
    setVisibleCount(BATCH_SIZE);
    if (listRef.current) listRef.current.scrollTop = 0;
  };

  const handleScroll = ({ currentTarget: list }: React.UIEvent<HTMLDivElement>) => {
    const remaining = list.scrollHeight - list.scrollTop - list.clientHeight;
    if (remaining < list.clientHeight && visibleCount < matches.length) {
      setVisibleCount(visibleCount + BATCH_SIZE);
    }
  };

  // Dragging the list hides the keyboard. The focus goes to the picker and not to the page,
  // so the keys of an external keyboard still work.
  const hideKeyboard = () => {
    if (document.activeElement?.tagName === "INPUT") {
      commandRef.current?.focus({ preventScroll: true });
    }
  };

  // In landscape the keyboard can cover the whole list. Enter then shows the results, as it
  // would otherwise pick a course that can't be seen.
  const handleKeyDown = (e: React.KeyboardEvent) => {
    const isListCovered = !!listRef.current && listRef.current.clientHeight < MIN_LIST_HEIGHT;
    if (e.key === "Enter" && isListCovered) {
      e.preventDefault();
      hideKeyboard();
    }
  };

  return (
    <Command
      ref={commandRef}
      onKeyDown={isSheet ? handleKeyDown : undefined}
      label="Search course"
      shouldFilter={false}
      // A finger that scrolls the list would move the highlight with it
      disablePointerSelection={isSheet}
      className={cn("outline-none", isSheet && "rounded-none bg-background")}
    >
      <div
        className={cn(
          isSheet &&
            "flex shrink-0 items-center border-b *:data-[slot=command-input-wrapper]:h-12 *:data-[slot=command-input-wrapper]:flex-1 *:data-[slot=command-input-wrapper]:border-b-0 *:data-[slot=command-input-wrapper]:pl-1"
        )}
      >
        {closeButton}
        <CommandInput
          value={query}
          onValueChange={handleQueryChange}
          placeholder="Search course..."
          autoCapitalize="none"
          enterKeyHint="done"
          // iOS Safari pans the page to a tapped input. Take focus first to skip that pan.
          onMouseDown={(e) => e.currentTarget.focus({ preventScroll: true })}
          // iOS zooms the page when a focused input's text is smaller than 16px
          className={cn("any-pointer-coarse:text-base", isSheet && "h-12")}
        />
      </div>
      <CommandList
        ref={listRef}
        label="Courses"
        onScroll={handleScroll}
        onTouchMove={isSheet ? hideKeyboard : undefined}
        className={
          isSheet
            ? "max-h-none min-h-0 flex-1 overscroll-contain pb-[env(safe-area-inset-bottom)] supports-[height:100dvh]:max-h-none"
            : // Above the button, a list that shrinks would move the search field
              "max-h-[min(300px,var(--radix-popover-content-available-height)-3rem)] in-data-[side=top]:h-[300px] supports-[height:100dvh]:max-h-[min(300px,var(--radix-popover-content-available-height)-3rem)]"
        }
      >
        {matches.length === 0 &&
          (isLoading ? (
            <div className="p-4 text-center text-sm text-muted-foreground">Loading...</div>
          ) : (
            <CommandEmpty>
              {query ? `No results found for "${query}"` : "No courses found for this term."}
            </CommandEmpty>
          ))}
        <CommandGroup>
          {matches.slice(0, visibleCount).map((courseCode) => (
            <CommandItem
              key={courseCode}
              value={courseCode}
              onSelect={onSelect}
              className={cn("any-pointer-coarse:min-h-11", isSheet && "px-3 text-base")}
            >
              {courseCode}
              {selectedCourse === courseCode && <Check className="ml-auto" />}
            </CommandItem>
          ))}
        </CommandGroup>
      </CommandList>
    </Command>
  );
};

export default CoursePicker;
