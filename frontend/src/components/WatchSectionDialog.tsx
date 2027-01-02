import React, { useState, useCallback, useEffect, useLayoutEffect, useRef } from "react";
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
import NotifyDevice from "@/components/NotifyDevice";
import { Loader2, LucideIcon, Mail, Eye, Phone, XCircle } from "lucide-react";
import { useMediaQuery } from "@/hooks/useMediaQuery";
import { useVisibleViewport } from "@/hooks/useVisibleViewport";
import { isValidEmail, isValidPhone } from "@/lib/contacts";
import { isPushWanted } from "@/lib/push";
import { cn } from "@/lib/utils";
import { CourseDetailsSection, WatchContacts } from "@/services/api";

// Least visible height (px) that fits an input above the pinned buttons.
// The sheet stacks its buttons, so it needs more room than the centered dialog.
const MIN_PINNED_HEIGHT_SHEET = 220;
const MIN_PINNED_HEIGHT_DIALOG = 112;
// Below this visible height (a landscape phone with its keyboard open), tighten the padding.
const COMPACT_HEIGHT = 200;

interface ContactFieldProps extends React.ComponentProps<typeof Input> {
  id: string;
  label: string;
  icon: LucideIcon;
  /** Shown once the person has left the field */
  error?: string | false;
  note?: string | false;
  /** Scrolls the focused input into view */
  reveal: () => void;
}

/** An input with its label, an error, a note and, as children, a link. */
const ContactField: React.FC<ContactFieldProps> = ({
  id,
  label,
  icon: Icon,
  error,
  note,
  reveal,
  children,
  ...inputProps
}) => {
  const [wasLeft, setWasLeft] = useState(false);
  const shownError = wasLeft && error;
  // An error can push the input that was just tapped behind the buttons
  useLayoutEffect(reveal, [reveal, shownError]);
  const describedBy = [shownError && `${id}-error`, note && `${id}-note`].filter(Boolean).join(" ");

  return (
    <div className="grid grid-cols-1 gap-2 sm:grid-cols-4 sm:gap-x-4">
      <Label htmlFor={id} className="text-left sm:h-9 sm:justify-end sm:text-right">
        {label}
      </Label>
      <div className="relative sm:col-span-3">
        <Icon className="absolute left-2.5 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
        <Input
          id={id}
          // iOS Safari pans the page to a tapped input. The dialog moves itself
          // above the keyboard, so take focus first and skip that pan.
          onMouseDown={(e) => e.currentTarget.focus({ preventScroll: true })}
          onFocus={reveal}
          onBlur={() => setWasLeft(true)}
          // iOS zooms the page when a focused input's text is smaller than 16px
          className="h-11 pl-8 pointer-coarse:text-base sm:h-9"
          aria-invalid={!!shownError}
          aria-describedby={describedBy || undefined}
          {...inputProps}
        />
      </div>
      {shownError && (
        <p
          id={`${id}-error`}
          role="alert"
          className="text-xs leading-relaxed text-destructive sm:col-span-3 sm:col-start-2"
        >
          {shownError}
        </p>
      )}
      {(note || children) && (
        // The link is tall to be easy to tap, and the margins take that height back
        <div className="-my-2 flex items-center gap-2 text-sm sm:col-span-3 sm:col-start-2">
          {note && (
            <>
              <span id={`${id}-note`}>{note}</span>
              <span aria-hidden="true">&middot;</span>
            </>
          )}
          {children}
        </div>
      )}
    </div>
  );
};

interface WatchSectionDialogProps {
  isOpen: boolean;
  onOpenChange: (open: boolean) => void;
  section?: CourseDetailsSection | null;
  sections?: CourseDetailsSection[];
  isBatch?: boolean;
  termName: string;
  courseCode: string;
  /** How many active watches can have the same phone number, or 0 if texts aren't available */
  textWatchLimit: number;
  /** Whether to ask for a phone number too */
  offersTexts: boolean;
  /** What a browser needs for notifications, or null if they aren't available */
  pushKey: string | null;
  onSubmit: (contacts: WatchContacts, notifiesDevice: boolean) => void;
  /** Opens the Manage page in place of this one */
  onManage: () => void;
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
  textWatchLimit,
  offersTexts,
  pushKey,
  onSubmit,
  onManage,
  isPending,
}) => {
  const [email, setEmail] = useState("");
  const [phone, setPhone] = useState("");
  const [notifiesDevice, setNotifiesDevice] = useState(false);
  const footerRef = useRef<HTMLDivElement>(null);

  const isTouch = useMediaQuery("(pointer: coarse)");
  const isSheet = useMediaQuery("(max-width: 639px)");
  const visible = useVisibleViewport(isOpen);
  const visibleHeight = visible?.height ?? Infinity;
  const isCompact = visibleHeight < COMPACT_HEIGHT;
  const isFooterPinned =
    visibleHeight >= (isSheet ? MIN_PINNED_HEIGHT_SHEET : MIN_PINNED_HEIGHT_DIALOG);

  // This effect runs when the dialog opens to pre-populate the fields from localStorage
  useEffect(() => {
    if (isOpen) {
      setEmail(localStorage.getItem("universeaty_userEmail") || "");
      setPhone((offersTexts && localStorage.getItem("universeaty_userPhone")) || "");
      setNotifiesDevice(isPushWanted());
    }
  }, [isOpen, offersTexts]);

  const contacts: WatchContacts = {
    email: email.trim(),
    phone: offersTexts ? phone.trim() : undefined,
  };
  const isEmailWrong = !!contacts.email && !isValidEmail(contacts.email);
  const isPhoneWrong = !!contacts.phone && !isValidPhone(contacts.phone);
  const canSubmit = !!contacts.email && !isEmailWrong && !isPhoneWrong;

  // Scrolls the dialog (not the page) so the focused input stays in view.
  const revealInput = useCallback(() => {
    const input = document.activeElement;
    const footer = footerRef.current;
    const dialog = footer?.closest<HTMLElement>("[role=dialog]");
    if (!footer || !dialog || input?.tagName !== "INPUT" || !dialog.contains(input)) return;

    const margin = 8;
    const inputRect = input.getBoundingClientRect();
    const above = inputRect.top - margin - dialog.getBoundingClientRect().top;
    const below = inputRect.bottom + margin - footer.getBoundingClientRect().top;
    if (!isFooterPinned || above < 0) {
      dialog.scrollTop += above;
    } else if (below > 0) {
      dialog.scrollTop += below;
    }
  }, [isFooterPinned]);

  // When the keyboard opens or changes its height
  useLayoutEffect(revealInput, [visibleHeight, revealInput]);

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (!canSubmit || isPending) return;
    // For single requests, ensure section is valid. For batch, ensure sections array has items.
    if ((!isBatch && !section) || (isBatch && sections.length === 0)) {
      return;
    }
    onSubmit(contacts, notifiesDevice);
  };

  const handleManageClick = (e: React.MouseEvent) => {
    // Let the browser open a new tab or window
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    e.preventDefault();
    // Leaving now would hide whether the watch was added
    if (!isPending) onManage();
  };

  if (!isOpen) return null;
  if (!isBatch && !section) return null;

  const manageLink = (
    <a
      href="?view=manage"
      onClick={handleManageClick}
      aria-disabled={isPending}
      // The scroll margin keeps it clear of the pinned buttons when it is tabbed to
      className="inline-flex h-11 scroll-mb-34 items-center rounded-sm text-sm font-medium underline underline-offset-4 outline-none hover:no-underline focus-visible:ring-2 focus-visible:ring-ring/50 aria-disabled:opacity-50 sm:scroll-mb-20"
    >
      Manage watches
    </a>
  );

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
              {isBatch &&
                `${sections.length} closed ${sections.length === 1 ? "section" : "sections"} of `}
              <span className="font-semibold">
                {courseCode}
                {!isBatch && ` ${section?.block_type} ${section?.section}`}
              </span>
              , {termName}
            </DialogDescription>
          </DialogHeader>
          <div className="grid gap-4 pt-4">
            <ContactField
              id="email"
              type="email"
              label="Email"
              icon={Mail}
              placeholder="you@example.com"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              reveal={revealInput}
              error={isEmailWrong && "Enter a full email address."}
              required
              aria-label="Email address for notification"
              disabled={isPending}
            >
              {!offersTexts && manageLink}
            </ContactField>
            {offersTexts && (
              <ContactField
                id="phone"
                type="tel"
                autoComplete="tel"
                label="Phone (optional)"
                icon={Phone}
                placeholder="905 555 0123"
                value={phone}
                onChange={(e) => setPhone(e.target.value)}
                reveal={revealInput}
                error={isPhoneWrong && "Enter a Canadian mobile number with its area code."}
                aria-label="Canadian mobile number for texts (optional)"
                disabled={isPending}
                note={`Max ${textWatchLimit} with texts`}
              >
                {manageLink}
              </ContactField>
            )}
            {pushKey && (
              <div className="-mt-4 -mb-2 sm:grid sm:grid-cols-4 sm:gap-x-4">
                <NotifyDevice
                  publicKey={pushKey}
                  checked={notifiesDevice}
                  onChange={setNotifiesDevice}
                  disabled={isPending}
                  className="sm:col-span-3 sm:col-start-2"
                />
              </div>
            )}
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
              disabled={isPending || !canSubmit}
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
