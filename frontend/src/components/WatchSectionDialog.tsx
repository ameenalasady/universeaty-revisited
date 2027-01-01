import React, { useState, useEffect, useLayoutEffect, useRef } from "react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Loader2, Mail, Eye, XCircle } from "lucide-react";
import { useMediaQuery } from "@/hooks/useMediaQuery";
import { useVisibleViewport } from "@/hooks/useVisibleViewport";
import { cn } from "@/lib/utils";
import { CourseDetailsSection } from "@/services/api";
import { toast } from "sonner";

// Least visible height (px) that fits the email input above the pinned buttons.
// The sheet stacks its buttons, so it needs more room than the centered dialog.
const MIN_PINNED_HEIGHT_SHEET = 220;
const MIN_PINNED_HEIGHT_DIALOG = 112;
// Below this visible height (a landscape phone with its keyboard open), tighten the padding.
const COMPACT_HEIGHT = 200;

interface WatchSectionDialogProps {
  isOpen: boolean;
  onOpenChange: (open: boolean) => void;
  section?: CourseDetailsSection | null;
  sections?: CourseDetailsSection[];
  isBatch?: boolean;
  termName: string;
  courseCode: string;
  onSubmit: (email: string) => void;
  isPending: boolean;
}

export const WatchSectionDialog: React.FC<WatchSectionDialogProps> = ({
  isOpen,
  onOpenChange,
  section,
  sections = [],
  isBatch = false,
  termName,
  courseCode,
  onSubmit,
  isPending,
}) => {
  const [email, setEmail] = useState("");
  const [isValidEmail, setIsValidEmail] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);
  const footerRef = useRef<HTMLDivElement>(null);

  const isTouch = useMediaQuery("(pointer: coarse)");
  const isSheet = useMediaQuery("(max-width: 639px)");
  const visible = useVisibleViewport(isOpen);
  const visibleHeight = visible?.height ?? Infinity;
  const isCompact = visibleHeight < COMPACT_HEIGHT;
  const isFooterPinned =
    visibleHeight >= (isSheet ? MIN_PINNED_HEIGHT_SHEET : MIN_PINNED_HEIGHT_DIALOG);

  // This effect runs when the dialog opens to pre-populate the email from localStorage
  useEffect(() => {
    if (isOpen) {
      const savedEmail = localStorage.getItem("universeaty_userEmail") || "";
      setEmail(savedEmail);
    }
  }, [isOpen]);

  // This effect validates the email whenever it changes, either from pre-population or user input.
  useEffect(() => {
    setIsValidEmail(email.trim() !== "" && /\S+@\S+\.\S+/.test(email));
  }, [email]);

  // When the keyboard opens, scroll the dialog (not the page) so the input stays in view.
  useLayoutEffect(() => {
    const input = inputRef.current;
    const footer = footerRef.current;
    const dialog = input?.closest<HTMLElement>("[role=dialog]");
    if (!input || !footer || !dialog || document.activeElement !== input) return;

    const margin = 8;
    const inputRect = input.getBoundingClientRect();
    const above = inputRect.top - margin - dialog.getBoundingClientRect().top;
    const below = inputRect.bottom + margin - footer.getBoundingClientRect().top;
    if (!isFooterPinned || above < 0) {
      dialog.scrollTop += above;
    } else if (below > 0) {
      dialog.scrollTop += below;
    }
  }, [visibleHeight, isFooterPinned]);

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (!isValidEmail || isPending) {
      if (!isValidEmail)
        toast.error("Invalid Email", { description: "Please enter a valid email address." });
      return;
    }
    // For single requests, ensure section is valid. For batch, ensure sections array has items.
    if ((!isBatch && !section) || (isBatch && sections.length === 0)) {
      return;
    }
    onSubmit(email);
  };

  if (!isOpen) return null;
  if (!isBatch && !section) return null;

  return (
    <Dialog open={isOpen} onOpenChange={onOpenChange}>
      <DialogContent
        // Focusing the input would raise the keyboard before the user has seen the sheet,
        // so on touch devices focus the dialog itself.
        onOpenAutoFocus={(e) => {
          if (!isTouch) return;
          e.preventDefault();
          (e.currentTarget as HTMLElement).focus({ preventScroll: true });
        }}
        style={
          visible?.isKeyboardOpen
            ? ({
                "--visible-top": `${visible.top}px`,
                "--visible-height": `${visible.height}px`,
              } as React.CSSProperties)
            : undefined
        }
        // The offsets below only apply where the browser does not resize the page for the
        // keyboard. Don't animate them: the browser pans to an input that is still covered,
        // and the dialog would overshoot and then slide back.
        className={cn(
          "max-h-[calc(var(--visible-height,100%)-1rem)] overflow-y-auto overscroll-contain outline-none",
          "sm:top-[calc(var(--visible-top,0px)+var(--visible-height,100%)/2)] sm:max-w-[425px] sm:pb-0",
          "max-sm:top-auto max-sm:bottom-[max(0px,calc(100%-var(--visible-top,0px)-var(--visible-height,100%)))]",
          "transition-none",
          "max-sm:left-0 max-sm:right-0 max-sm:max-w-none",
          "max-sm:translate-x-0 max-sm:translate-y-0 max-sm:rounded-b-none max-sm:rounded-t-2xl",
          "max-sm:border-x-0 max-sm:border-b-0 max-sm:p-5 max-sm:pb-0",
          "max-sm:data-[state=open]:slide-in-from-bottom-full",
          "max-sm:data-[state=closed]:slide-out-to-bottom-full",
          "max-sm:data-[state=open]:zoom-in-100 max-sm:data-[state=closed]:zoom-out-100"
        )}
      >
        <form onSubmit={handleSubmit}>
          {/* Drag handle — mobile sheet affordance */}
          <div
            aria-hidden="true"
            className="mx-auto mb-3 h-1.5 w-12 shrink-0 rounded-full bg-muted sm:hidden"
          />
          <DialogHeader>
            <DialogTitle>Watch {isBatch ? "All Closed Sections" : "Course Section"}</DialogTitle>
            <DialogDescription>
              {isBatch ? (
                <>
                  Get notified via email when a seat opens in{" "}
                  <span className="font-semibold">
                    ANY of the {sections.length} closed sections
                  </span>{" "}
                  in <span className="font-semibold">{courseCode}</span> for the{" "}
                  <span className="font-semibold">{termName}</span> term.
                </>
              ) : (
                <>
                  Get notified via email when a seat opens in{" "}
                  <span className="font-semibold">
                    {courseCode} {section?.block_type} {section?.section} ({section?.key})
                  </span>{" "}
                  for the <span className="font-semibold">{termName}</span> term.
                </>
              )}
            </DialogDescription>
          </DialogHeader>
          <div className="grid gap-4 pt-4">
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-4 sm:items-center sm:gap-4">
              <Label htmlFor="email" className="text-left sm:text-right">
                Email
              </Label>
              <div className="relative sm:col-span-3">
                <Mail className="absolute left-2.5 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
                <Input
                  ref={inputRef}
                  id="email"
                  type="email"
                  placeholder="you@example.com"
                  value={email}
                  onChange={(e) => setEmail(e.target.value)}
                  // iOS Safari pans the page to a tapped input. The dialog moves itself
                  // above the keyboard, so take focus first and skip that pan.
                  onMouseDown={(e) => e.currentTarget.focus({ preventScroll: true })}
                  // iOS zooms the page when a focused input's text is smaller than 16px
                  className="h-11 pl-8 pointer-coarse:text-base sm:h-9"
                  required
                  aria-required="true"
                  aria-label="Email address for notification"
                  disabled={isPending}
                />
              </div>
            </div>
            <p className="text-xs leading-relaxed text-muted-foreground">
              Alerts can land in your spam folder, so check there too. If you find one, mark it as
              &ldquo;Not spam&rdquo;.
            </p>
          </div>
          <DialogFooter
            ref={footerRef}
            className={cn(
              "bg-background pt-4 pb-6 max-sm:pb-[calc(1.25rem+env(safe-area-inset-bottom))]",
              isFooterPinned && "sticky bottom-0",
              isCompact && "sm:pt-2 sm:pb-2"
            )}
          >
            <DialogClose asChild>
              <Button
                type="button"
                variant="outline"
                disabled={isPending}
                className="h-11 rounded-lg sm:h-9"
              >
                <XCircle className="h-4 w-4" /> Cancel
              </Button>
            </DialogClose>
            <Button
              type="submit"
              disabled={isPending || !isValidEmail}
              aria-label="Submit watch request for this section"
              className="h-11 rounded-lg sm:h-9"
            >
              {isPending ? (
                <Loader2 className="h-4 w-4 animate-spin" />
              ) : (
                <Eye className="h-4 w-4" />
              )}
              {isBatch ? "Watch All Closed Sections" : "Watch This Section"}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
};

export default WatchSectionDialog;
