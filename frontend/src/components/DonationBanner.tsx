import React from "react";
import { Button } from "@/components/ui/button";
import { Heart, X } from "lucide-react";

interface DonationBannerProps {
  onDismiss: () => void;
}

/**
 * Shared "Support Universeaty" banner.
 * Rendered as a centered stack on mobile and a row on large screens.
 */
const DonationBanner: React.FC<DonationBannerProps> = ({ onDismiss }) => {
  return (
    <div className="relative flex flex-col gap-4 rounded-xl border border-primary/20 bg-primary/5 p-4 animate-in fade-in slide-in-from-top-4 duration-500 sm:p-5 lg:flex-row lg:items-center lg:gap-6 lg:pr-16">
      <Button
        variant="ghost"
        size="icon"
        className="absolute top-1 right-1 size-11 rounded-full text-muted-foreground hover:bg-primary/10 sm:top-3 sm:right-3 sm:size-9 lg:top-1/2 lg:-translate-y-1/2"
        onClick={onDismiss}
        aria-label="Dismiss support banner"
      >
        <X />
      </Button>
      <div className="flex flex-1 items-start gap-3 sm:gap-4 lg:items-center">
        <div className="flex size-9 shrink-0 items-center justify-center rounded-full bg-primary/10 text-primary sm:size-11">
          <Heart className="size-5" />
        </div>
        <div>
          <p className="flex min-h-9 items-center pr-10 text-base leading-tight font-bold text-foreground sm:min-h-0">
            Support Universeaty
          </p>
          <p className="text-sm leading-relaxed text-muted-foreground sm:mt-1 sm:pr-10 lg:pr-0">
            This project is run out-of-pocket and has processed over 20,000 watch requests. If it
            helped you get a seat, please consider supporting the development.
          </p>
        </div>
      </div>
      <Button
        className="h-11 w-full rounded-lg font-semibold shadow-md sm:h-10 sm:w-auto sm:self-start sm:max-lg:ml-15 lg:self-center"
        onClick={() => window.open("https://ko-fi.com/ameenalasady", "_blank")}
      >
        <Heart />
        Support on Ko-fi
      </Button>
    </div>
  );
};

export default DonationBanner;
