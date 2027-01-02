import React from "react";
import { useAlertsPaused } from "@/hooks/useCourseData";
import { cn } from "@/lib/utils";

/**
 * Slim notice while alert emails can't be sent. It slides open, so that the page doesn't
 * jump when the answer arrives. The outer element is always there because screen readers
 * only announce changes inside an existing status element.
 */
const AlertsPausedNotice: React.FC = () => {
  const paused = useAlertsPaused();

  return (
    <div
      role="status"
      className={cn(
        "grid transition-[grid-template-rows] duration-300 ease-out motion-reduce:transition-none",
        paused ? "grid-rows-[1fr]" : "grid-rows-[0fr]"
      )}
    >
      <div className="overflow-hidden">
        {paused && (
          <p className="mt-4 rounded-lg border border-yellow-500/20 bg-yellow-500/10 px-4 py-2.5 text-center text-sm font-medium text-yellow-800 dark:text-yellow-500">
            {/* On phones, the line breaks between the sentences */}
            <span className="inline-block">Email alerts are paused.</span>{" "}
            <span className="inline-block">We've hit today's sending limit.</span>
          </p>
        )}
      </div>
    </div>
  );
};

export default AlertsPausedNotice;
