import React, { useState } from "react";
import { X } from "lucide-react";
import { Button } from "@/components/ui/button";

const CLOSED_AT_KEY = "universeaty_donation_banner_dismissed_at";
const HIDDEN_FOR_MS = 60 * 24 * 60 * 60 * 1000;

const wasClosedRecently = () => {
  try {
    return Date.now() - Number(localStorage.getItem(CLOSED_AT_KEY)) < HIDDEN_FOR_MS;
  } catch (e) {
    console.warn("Failed to read donation banner state from localStorage:", e);
    return true; // It would come back every time
  }
};

interface DonationBannerProps {
  /** Whether the site has already sent this person a seat alert */
  wasAlerted: boolean;
}

/** Asks for a donation, at most every 60 days once closed. */
const DonationBanner: React.FC<DonationBannerProps> = ({ wasAlerted }) => {
  // Decided once, so that it can't push the page down when the watches are refreshed
  const [isShown, setIsShown] = useState(() => wasAlerted && !wasClosedRecently());
  if (!isShown) return null;

  const close = () => {
    setIsShown(false);
    try {
      localStorage.setItem(CLOSED_AT_KEY, Date.now().toString());
    } catch (e) {
      console.warn("Failed to save donation banner state to localStorage:", e);
    }
  };

  return (
    <div className="flex flex-wrap items-center justify-end gap-y-1 rounded-xl border border-border/50 bg-muted/10 py-2 pr-1 pl-3.5 sm:pr-2 sm:pl-5">
      <p className="mr-2 flex-[1_1_7.5rem] text-sm text-balance text-muted-foreground">
        Got a seat? $5 keeps the emails going for a year.
      </p>
      <div className="flex items-center sm:gap-1">
        <Button asChild className="h-11 rounded-lg px-3 sm:h-9 sm:px-4">
          <a href="https://ko-fi.com/ameenalasady" target="_blank" rel="noopener noreferrer">
            Chip in $5
          </a>
        </Button>
        <Button
          variant="ghost"
          size="icon"
          className="size-11 rounded-lg text-muted-foreground sm:size-9"
          onClick={close}
          aria-label="Close donation message"
        >
          <X />
        </Button>
      </div>
    </div>
  );
};

export default DonationBanner;
