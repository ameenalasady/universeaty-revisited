import React, { useState, useEffect } from "react";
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
import { CourseDetailsSection } from "@/services/api";
import { toast } from "sonner";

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
        className={
          "sm:max-w-[425px] " +
          "max-sm:top-auto max-sm:bottom-0 max-sm:left-0 max-sm:right-0 max-sm:max-w-none " +
          "max-sm:translate-x-0 max-sm:translate-y-0 max-sm:rounded-b-none max-sm:rounded-t-2xl " +
          "max-sm:border-x-0 max-sm:border-b-0 max-sm:p-5 " +
          "max-sm:pb-[calc(1.25rem+env(safe-area-inset-bottom))] " +
          "max-sm:data-[state=open]:slide-in-from-bottom-full " +
          "max-sm:data-[state=closed]:slide-out-to-bottom-full " +
          "max-sm:data-[state=open]:zoom-in-100 max-sm:data-[state=closed]:zoom-out-100"
        }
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
          <div className="grid gap-4 py-4">
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-4 sm:items-center sm:gap-4">
              <Label htmlFor="email" className="text-left sm:text-right">
                Email
              </Label>
              <div className="relative sm:col-span-3">
                <Mail className="absolute left-2.5 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
                <Input
                  id="email"
                  type="email"
                  placeholder="you@example.com"
                  value={email}
                  onChange={(e) => setEmail(e.target.value)}
                  className="h-11 pl-8 sm:h-9"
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
          <DialogFooter className="gap-2">
            <DialogClose asChild>
              <Button
                type="button"
                variant="outline"
                disabled={isPending}
                className="h-11 rounded-lg sm:h-9"
              >
                <XCircle className="mr-2 h-4 w-4" /> Cancel
              </Button>
            </DialogClose>
            <Button
              type="submit"
              disabled={isPending || !isValidEmail}
              aria-label="Submit watch request for this section"
              className="h-11 rounded-lg sm:h-9"
            >
              {isPending ? (
                <Loader2 className="mr-2 h-4 w-4 animate-spin" />
              ) : (
                <Eye className="mr-2 h-4 w-4" />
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
