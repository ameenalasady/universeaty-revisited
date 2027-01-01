import React, { useEffect, useRef } from "react";
import * as DialogPrimitive from "@radix-ui/react-dialog";
import { DialogClose, DialogOverlay, DialogPortal, DialogTitle } from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";
import { ArrowLeft } from "lucide-react";
import { useVisibleViewport } from "@/hooks/useVisibleViewport";
import CoursePicker from "./CoursePicker";

interface CourseSheetProps extends Omit<
  React.ComponentProps<typeof CoursePicker>,
  "isSheet" | "closeButton"
> {
  onClose: () => void;
  /** Gets the focus back when the sheet closes */
  buttonRef: React.RefObject<HTMLButtonElement | null>;
}

/**
 * The course picker for touch screens. Render it inside a Dialog and only while it is open.
 *
 * The sheet covers the whole page and never moves. Only the picker in it follows the area that
 * the on-screen keyboard leaves visible, and the search field is at its top, so opening the
 * keyboard changes nothing but the height of the list.
 */
export const CourseSheet: React.FC<CourseSheetProps> = ({ onClose, buttonRef, ...pickerProps }) => {
  const contentRef = useRef<HTMLDivElement>(null);
  const visible = useVisibleViewport(true);

  // Android's Back button closes the sheet, where the browser supports it. Unlike an extra
  // history entry, this can't get in the way of the page's own navigation.
  useEffect(() => {
    if (!window.CloseWatcher) return;
    const watcher = new window.CloseWatcher();
    watcher.onclose = onClose;
    return () => watcher.destroy();
  }, [onClose]);

  return (
    <DialogPortal>
      <DialogOverlay />
      <DialogPrimitive.Content
        ref={contentRef}
        aria-describedby={undefined}
        onOpenAutoFocus={(e) => {
          e.preventDefault();
          // In landscape the keyboard leaves no room for the list, so show that first
          const isLowScreen = window.matchMedia("(orientation: landscape) and (max-height: 500px)");
          const target = isLowScreen.matches ? "[data-slot=command]" : "input";
          contentRef.current?.querySelector<HTMLElement>(target)?.focus({ preventScroll: true });
        }}
        onCloseAutoFocus={(e) => {
          e.preventDefault();
          buttonRef.current?.focus({ preventScroll: true });
        }}
        className="fixed inset-0 z-50 mx-auto bg-background pt-safe pr-[env(safe-area-inset-right)] pl-[env(safe-area-inset-left)] outline-none animate-in fade-in-0 duration-150 sm:max-w-lg sm:border-x"
      >
        <DialogTitle className="sr-only">Select a course</DialogTitle>
        <div
          className="h-full"
          style={
            visible?.isKeyboardOpen ? { marginTop: visible.top, height: visible.height } : undefined
          }
        >
          <CoursePicker
            {...pickerProps}
            isSheet
            closeButton={
              <DialogClose asChild>
                <Button
                  variant="ghost"
                  aria-label="Close"
                  className="ml-1 size-11"
                  // The picker would take Enter as choosing the highlighted course
                  onKeyDown={(e) => e.stopPropagation()}
                >
                  <ArrowLeft className="size-5" />
                </Button>
              </DialogClose>
            }
          />
        </div>
      </DialogPrimitive.Content>
    </DialogPortal>
  );
};

export default CourseSheet;
