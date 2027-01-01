import React, { useEffect } from "react";
import { useTerms } from "@/hooks/useCourseData";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Term } from "@/services/api";
import { CalendarDays } from "lucide-react";
import { useCourseSelection } from "@/hooks/useCourseSelection";

export const TermSelector: React.FC = () => {
  // No props needed from App
  // Get state and setters from context
  const { selectedTerm, setSelectedTerm } = useCourseSelection();
  const { data: terms, isLoading, isError, error } = useTerms();

  // Effect to set the initial term (most recent unfinished one based on ascending sort)
  useEffect(() => {
    // terms are sorted ascending by ID in useTerms hook
    const mostRecentTerm = terms?.filter((term) => !term.finished).pop();
    if (!selectedTerm && mostRecentTerm) {
      setSelectedTerm(mostRecentTerm.id);
    }
    // Note: It's generally safe to include stable setters like setSelectedTerm
    // from useState/useCallback in the dependency array.
  }, [terms, selectedTerm, setSelectedTerm]);

  // --- Render Logic ---

  if (isLoading) {
    return (
      <div className="space-y-2">
        <Label htmlFor="term-select" className="flex items-center gap-1.5 text-sm font-medium">
          <CalendarDays className="h-3.5 w-3.5 text-muted-foreground" />
          Term
        </Label>
        <Skeleton className="h-11 w-full rounded-lg" />
      </div>
    );
  }

  if (isError) {
    return (
      <div className="space-y-2">
        <Label
          htmlFor="term-select"
          className="flex items-center gap-1.5 text-sm font-medium text-destructive"
        >
          <CalendarDays className="h-3.5 w-3.5" />
          Term
        </Label>
        <div className="flex min-h-11 w-full items-center rounded-lg border border-destructive/50 px-3 py-2 text-sm text-destructive">
          Error: {error?.message || "Failed to load terms"}
        </div>
      </div>
    );
  }

  if (!terms || terms.length === 0) {
    return (
      <div className="space-y-2">
        <Label htmlFor="term-select" className="flex items-center gap-1.5 text-sm font-medium">
          <CalendarDays className="h-3.5 w-3.5 text-muted-foreground" />
          Term
        </Label>
        <Select disabled name="term-select">
          <SelectTrigger
            id="term-select"
            className="w-full !h-11 rounded-lg"
            aria-label="No Terms Available"
          >
            <SelectValue placeholder="No terms available" />
          </SelectTrigger>
        </Select>
      </div>
    );
  }

  return (
    <div className="space-y-2">
      <Label htmlFor="term-select" className="flex items-center gap-1.5 text-sm font-medium">
        <CalendarDays className="h-3.5 w-3.5 text-muted-foreground" />
        Term
      </Label>
      <Select
        onValueChange={setSelectedTerm}
        value={selectedTerm}
        disabled={terms.length === 0}
        name="term-select"
      >
        <SelectTrigger
          id="term-select"
          className="w-full !h-11 rounded-lg"
          aria-label="Select Term"
        >
          <SelectValue placeholder="Select a term..." />
        </SelectTrigger>
        <SelectContent>
          {terms.map((term: Term) => (
            <SelectItem key={term.id} value={term.id}>
              {term.name}
              {term.finished && " (finished)"}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    </div>
  );
};

export default TermSelector;
