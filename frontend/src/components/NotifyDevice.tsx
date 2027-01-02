import React, { useState } from "react";
import { Check, Loader2, Minus } from "lucide-react";
import { toast } from "sonner";
import { getPushSupport, isPushBlocked, rememberPushChoice, turnOnPush } from "@/lib/push";
import { cn } from "@/lib/utils";

interface NotifyDeviceProps {
  /** From the backend */
  publicKey: string;
  /** "mixed" if it is on for only some of the watches */
  checked: boolean | "mixed";
  /** Called once the browser allows it */
  onChange: (isOn: boolean) => void;
  disabled?: boolean;
  className?: string;
}

/** A checkbox for notifications on this device. Nothing where they aren't possible. */
export const NotifyDevice: React.FC<NotifyDeviceProps> = ({
  publicKey,
  checked,
  onChange,
  disabled,
  className,
}) => {
  const [isBusy, setIsBusy] = useState(false);
  const support = getPushSupport();
  if (support === "no") return null;

  const rowClass = cn("flex min-h-11 items-center gap-2.5 text-sm", className);
  if (support === "home-screen" || isPushBlocked()) {
    return (
      <p className={cn(rowClass, "text-muted-foreground")} role="status">
        {support === "home-screen"
          ? "Add to Home Screen for notifications"
          : "Notifications are blocked"}
      </p>
    );
  }

  const handleClick = async () => {
    if (isBusy) return;
    if (checked === true) {
      rememberPushChoice(false);
      onChange(false);
      return;
    }
    setIsBusy(true);
    try {
      if (await turnOnPush(publicKey)) {
        rememberPushChoice(true);
        onChange(true);
      }
    } catch (e) {
      console.warn("Failed to turn on notifications:", e);
      toast.error("Notifications couldn't be turned on");
    } finally {
      setIsBusy(false);
    }
  };

  return (
    <button
      type="button"
      role="checkbox"
      aria-checked={checked}
      aria-busy={isBusy}
      disabled={disabled}
      onClick={handleClick}
      className={cn(
        rowClass,
        "group rounded-sm font-medium outline-none disabled:opacity-50",
        "focus-visible:ring-2 focus-visible:ring-ring/50"
      )}
    >
      <span
        className={cn(
          "flex size-4.5 shrink-0 items-center justify-center rounded-[5px] border border-input transition-colors",
          "group-aria-[checked=false]:bg-input/30 group-hover:border-ring",
          checked && "border-primary bg-primary text-primary-foreground group-hover:border-primary"
        )}
      >
        {isBusy ? (
          <Loader2 className="size-3 animate-spin" />
        ) : checked === "mixed" ? (
          <Minus className="size-3.5" strokeWidth={3} />
        ) : (
          checked && <Check className="size-3.5" strokeWidth={3} />
        )}
      </span>
      Notify this device
    </button>
  );
};

export default NotifyDevice;
